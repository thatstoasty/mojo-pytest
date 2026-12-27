"""Builds test files with `mojo build`, reusing a binary until something it was built from changes."""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mojo_pytest.process import Completed, ProcessRunner
from mojo_pytest.scanner import imported_modules

SOURCE_SUFFIXES = (".mojo", ".🔥")
PACKAGE_SUFFIXES = (".mojoc", ".mojopkg", ".📦")
# Enough to switch between a few sets of flags, or branches, without rebuilding.
_BINARIES_KEPT = 3
_BUILD_ATTEMPTS = 3
_SLOT_POLL_SECONDS = 0.02


class BuildError(Exception):
    """A test file could not be built; the message is what the user should see."""


@dataclass(frozen=True)
class BuildOptions:
    root: Path
    """The directory `mojo` runs in, and that relative paths start from."""
    mojo: str = "mojo"
    include: tuple[str, ...] = (".",)
    defines: tuple[str, ...] = ()
    extra_args: tuple[str, ...] = ()

    def flags(self) -> list[str]:
        flags: list[str] = []
        for path in self.include:
            flags += ["-I", path]
        for define in self.defines:
            flags += ["-D", define]
        return flags + list(self.extra_args)

    def include_dirs(self) -> list[Path]:
        dirs = list(self.include)
        for arg, following in zip(self.extra_args, (*self.extra_args[1:], "")):
            if arg == "-I":
                dirs.append(following)
            elif arg.startswith("-I"):
                dirs.append(arg[2:])
        return [self.root / path for path in dirs]


class Compiler(Protocol):
    """Turns one test file into a binary. `Builder` decides when to, and keeps the result."""

    def describe(self, processes: ProcessRunner, root: Path) -> list[str]:
        """Describes what it uses besides `mojo`, so that binaries are rebuilt when that changes.

        Compilers that make different binaries must have different descriptions.
        """
        ...

    def compile(
        self, processes: ProcessRunner, mojo: str, options: BuildOptions, path: Path, output: Path
    ) -> Completed:
        """Builds `path` into `output`, whose directory is kept for as long as the binary is."""
        ...


class MojoCompiler:
    """Runs plain `mojo build`."""

    def describe(self, processes: ProcessRunner, root: Path) -> list[str]:
        return []

    def compile(
        self, processes: ProcessRunner, mojo: str, options: BuildOptions, path: Path, output: Path
    ) -> Completed:
        command = [mojo, "build", *options.flags(), str(path), "-o", str(output)]
        return processes.run(command, cwd=options.root)


@dataclass(frozen=True)
class _SourceFile:
    digest: str
    imports: frozenset[str]


class Builder:
    """Turns test files into binaries. Safe to call from several threads and several processes."""

    def __init__(
        self,
        options: BuildOptions,
        cache_dir: Path,
        processes: ProcessRunner,
        jobs: int = 1,
        compiler: Compiler | None = None,
    ) -> None:
        """Creates a builder.

        Args:
            options: How to run `mojo build`.
            cache_dir: Where binaries are kept. Builders that share it cooperate through lock files.
            processes: Runs the compiler.
            jobs: How many builds may run at once, counting every builder that shares `cache_dir`.
            compiler: What to build with, if not plain `mojo build`.
        """
        self._options = options
        self._cache_dir = cache_dir
        self._jobs = jobs
        self._processes = processes
        self._compiler = compiler or MojoCompiler()
        self._sources: dict[tuple[Path, int, int], _SourceFile] = {}
        self._toolchain_lock = threading.Lock()
        self._toolchain: tuple[str, str] | None = None

    def build(self, path: Path) -> Path:
        """Returns a binary built from `path` as it is now, waiting if it is already being built.

        Raises:
            BuildError: If the file doesn't compile or `mojo` can't be found.
        """
        mojo, toolchain = self._find_toolchain()
        file_dir = self._file_dir(path)
        with _locked(file_dir / "lock"):
            return self._build_locked(path, file_dir, mojo, toolchain)

    def build_unless_busy(self, path: Path) -> Path | None:
        """Like `build`, but returns None at once if another thread or process is building `path`."""
        mojo, toolchain = self._find_toolchain()
        file_dir = self._file_dir(path)
        try:
            with _locked(file_dir / "lock", wait=False):
                return self._build_locked(path, file_dir, mojo, toolchain)
        except BlockingIOError:
            return None

    def _file_dir(self, path: Path) -> Path:
        location = hashlib.sha256(str(path).encode()).hexdigest()[:8]
        file_dir = self._cache_dir / f"{path.stem}-{location}"
        file_dir.mkdir(parents=True, exist_ok=True)
        return file_dir

    def _build_locked(self, path: Path, file_dir: Path, mojo: str, toolchain: str) -> Path:
        for _ in range(_BUILD_ATTEMPTS):
            fingerprint = self._fingerprint(path, toolchain)
            binary = file_dir / fingerprint / path.stem
            if binary.is_file():
                os.utime(binary.parent)
                return binary

            binary.parent.mkdir(exist_ok=True)
            partial = binary.with_name(f"{binary.name}.partial")
            with self._job_slot():
                result = self._compiler.compile(self._processes, mojo, self._options, path, partial)
            if result.returncode != 0:
                shutil.rmtree(binary.parent)
                output = (result.stderr + result.stdout).strip()
                raise BuildError(output or f"mojo build exited with code {result.returncode}")
            # An edit made during the build would leave a binary filed under sources it wasn't
            # built from, and a later run would trust it.
            if self._fingerprint(path, toolchain) == fingerprint:
                partial.replace(binary)
                _prune(file_dir)
                return binary
            shutil.rmtree(binary.parent)
        raise BuildError(f"{path.name} or something it imports kept changing while it was being built")

    @contextmanager
    def _job_slot(self) -> Iterator[None]:
        """Waits for one of the `jobs` lock files that stand for builds allowed to run at once.

        The system releases a lock when its process ends, so a killed worker can't lose a slot.
        """
        slots = self._cache_dir / "slots"
        slots.mkdir(exist_ok=True)
        while not self._processes.closed:
            for number in range(self._jobs):
                with (slots / str(number)).open("w") as slot:
                    try:
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    yield
                    return
            time.sleep(_SLOT_POLL_SECONDS)
        raise BuildError("the test session ended before this file was built")

    def _find_toolchain(self) -> tuple[str, str]:
        """Finds `mojo` and describes everything outside the project that affects a build."""
        with self._toolchain_lock:
            if self._toolchain is None:
                name = self._options.mojo
                # A virtual environment's `mojo` sits next to its Python even when it isn't activated.
                beside_python = str(Path(sys.executable).parent)
                mojo = shutil.which(name) or shutil.which(name, path=beside_python)
                if mojo is None:
                    raise BuildError(f"could not find `{name}`; put it on PATH or set `mojo_executable`")
                version = self._processes.run([mojo, "--version"], cwd=self._options.root)
                if version.returncode != 0:
                    raise BuildError(f"`{mojo} --version` failed:\n{version.stderr.strip()}")
                description = [mojo, version.stdout, *_installed_packages(Path(mojo))]
                description += self._compiler.describe(self._processes, self._options.root)
                self._toolchain = (mojo, "\n".join(description))
            return self._toolchain

    def _fingerprint(self, path: Path, toolchain: str) -> str:
        digest = hashlib.sha256()
        for part in (toolchain, str(self._options.root), str(path), *self._options.flags()):
            digest.update(part.encode() + b"\0")
        for arg in self._options.extra_args:
            linked = self._options.root / arg
            if linked.is_file():
                digest.update(self._read(linked).digest.encode())
        for dependency in sorted(self._dependencies(path)):
            digest.update(f"{dependency}\0{self._read(dependency).digest}\0".encode())
        return digest.hexdigest()[:16]

    def _dependencies(self, path: Path) -> set[Path]:
        """Finds the project files that `path` is built from, including itself.

        It errs towards too many: importing any part of a package counts as all of it, and a name
        found in several import directories counts as all of them. Names it can't find belong to
        installed packages, which the toolchain description covers.
        """
        found: set[Path] = set()
        listed: set[tuple[Path, str]] = set()
        search_dirs = [path.parent, *self._options.include_dirs()]
        pending = [path]
        while pending:
            file = pending.pop()
            if file in found:
                continue
            found.add(file)
            for module in self._read(file).imports:
                name = module.lstrip(".")
                level = len(module) - len(name)
                name = name.split(".")[0]
                roots = [file.parents[level - 1]] if level else search_dirs
                for root in roots:
                    # Most files in a package import the same few packages; list each one once.
                    if (root, name) not in listed:
                        listed.add((root, name))
                        pending += _files_named(root, name)
        return found

    def _read(self, path: Path) -> _SourceFile:
        stat = path.stat()
        key = (path, stat.st_mtime_ns, stat.st_size)
        source = self._sources.get(key)
        if source is None:
            data = path.read_bytes()
            text = data.decode(errors="replace") if path.suffix in SOURCE_SUFFIXES else ""
            source = _SourceFile(hashlib.sha256(data).hexdigest(), frozenset(imported_modules(text)))
            self._sources[key] = source
        return source


def _files_named(root: Path, name: str) -> Iterator[Path]:
    """Finds everything `import name` could mean in `root`; an empty name means `root` itself."""
    if (root / name).is_dir():
        yield from _mojo_files(root / name)
    if name:
        for suffix in (*SOURCE_SUFFIXES, *PACKAGE_SUFFIXES):
            file = root / f"{name}{suffix}"
            if file.is_file():
                yield file


def _mojo_files(directory: Path) -> Iterator[Path]:
    for file in directory.rglob("*"):
        hidden = any(part.startswith(".") for part in file.relative_to(directory).parts)
        if file.suffix in (*SOURCE_SUFFIXES, *PACKAGE_SUFFIXES) and not hidden and file.is_file():
            yield file


def _installed_packages(mojo: Path) -> Iterator[str]:
    """Describes the Mojo packages installed in the environment, such as conda ones."""
    prefixes = {mojo.parent.parent, mojo.resolve().parent.parent}
    if conda_prefix := os.environ.get("CONDA_PREFIX"):
        prefixes.add(Path(conda_prefix))
    for prefix in sorted(prefixes):
        for file in sorted((prefix / "lib" / "mojo").rglob("*")):
            if file.is_file():
                stat = file.stat()
                yield f"{file} {stat.st_size} {stat.st_mtime_ns}"


def _prune(file_dir: Path) -> None:
    """Drops all but the most recently used binaries of one test file."""
    builds = sorted((d for d in file_dir.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime)
    for build in builds[:-_BINARIES_KEPT]:
        shutil.rmtree(build)


@contextmanager
def _locked(path: Path, wait: bool = True) -> Iterator[None]:
    """Holds a lock that excludes other threads, pytest-xdist workers, and pytest sessions.

    Raises:
        BlockingIOError: If something else holds the lock and `wait` is False.
    """
    with path.open("w") as file:
        fcntl.flock(file, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
