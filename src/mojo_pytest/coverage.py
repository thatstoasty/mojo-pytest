"""Adds Mojo to coverage.py's reports.

`Recorder` writes a data file with the Mojo lines that ran, and `MojoCoverage` tells coverage.py
which lines could have. Nothing here depends on pytest.
"""

from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from coverage import Coverage, CoverageData
from coverage.plugin import CoveragePlugin, FileReporter

from mojo_pytest import gcov
from mojo_pytest.builder import SOURCE_SUFFIXES
from mojo_pytest.process import ProcessRunner
from mojo_pytest.scanner import strip_strings_and_comments

CONFIG_NAME = "mojo_pytest.coverage"
_PLUGIN_NAME = f"{CONFIG_NAME}.MojoCoverage"
# Not named `.coverage.*`, or coverage.py would try to merge it.
_LINES_FILE = ".mojo-coverage.json"

_DEF = re.compile(r"([ \t]*)def[ \t]+\w")
_INLINED = re.compile(r"\s*@(always_inline\b|inline\(\s*\w*\.(always|nodebug)\b)")
_EXCLUDED = re.compile(r"#\s*pragma:\s*no\s*cover", re.IGNORECASE)
_EXTENSION_MODULE = re.compile(r"^def PyInit_", re.MULTILINE)


class SetupError(Exception):
    """Coverage can't be measured; the message is what the user should see."""


def coverage_init(reg, options) -> None:
    """Called by coverage.py, because its configuration lists this module as a plugin."""
    # Not `add_file_tracer`, which is for following Python code, and which coverage.py turns off
    # when it uses `sys.monitoring`.
    reg.add_configurer(MojoCoverage())


class MojoCoverage(CoveragePlugin):
    def configure(self, config) -> None:
        self._lines_file = _lines_file(config.get_option("run:data_file"))

    def file_reporter(self, filename: str) -> MojoReporter:
        return MojoReporter(filename, self._lines_file)


class MojoReporter(FileReporter):
    def __init__(self, filename: str, lines_file: Path) -> None:
        super().__init__(filename)
        self._lines_file = lines_file

    def lines(self) -> set[int]:
        path = Path(self.filename).resolve()
        known = _read_lines(self._lines_file).get(str(path))
        # Lines counted in an older version of the file would be in the wrong places.
        counted = set(known["lines"]) if known and known["digest"] == _digest(path) else set()
        return counted | uncounted_lines(self.source(), counted)

    def excluded_lines(self) -> set[int]:
        source = self.source()
        excluded = {n for n, line in enumerate(source.split("\n"), 1) if _EXCLUDED.search(line)}
        return excluded.union(*(f.lines for f in _functions(source) if f.start in excluded))


@dataclass(frozen=True)
class _Function:
    start: int
    lines: frozenset[int]
    """The line of its `def` and those with code in its body, counting from 1."""
    has_body: bool
    inlined: bool


def uncounted_lines(source: str, counted: set[int]) -> set[int]:
    """Finds the functions that have no counted lines, which Mojo leaves out when nothing calls them."""
    found: set[int] = set()
    unknown: set[int] = set()
    for function in _functions(source):
        if function.start in unknown or function.lines & counted:
            continue
        if function.inlined:
            # It has no counted lines even if it runs, so there is no telling whether it did.
            unknown |= function.lines
        elif function.has_body:
            found |= function.lines
    return found


def _functions(source: str) -> Iterator[_Function]:
    """Finds every function and method, with those that contain others first."""
    code = strip_strings_and_comments(source).split("\n")
    for start, line in enumerate(code):
        if not (match := _DEF.match(line)):
            continue
        end = start
        unclosed = _unclosed(line)
        while unclosed > 0 and end + 1 < len(code):
            end += 1
            unclosed += _unclosed(code[end])
        signature = code[end].rstrip()

        body: list[int] = []
        for number in range(end + 1, len(code)):
            text = code[number].lstrip()
            if text and len(code[number]) - len(text) <= len(match[1]):
                break
            if text:
                body.append(number)
        statements = [code[number].strip() for number in body]
        # A trait's method can be only a docstring, or `...` on its own line or the same one.
        has_body = statements not in ([], ["..."]) if signature.endswith(":") else not signature.endswith("...")

        inlined = False
        above = start - 1
        while above >= 0 and code[above].lstrip().startswith("@"):
            inlined = inlined or _INLINED.match(code[above]) is not None
            above -= 1
        yield _Function(start + 1, frozenset(n + 1 for n in (start, *body)), has_body, inlined)


def _unclosed(line: str) -> int:
    return sum(line.count(c) for c in "([{") - sum(line.count(c) for c in ")]}")


class Recorder:
    """Records which Mojo lines each test runs."""

    def __init__(
        self,
        settings: Coverage,
        processes: ProcessRunner,
        root: Path,
        include: Iterable[str],
        sources: list[str] | None = None,
        suffix: str | None = None,
        per_test: bool = False,
        add_untested: bool = True,
    ) -> None:
        """Creates a recorder.

        Args:
            settings: Says where the data file goes, and what to measure.
            processes: Runs the tools.
            root: The directory that tests run in.
            include: Import directories, relative to `root`.
            sources: Paths or packages to measure, instead of the ones in `settings`.
            suffix: Added to the data file's name.
            per_test: Whether to record which test ran each line.
            add_untested: Whether `finish` adds the files in `sources` that no test uses.

        Raises:
            SetupError: If clang or llvm-cov is missing.
        """
        tools = gcov.find_tools()
        if tools is None:
            raise SetupError("Mojo coverage needs `clang` and `llvm-cov`; put them on PATH")
        self.compiler = gcov.GcovCompiler(tools)
        """Builds the binaries that `measure` can read."""
        self._tools = tools
        self._processes = processes
        self._root = root
        data_file = os.path.abspath(settings.get_option("run:data_file"))
        self._data = CoverageData(data_file, suffix=suffix)
        self._lines_file = _lines_file(data_file)
        self._relative = bool(settings.get_option("run:relative_files"))
        self._per_test = per_test
        self._omit = settings.get_option("run:omit") or []
        self._add_untested = add_untested
        self._counted: dict[Path, set[int]] = {}

        given = sources or settings.get_option("run:source")
        import_dirs = [root, *(root / path for path in include)]
        self._sources = None if given is None else list(_find_sources(given, import_dirs))

    @contextmanager
    def measure(self, test: str, ignore: Path | None = None) -> Iterator[dict[str, str]]:
        """Provides the environment to run `test` in, and records what it ran afterwards, except in `ignore`."""
        ignore = ignore and ignore.resolve()
        with tempfile.TemporaryDirectory(prefix="mojo-pytest-", ignore_cleanup_errors=True) as directory:
            yield gcov.environment(Path(directory))
            ran: dict[Path, set[int]] = {}
            for file, line, did_run in gcov.read(self._processes, self._tools, Path(directory), self._root):
                if file != ignore and self._is_measured(file):
                    self._counted.setdefault(file, set()).add(line)
                    ran.setdefault(file, set()).update([line] if did_run else [])
            # The same name that pytest-cov gives a Python test.
            self._add(ran, f"{test}|run" if self._per_test else None)

    def finish(self) -> None:
        """Saves what the report needs besides the lines that ran."""
        _add_lines(self._lines_file, self._counted)
        # Like Python files that are never imported, these only count if the user named their directory.
        if self._sources and self._add_untested:
            files = {file.resolve() for source in self._sources for file in _mojo_files(source)}
            files = {file for file in files if self._is_measured(file) and not _is_extension_module(file)}
            self._add({file: set() for file in files}, None)

    def _is_measured(self, file: Path) -> bool:
        if self._sources is not None:
            measured = any(file.is_relative_to(source) for source in self._sources)
        else:
            measured = file.is_relative_to(self._root.resolve())
        return measured and not any(fnmatch.fnmatch(str(file), str(Path(p).absolute())) for p in self._omit)

    def _add(self, ran: dict[Path, set[int]], context: str | None) -> None:
        if ran:
            named = {os.path.relpath(file) if self._relative else str(file): lines for file, lines in ran.items()}
            self._data.set_context(context)
            self._data.add_lines(named)
            self._data.add_file_tracers(dict.fromkeys(named, _PLUGIN_NAME))


def check_plugin(settings: Coverage) -> None:
    """Raises `SetupError` if coverage.py isn't configured to report on Mojo files."""
    if CONFIG_NAME not in (settings.get_option("run:plugins") or []):
        raise SetupError(
            f'Mojo coverage needs `plugins = ["{CONFIG_NAME}"]` under [tool.coverage.run] in pyproject.toml, '
            f"or `plugins = {CONFIG_NAME}` under [run] in .coveragerc"
        )


def _find_sources(given: list[str], import_dirs: list[Path]) -> Iterator[Path]:
    """Finds the directories and files that `--cov` names, which may be paths or packages."""
    for name in given:
        candidates = [Path(name)]
        if all(part.isidentifier() for part in name.split(".")):
            module = name.replace(".", "/")
            candidates += [d / f"{module}{suffix}" for d in import_dirs for suffix in ("", *SOURCE_SUFFIXES)]
        yield from {path.resolve() for path in candidates if path.exists()}


def _mojo_files(source: Path) -> Iterator[Path]:
    if source.is_file():
        yield source
    for directory, subdirectories, names in os.walk(source):
        subdirectories[:] = [name for name in subdirectories if not name.startswith((".", "__"))]
        yield from (Path(directory, name) for name in names if name.endswith(SOURCE_SUFFIXES))


def _is_extension_module(file: Path) -> bool:
    """Whether Python imports this file, which this can't measure, so it would always show as 0%."""
    return _EXTENSION_MODULE.search(file.read_text(encoding="utf-8", errors="replace")) is not None


def _lines_file(data_file: str) -> Path:
    return Path(data_file).absolute().with_name(_LINES_FILE)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_lines(lines_file: Path) -> dict[str, dict]:
    try:
        return json.loads(lines_file.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _add_lines(lines_file: Path, counted: dict[Path, set[int]]) -> None:
    """Merges in the lines that one process saw, as every xdist worker does this."""
    if not counted:
        return
    with lines_file.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        known = _read_lines(lines_file)
        for path, lines in counted.items():
            digest = _digest(path)
            old = known.get(str(path))
            if old and old["digest"] == digest:
                lines = lines.union(old["lines"])
            known[str(path)] = {"digest": digest, "lines": sorted(lines)}
        file.truncate(0)
        json.dump(known, file)
