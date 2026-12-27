"""The pytest hooks: collects `.mojo` files, builds each one once, and runs one process per test."""

from __future__ import annotations

import math
import os
import sys
import tempfile
from collections.abc import Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from mojo_pytest.builder import SOURCE_SUFFIXES, Builder, BuildError, BuildOptions
from mojo_pytest.process import ProcessRunner
from mojo_pytest.report import Outcome, read_result, read_script_result, without_report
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
    parser.addini("mojo_files", "file name patterns for Mojo tests", "args", ["test_*.mojo", "*_test.mojo"])
    parser.addini("mojo_include", "import directories (-I), relative to the root directory", "args", ["."])
    parser.addini("mojo_defines", "defines (-D) for mojo build", "args", ["ASSERT=all"])
    parser.addini("mojo_build_args", "extra arguments for mojo build", "args", [])
    parser.addini("mojo_executable", "the mojo executable", "string", "mojo")
    parser.addini("mojo_jobs", "Mojo files to build at once", "int", min(os.cpu_count() or 1, 4))
    parser.addini("mojo_timeout", "seconds a Mojo test may run; 0 means no limit", "float", 0.0)
    parser.addini("mojo_coverage", "include Mojo in pytest-cov's reports (experimental)", "bool", False)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mojo: a test written in Mojo (added automatically)")
    config.stash[_SESSION] = MojoSession(config)


def pytest_unconfigure(config: pytest.Config) -> None:
    if session := config.stash.get(_SESSION, None):
        session.close()


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> MojoFile | None:
    if file_path.suffix not in SOURCE_SUFFIXES:
        return None
    # Like pytest's own Python files, a file named on the command line needn't match the patterns.
    wanted = parent.session.isinitpath(file_path) or any(
        file_path.match(pattern) for pattern in parent.config.getini("mojo_files")
    )
    return MojoFile.from_parent(parent, path=file_path) if wanted else None


# The innermost wrapper, so that it finishes before pytest-cov's, which makes the report.
@pytest.hookimpl(wrapper=True, trylast=True)
def pytest_runtestloop(session: pytest.Session) -> Iterator[None]:
    config = session.config
    if config.option.collectonly or (session.testsfailed and not config.option.continue_on_collection_errors):
        return (yield)
    mojo = config.stash[_SESSION]
    items = [item for item in session.items if isinstance(item, MojoItem) and not item.get_closest_marker("skip")]
    mojo.start_builds(item.path for item in items)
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
        self._jobs = max(1, _option(config, "mojo_jobs"))
        # Every xdist worker builds ahead, and `Builder` limits them to `mojo_jobs` between them.
        workers = getattr(config, "workerinput", {}).get("workercount", 1)
        self._pool = ThreadPoolExecutor(math.ceil(self._jobs / workers), thread_name_prefix="mojo-build")
        self._builds: dict[Path, Future[Path | None]] = {}
        self._builder: Builder | None = None
        self._temporary_cache: tempfile.TemporaryDirectory[str] | None = None

    def start_builds(self, paths: Iterable[Path]) -> None:
        """Builds `paths` in the background, leaving out any that another worker is building."""
        for path in paths:
            if path not in self._builds:
                self._builds[path] = self._pool.submit(self._get_builder().build_unless_busy, path)

    def binary(self, path: Path) -> Path:
        """Waits for `path` to be built; raises `BuildError` if it can't be."""
        build = self._builds.get(path)
        # A build that's still queued is cancelled and done here instead, ahead of the queue.
        binary = None if build is None or build.cancel() else build.result()
        if binary is None:
            build = self._builds[path] = Future()
            try:
                binary = self._get_builder().build(path)
                build.set_result(binary)
            except BuildError as error:
                build.set_exception(error)
                raise
        return binary

    def close(self, finish_builds: bool = False) -> None:
        if finish_builds:
            self._pool.shutdown(cancel_futures=True)
        self.processes.close()
        self._pool.shutdown(cancel_futures=True)
        if self._temporary_cache:
            self._temporary_cache.cleanup()

    def _get_builder(self) -> Builder:
        if self._builder is None:
            options = BuildOptions(
                root=self.root,
                mojo=self._config.getini("mojo_executable"),
                include=tuple(self._config.getini("mojo_include")),
                defines=tuple(self._config.getini("mojo_defines")),
                extra_args=tuple(self._config.getini("mojo_build_args")),
            )
            compiler = self.recorder.compiler if self.recorder else None
            self._builder = Builder(options, self._cache_dir(), self.processes, self._jobs, compiler)
        return self._builder

    def _cache_dir(self) -> Path:
        # In pytest's cache, so `--cache-clear` forces a rebuild.
        if cache := getattr(self._config, "cache", None):
            return cache.mkdir("mojo")
        self._temporary_cache = tempfile.TemporaryDirectory(prefix="mojo-pytest-")
        return Path(self._temporary_cache.name)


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


class MojoFailure(Exception):
    """A Mojo test failed; the message is the whole report."""


class MojoItem(pytest.Item):
    """One test function, run in a process of its own so a crash or hang can't affect another."""

    parent: MojoFile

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
