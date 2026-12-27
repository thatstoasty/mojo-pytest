"""Builds test files with counters for each line, and reads what the counters say after a test.

`mojo build` can't do this itself, so clang compiles the LLVM code that Mojo generates and adds gcov
counters to it. A binary built this way writes the counters to files when it exits normally.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from mojo_pytest.builder import BuildOptions
from mojo_pytest.process import Completed, ProcessRunner

_LINE = re.compile(r" *(?P<count>-|#####|=====|\d+)\*?: *(?P<number>\d+):(?P<text>.*)")
_RUNTIME = "KGENCompilerRTShared"


@dataclass(frozen=True)
class Tools:
    clang: str
    llvm_cov: str


def find_tools() -> Tools | None:
    # As with `mojo`, they may be next to Python in an environment that isn't activated.
    beside_python = str(Path(sys.executable).parent)
    clang, llvm_cov = (shutil.which(name) or shutil.which(name, path=beside_python) for name in ("clang", "llvm-cov"))
    return Tools(clang, llvm_cov) if clang and llvm_cov else None


class GcovCompiler:
    """Does what `mojo build` does, adding counters to the project's own code.

    It leaves files that describe the counters next to the binary, which `read` needs.
    """

    def __init__(self, tools: Tools) -> None:
        self._tools = tools

    def describe(self, processes: ProcessRunner, root: Path) -> list[str]:
        return [self._tools.clang, processes.run([self._tools.clang, "--version"], cwd=root).stdout]

    def compile(
        self, processes: ProcessRunner, mojo: str, options: BuildOptions, path: Path, output: Path
    ) -> Completed:
        root = options.root
        include_dirs = options.include_dirs()
        measured_dirs = [root, *include_dirs]
        # Mojo records the path of an imported file the way its import directory was given.
        flags = [flag for directory in include_dirs for flag in ("-I", str(directory))] + options.flags()

        libraries = Path(mojo).parent.parent / "lib"
        if not any(libraries.glob(f"lib{_RUNTIME}.*")):
            reason = f"Mojo coverage needs Mojo from conda or pixi: there is no {_RUNTIME} in {libraries}"
            return Completed(1, "", reason)

        llvm_code = output.parent / "test.ll"
        # Mojo has a cache of its own, which ignores where files are. The same code in another directory,
        # such as a second checkout, would get LLVM code with the first one's paths. A define prevents that.
        location = hashlib.sha256("\0".join((str(path), *map(str, measured_dirs))).encode()).hexdigest()[:16]
        # Without optimization, or lines that were merged or removed would be missing from the counts.
        command = [mojo, "build", *flags, "-D", f"MOJO_PYTEST_LOCATION={location}", "--emit", "llvm", "-g", "-O0"]
        command += [str(path), "-o", str(llvm_code)]
        result = processes.run(command, cwd=root)
        if result.returncode != 0:
            return result

        # Counting only these leaves out the standard library, whose recorded paths are relative.
        measured = "|".join(sorted({re.escape(str(d)) for given in measured_dirs for d in (given, given.resolve())}))
        command = [self._tools.clang, "-O0", "-fPIC", "--coverage", f"-fprofile-filter-files=^({measured})/.*"]
        command += ["-Wno-override-module", str(llvm_code), "-o", str(output)]
        command += ["-L", str(libraries), f"-l{_RUNTIME}", "-lm", f"-Wl,-rpath,{libraries}"]
        command += _linker_flags(flags, root)
        # clang describes the counters in files where it runs, and binaries look for the same directory.
        result = processes.run(command, cwd=output.parent, env=_sdk(processes, root))
        llvm_code.unlink()
        if result.returncode != 0:
            hint = f"Could not compile for coverage with {self._tools.clang}. It may be too old for this Mojo.\n"
            return Completed(result.returncode, result.stdout, hint + result.stderr)
        return result


def _linker_flags(flags: list[str], root: Path) -> Iterator[str]:
    """Picks out what `mojo build` would have passed to the linker."""
    for flag, value in zip(flags, flags[1:]):
        if flag == "-Xlinker":
            yield from (flag, str(root / value) if (root / value).exists() else value)


def _sdk(processes: ProcessRunner, root: Path) -> dict[str, str]:
    """Tells a clang that didn't come with Xcode where the macOS libraries are."""
    if sys.platform != "darwin" or "SDKROOT" in os.environ:
        return {}
    return {"SDKROOT": processes.run(["xcrun", "--show-sdk-path"], cwd=root).stdout.strip()}


def environment(counters: Path) -> dict[str, str]:
    """Returns the variables that make a binary write its counters somewhere under `counters`."""
    return {"GCOV_PREFIX": str(counters)}


def read(processes: ProcessRunner, tools: Tools, counters: Path, root: Path) -> Iterator[tuple[Path, int, bool]]:
    """Yields each counted line under `counters` as its file, its number, and whether it ran.

    There is nothing to read if the program crashed. A line can come up more than once.
    """
    for directory in {file.parent for file in counters.rglob("*.gcda")}:
        names = sorted(file.name for file in directory.glob("*.gcda"))
        for name in names:
            description = Path(name).with_suffix(".gcno")
            (directory / description).symlink_to("/" / directory.relative_to(counters) / description)
        source = None
        output = processes.run([tools.llvm_cov, "gcov", "-t", "-o", str(directory), *names], cwd=root).stdout
        for match in filter(None, map(_LINE.fullmatch, output.splitlines())):
            number = int(match["number"])
            if number == 0:
                if match["text"].startswith("Source:"):
                    source = (root / match["text"].removeprefix("Source:")).resolve()
            elif source and match["count"] != "-":
                yield source, number, match["count"].isdigit() and match["count"] != "0"
