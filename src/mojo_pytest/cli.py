"""The `mojo-cov` command: measures Mojo programs without pytest."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from mojo_pytest.builder import Builder, BuildError, BuildOptions
from mojo_pytest.process import ProcessRunner

if TYPE_CHECKING:
    from mojo_pytest.coverage import Recorder

# Like pytest's cache, it has a .gitignore of its own.
_CACHE = ".mojo-cov"


def main(argv: Sequence[str] | None = None) -> int:
    """Returns 0 if every program succeeded, 1 if one didn't, and 2 if nothing could be run."""
    args = _parse(argv)
    try:
        from coverage import Coverage
        from coverage.exceptions import CoverageException

        from mojo_pytest.coverage import CONFIG_NAME, Recorder, SetupError, check_plugin
    except ImportError as error:
        _say(f"it needs coverage.py: {error}")
        return 2

    processes = ProcessRunner()
    with tempfile.TemporaryDirectory(prefix="mojo-cov-") as temporary:
        try:
            if args.lcov:
                settings = Coverage(data_file=str(Path(temporary, "data")))
                # Only this process reads the data, so the user needn't configure the plugin.
                settings.set_option("run:plugins", [CONFIG_NAME])
                settings.set_option("run:parallel", False)
            else:
                settings = Coverage()
                check_plugin(settings)
            recorder = Recorder(settings, processes, Path.cwd(), args.include, args.source)
            settings.erase()
        except (SetupError, CoverageException) as error:
            _say(str(error))
            return 2

        succeeded = _run_all(args, processes, recorder)
        recorder.finish()
        if args.lcov:
            try:
                settings.load()
                settings.lcov_report(outfile=args.lcov)
            except (CoverageException, OSError) as error:
                _say(f"could not write {args.lcov}: {error}")
                return 1
            _say(f"wrote {args.lcov}")
    return 0 if succeeded else 1


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mojo-cov", description="Measures the line coverage of Mojo programs.")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    run = commands.add_parser(
        "run",
        help="build and run Mojo files, recording which lines run",
        description="Builds and runs Mojo files, such as TestSuite files, recording which lines run. "
        "Without --lcov, the result is a data file for coverage.py's own commands, such as `coverage report`.",
    )
    run.add_argument("files", nargs="+", metavar="FILE", help="a Mojo file with a main()")
    run.add_argument("--lcov", metavar="FILE", help="write an lcov report here, and no coverage.py data file")
    run.add_argument(
        "--source", action="append", metavar="PATH", help="measure only this directory, file or package (repeatable)"
    )
    run.add_argument(
        "-I", dest="include", action="append", metavar="DIR", help="import directory (repeatable; default: .)"
    )
    run.add_argument(
        "-D", dest="defines", action="append", metavar="DEFINE", help="define (repeatable; default: ASSERT=all)"
    )
    run.add_argument(
        "--build-arg", action="append", default=[], metavar="ARG", help="extra argument for mojo build (repeatable)"
    )
    jobs = min(os.cpu_count() or 1, 4)
    run.add_argument(
        "--jobs", type=int, default=jobs, metavar="N", help="files to build at once (default: %(default)s)"
    )
    run.add_argument("--timeout", type=float, metavar="SECONDS", help="stop a program that runs longer than this")
    args = parser.parse_args(argv)
    for file in args.files:
        if not Path(file).is_file():
            run.error(f"no such file: {file}")
    args.include = args.include or ["."]
    args.defines = args.defines or ["ASSERT=all"]
    args.jobs = max(1, args.jobs)
    return args


def _run_all(args: argparse.Namespace, processes: ProcessRunner, recorder: Recorder) -> bool:
    """Builds the files in parallel and runs them in order; returns whether all of them succeeded."""
    root = Path.cwd()
    cache = root / _CACHE
    cache.mkdir(exist_ok=True)
    (cache / ".gitignore").write_text("*\n")
    options = BuildOptions(
        root=root, include=tuple(args.include), defines=tuple(args.defines), extra_args=tuple(args.build_arg)
    )
    builder = Builder(options, cache, processes, args.jobs, recorder.compiler)

    succeeded = True
    pool = ThreadPoolExecutor(args.jobs)
    try:
        builds = {file: pool.submit(builder.build, Path(os.path.abspath(file))) for file in args.files}
        for file, build in builds.items():
            try:
                binary = build.result()
            except BuildError as error:
                _say(f"{file} did not build\n{error}")
                succeeded = False
                continue
            with recorder.measure(file) as env:
                completed = processes.run([binary], cwd=root, timeout=args.timeout, env=env)
            print(completed.stdout, end="", flush=True)
            print(completed.stderr, end="", file=sys.stderr, flush=True)
            if completed.timed_out:
                _say(f"{file} ran for more than {args.timeout:g} seconds, so its coverage is lost")
            elif completed.returncode < 0:
                _say(f"{file} crashed with signal {-completed.returncode}, so its coverage is lost")
            elif completed.returncode:
                _say(f"{file} exited with code {completed.returncode}")
            succeeded = succeeded and completed.returncode == 0 and not completed.timed_out
    finally:
        # Before waiting for the pool, so that Ctrl-C also stops the builds.
        processes.close()
        pool.shutdown(cancel_futures=True)
    return succeeded


def _say(message: str) -> None:
    print(f"mojo-cov: {message}", file=sys.stderr, flush=True)
