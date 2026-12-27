"""The pytest hooks: collects Mojo files and examples, builds each one once, and runs one process per test."""

from __future__ import annotations

import hashlib
import math
import os
import re
import shlex
import sys
import tempfile
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from mojo_pytest.builder import SOURCE_SUFFIXES, Builder, BuildError, BuildOptions
from mojo_pytest.cabi import CAbi, CAbiError, Declaration, check, find_declarations, generator_source
from mojo_pytest.markdown import MARKDOWN_SUFFIXES, Example, find_examples
from mojo_pytest.process import ProcessRunner
from mojo_pytest.report import Outcome, TestResult, read_result, read_script_result, without_report
from mojo_pytest.scanner import scan

if TYPE_CHECKING:
    from mojo_pytest.coverage import Recorder


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("mojo", "Mojo tests")
    group.addoption("--mojo-jobs", type=int, metavar="N", help="Mojo files to build at once (overrides mojo_jobs)")
    group.addoption(
        "--mojo-timeout",
        type=float,
        metavar="SECONDS",
        help="fail a Mojo test that runs longer than this; 0 means no limit (overrides mojo_timeout)",
    )
    group.addoption(
        "--mojo-build-args",
        action="append",
        default=[],
        metavar="ARGS",
        help="more arguments for mojo build, after those in the settings: --mojo-build-args='-D NAME -Xlinker lib.a'",
    )
    parser.addini("mojo_files", "file name patterns for Mojo tests", "args", ["test_*.mojo", "*_test.mojo"])
    parser.addini("mojo_markdown", "file name patterns for Markdown files with Mojo examples", "args", [])
    parser.addini("mojo_include", "import directories (-I), relative to the root directory", "args", ["."])
    parser.addini("mojo_defines", "defines (-D) for mojo build", "args", ["ASSERT=all"])
    parser.addini("mojo_build_args", "extra arguments for mojo build", "args", [])
    parser.addini("mojo_executable", "the mojo executable", "string", "mojo")
    parser.addini("mojo_cc", "the C compiler for C ABI checks (default: $CC, or cc)", "string", "")
    parser.addini(
        "mojo_c_include", "directories of C headers for C ABI checks (default: $CONDA_PREFIX/include)", "args", []
    )
    parser.addini("mojo_jobs", "Mojo files to build at once", "int", min(os.cpu_count() or 1, 4))
    parser.addini("mojo_timeout", "seconds a Mojo test may run; 0 means no limit", "float", 0.0)
    parser.addini("mojo_coverage", "include Mojo in pytest-cov's reports (experimental)", "bool", False)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mojo: a test written in Mojo (added automatically)")
    config.stash[_SESSION] = MojoSession(config)


def pytest_unconfigure(config: pytest.Config) -> None:
    if session := config.stash.get(_SESSION, None):
        session.close()


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> MojoFile | MarkdownFile | None:
    if file_path.suffix in SOURCE_SUFFIXES:
        kind, patterns = MojoFile, "mojo_files"
    elif file_path.suffix in MARKDOWN_SUFFIXES:
        kind, patterns = MarkdownFile, "mojo_markdown"
    else:
        return None
    # Like pytest's own Python files, a file named on the command line needn't match the patterns.
    wanted = parent.session.isinitpath(file_path) or any(
        file_path.match(pattern) for pattern in parent.config.getini(patterns)
    )
    return kind.from_parent(parent, path=file_path) if wanted else None


def pytest_pycollect_makeitem(collector: pytest.Collector, name: str, obj: object) -> CAbiChecks | None:
    return CAbiChecks.from_parent(collector, name=name, spec=obj) if isinstance(obj, CAbi) else None


# The innermost wrapper, so that it finishes before pytest-cov's, which makes the report.
@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtestloop(session: pytest.Session) -> Iterator[None]:
    config = session.config
    if config.option.collectonly or (session.testsfailed and not config.option.continue_on_collection_errors):
        return (yield)
    mojo = config.stash[_SESSION]
    items = [item for item in session.items if isinstance(item, (MojoItem, CAbiItem))]
    # Many items can share a source, so each is only asked for once.
    owners = dict.fromkeys(
        item.parent if isinstance(item, CAbiItem) else item for item in items if not item.get_closest_marker("skip")
    )
    mojo.start_builds(owner.source for owner in owners)
    try:
        return (yield)
    finally:
        if mojo.recorder:
            mojo.recorder.finish()


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    config = session.config
    # An xdist worker that runs out of tests may be building a file another worker is waiting for.
    # With -x the whole run may be stopping, which a worker can't tell, so don't hold it up.
    stopping = exitstatus == pytest.ExitCode.INTERRUPTED or config.option.maxfail
    config.stash[_SESSION].close(finish_builds=hasattr(config, "workerinput") and not stopping)


class MojoSession:
    """The state shared by all Mojo tests in one pytest process."""

    def __init__(self, config: pytest.Config) -> None:
        self.processes = ProcessRunner()
        self.root = config.rootpath
        self.timeout = _option(config, "mojo_timeout") or None
        self.recorder: Recorder | None = None
        if config.getini("mojo_coverage"):
            # Imported here because it needs coverage.py, which is optional.
            try:
                from mojo_pytest import pytest_cov
            except ImportError as error:
                raise pytest.UsageError(f"mojo_coverage needs pytest-cov: {error}") from error
            self.recorder = pytest_cov.start(config, self.processes)
        self._config = config
        try:
            given_args = [arg for args in config.getoption("mojo_build_args") for arg in shlex.split(args)]
        except ValueError as error:
            raise pytest.UsageError(f"--mojo-build-args: {error}") from error
        self._build_args = (*config.getini("mojo_build_args"), *given_args)
        self._jobs = max(1, _option(config, "mojo_jobs"))
        # Every xdist worker builds ahead, and `Builder` limits them to `mojo_jobs` between them.
        workers = getattr(config, "workerinput", {}).get("workercount", 1)
        self._pool = ThreadPoolExecutor(math.ceil(self._jobs / workers), thread_name_prefix="mojo-build")
        self._builds: dict[Path, Future[Path | None]] = {}
        self._builders: dict[bool, Builder] = {}
        self._generators: set[Path] = set()
        self._temporary_cache: tempfile.TemporaryDirectory[str] | None = None
        self._cache: Path | None = None

    def start_builds(self, paths: Iterable[Path]) -> None:
        """Builds `paths` in the background, leaving out any that another worker is building."""
        for path in paths:
            if path not in self._builds:
                self._builds[path] = self._pool.submit(self._builder_for(path).build_unless_busy, path)

    def binary(self, path: Path) -> Path:
        """Waits for `path` to be built; raises `BuildError` if it can't be."""
        build = self._builds.get(path)
        # A build that's still queued is cancelled and done here instead, ahead of the queue.
        binary = None if build is None or build.cancel() else build.result()
        if binary is None:
            build = self._builds[path] = Future()
            try:
                binary = self._builder_for(path).build(path)
                build.set_result(binary)
            except BuildError as error:
                build.set_exception(error)
                raise
        return binary

    def write_example(self, document: Path, example: Example) -> Path:
        """Puts an example in a file of its own, always the same one, and returns it."""
        # The prefix keeps the name from hiding a package that the example imports.
        return self._write_source("example", f"{document}::{example.name}", example.code)

    def write_generator(self, nodeid: str, code: str) -> Path:
        """Like `write_example`, for a program that isn't a test, so its coverage isn't measured."""
        file = self._write_source("cabi", nodeid, code)
        self._generators.add(file)
        return file

    def _write_source(self, kind: str, identity: str, code: str) -> Path:
        key = hashlib.sha256(identity.encode()).hexdigest()[:16]
        file = self._cache_dir() / f"{kind}s" / f"{kind}_{key}.mojo"
        if not file.is_file() or file.read_text(encoding="utf-8") != code:
            file.parent.mkdir(exist_ok=True)
            # Replaced in one step, because another xdist worker may be reading it.
            partial = file.with_suffix(f".{os.getpid()}")
            partial.write_text(code, encoding="utf-8")
            partial.replace(file)
        return file

    def include_dirs(self) -> list[Path]:
        return self._build_options().include_dirs()

    def check_c_abi(self, spec: CAbi, declarations: list[Declaration], generator: Path) -> dict[str, TestResult]:
        """Raises `BuildError` or `CAbiError` if the declarations can't be checked at all."""
        completed = self.processes.run([self.binary(generator)], cwd=self.root, timeout=self.timeout)
        result = read_script_result(completed, self.timeout)
        if result.outcome is not Outcome.PASSED:
            raise CAbiError(f"the program that reads the Mojo declarations failed:\n{result.message}")
        cc = shlex.split(self._config.getini("mojo_cc") or os.environ.get("CC", "")) or ["cc"]
        include = [self.root / path for path in self._config.getini("mojo_c_include")]
        if not include and (prefix := os.environ.get("CONDA_PREFIX")):
            include = [Path(prefix) / "include"]
        return check(spec, declarations, completed.stdout, self.processes, cc, include, self.root)

    def close(self, finish_builds: bool = False) -> None:
        if finish_builds:
            self._pool.shutdown(cancel_futures=True)
        self.processes.close()
        self._pool.shutdown(cancel_futures=True)
        if self._temporary_cache:
            self._temporary_cache.cleanup()

    def _build_options(self) -> BuildOptions:
        return BuildOptions(
            root=self.root,
            mojo=self._config.getini("mojo_executable"),
            include=tuple(self._config.getini("mojo_include")),
            defines=tuple(self._config.getini("mojo_defines")),
            extra_args=self._build_args,
        )

    def _builder_for(self, path: Path) -> Builder:
        measured = self.recorder is not None and path not in self._generators
        if measured not in self._builders:
            compiler = self.recorder.compiler if self.recorder and measured else None
            self._builders[measured] = Builder(
                self._build_options(), self._cache_dir(), self.processes, self._jobs, compiler
            )
        return self._builders[measured]

    def _cache_dir(self) -> Path:
        if self._cache is None:
            # In pytest's cache, so `--cache-clear` forces a rebuild.
            if cache := getattr(self._config, "cache", None):
                self._cache = cache.mkdir("mojo")
            else:
                self._temporary_cache = tempfile.TemporaryDirectory(prefix="mojo-pytest-")
                self._cache = Path(self._temporary_cache.name)
        return self._cache


_SESSION = pytest.StashKey[MojoSession]()


def _option(config: pytest.Config, name: str) -> int | float:
    given = config.getoption(name)
    return config.getini(name) if given is None else given


class MojoFile(pytest.File):
    """A Mojo program whose `main()` runs a `TestSuite`, or that is a test as a whole."""

    quiet = False
    build_error_shown = False

    def collect(self) -> Iterator[MojoItem]:
        found = scan(self.path.read_text(encoding="utf-8"))
        if found.tests and not found.has_main:
            raise self.CollectError(
                f"{self.path.name} has test functions but no main() to run them. Add:\n\n"
                "def main() raises:\n"
                "    TestSuite.discover_tests[__functions_in_module()]().run()"
            )
        self.quiet = found.quiet
        for test in found.tests:
            yield MojoItem.from_parent(self, name=test.name, line=test.line, is_script=found.is_script)


class MarkdownFile(pytest.File):
    """A Markdown file whose Mojo examples are tests."""

    def collect(self) -> Iterator[MojoExample]:
        for example in find_examples(self.path.read_text(encoding="utf-8")):
            yield MojoExample.from_parent(self, name=example.name, example=example)


class MojoFailure(Exception):
    """A Mojo test failed; the message is the whole report."""


class MojoItem(pytest.Item):
    """One test function, run in a process of its own so a crash or hang can't affect another."""

    parent: MojoFile

    @property
    def source(self) -> Path:
        """The file to build."""
        return self.path

    def __init__(self, *, line: int, is_script: bool, **kwargs) -> None:
        super().__init__(**kwargs)
        self._line = line
        self._is_script = is_script
        self._mojo = self.config.stash[_SESSION]
        self.add_marker("mojo")

    def setup(self) -> None:
        try:
            self._binary = self._mojo.binary(self.path)
            return
        except BuildError as error:
            message = f"{self.path.name} did not build"
            if self.parent.build_error_shown:
                message += " (the compiler's output is with this file's first error)"
            else:
                self.parent.build_error_shown = True
                message += f"\n{error}"
        # Outside the `except` block, or pytest would print the `BuildError` as well.
        pytest.fail(message, pytrace=False)

    def runtest(self) -> None:
        command = [self._binary] if self._is_script else [self._binary, "--only", self.name]
        recorder = self._mojo.recorder
        with recorder.measure(self.nodeid) if recorder else nullcontext() as env:
            completed = self._mojo.processes.run(command, cwd=self._mojo.root, timeout=self._mojo.timeout, env=env)
        # Printing it here puts it through pytest's own capturing, so -s, -rP and JUnit XML work.
        sys.stdout.write(completed.stdout if self._is_script else without_report(completed.stdout))
        sys.stderr.write(without_report(completed.stderr))

        if self._is_script:
            result = read_script_result(completed, self._mojo.timeout)
        else:
            result = read_result(self.name, completed, self.parent.quiet, self._mojo.timeout)
        if result.outcome is Outcome.FAILED:
            raise MojoFailure(result.message)
        if result.outcome is Outcome.SKIPPED:
            raise pytest.skip.Exception(result.message, _use_item_location=True)

    def repr_failure(self, excinfo, style=None):
        if isinstance(excinfo.value, MojoFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo, style)

    def reportinfo(self) -> tuple[Path, int, str]:
        return self.path, self._line, self.name


class MojoExample(MojoItem):
    """A complete program from a Markdown file, which passes if it builds and exits with 0."""

    parent: MarkdownFile

    def __init__(self, *, example: Example, **kwargs) -> None:
        super().__init__(line=example.line, is_script=True, **kwargs)
        self._example = example

    @property
    def source(self) -> Path:
        return self._mojo.write_example(self.path, self._example)

    def setup(self) -> None:
        try:
            self._binary = self._mojo.binary(self.source)
            return
        except BuildError as error:
            message = f"{self.name} did not build\n{self._relocate(str(error))}"
        if not scan(self._example.code).has_main:
            message += "\n\nIf it isn't meant to be a complete program, start the block with ```mojo snippet"
        pytest.fail(message, pytrace=False)

    def runtest(self) -> None:
        if not self._example.runs:
            return
        recorder = self._mojo.recorder
        # Examples often create files, which shouldn't end up in the project.
        with (
            tempfile.TemporaryDirectory(prefix="mojo-pytest-", ignore_cleanup_errors=True) as directory,
            recorder.measure(self.nodeid, ignore=self.source) if recorder else nullcontext() as env,
        ):
            completed = self._mojo.processes.run(
                [self._binary], cwd=Path(directory), timeout=self._mojo.timeout, env=env
            )
        sys.stdout.write(completed.stdout)
        sys.stderr.write(self._relocate(without_report(completed.stderr)))
        result = read_script_result(completed, self._mojo.timeout)
        if result.outcome is Outcome.FAILED:
            raise MojoFailure(self._relocate(result.message))

    def _relocate(self, text: str) -> str:
        """Makes locations in the extracted file point into the Markdown file instead."""
        # The line after the fence is the example's first.
        first = self._example.line + 1
        return re.sub(
            rf"{re.escape(str(self.source))}:(\d+)", lambda match: f"{self.path}:{int(match[1]) + first}", text
        )


class CAbiChecks(pytest.Collector):
    """A `CAbi` in a Python test file, whose declarations are tests."""

    def __init__(self, *, spec: CAbi, **kwargs) -> None:
        super().__init__(**kwargs)
        self._spec = spec
        self._mojo = self.config.stash[_SESSION]
        self._declarations: list[Declaration] = []
        self._results: dict[str, TestResult] | None = None
        self._error: str | None = None

    def collect(self) -> Iterator[CAbiItem]:
        try:
            self._declarations = find_declarations(self._spec, self._mojo.root, self._mojo.include_dirs())
        except CAbiError as error:
            raise self.CollectError(f"{self.name}: {error}") from error
        for declaration in self._declarations:
            yield CAbiItem.from_parent(self, name=declaration.name)

    @cached_property
    def source(self) -> Path:
        """The program to build, which prints what Mojo makes of the declarations."""
        return self._mojo.write_generator(self.nodeid, generator_source(self._declarations))

    def result(self, name: str) -> TestResult:
        """Checks every declaration the first time, because one run of each compiler covers them all."""
        if self._error:
            pytest.fail(f"{self.name} could not be checked (the reason is with its first error)", pytrace=False)
        if self._results is None:
            try:
                self._results = self._mojo.check_c_abi(self._spec, self._declarations, self.source)
            except (BuildError, CAbiError) as error:
                self._error = str(error)
            if self._error:
                pytest.fail(f"{self.name} could not be checked\n{self._error}", pytrace=False)
        return self._results[name]


class CAbiItem(pytest.Item):
    """One constant or struct, compared with the C headers."""

    parent: CAbiChecks

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.add_marker("mojo")

    def setup(self) -> None:
        self._result = self.parent.result(self.name)

    def runtest(self) -> None:
        if self._result.outcome is Outcome.FAILED:
            raise MojoFailure(self._result.message)
        if self._result.outcome is Outcome.SKIPPED:
            raise pytest.skip.Exception(self._result.message, _use_item_location=True)

    def repr_failure(self, excinfo, style=None):
        if isinstance(excinfo.value, MojoFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo, style)

    def reportinfo(self) -> tuple[Path, int, str]:
        return self.path, 0, f"{self.parent.name}.{self.name}"
