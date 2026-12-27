"""Runs child processes that can always be killed, along with anything they started."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Completed:
    returncode: int
    """The exit code, or minus the signal number that ended the process."""
    stdout: str
    stderr: str
    timed_out: bool = False


class ProcessRunner:
    """Starts each child in its own process group and remembers which are still running."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: set[subprocess.Popen[str]] = set()
        self._closed = False

    def run(
        self,
        command: Sequence[str | os.PathLike[str]],
        cwd: Path,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> Completed:
        """Runs `command` to its end, with `env` added to this process's environment."""
        with self._lock:
            if self._closed:
                raise RuntimeError("the test session is over")
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env={**os.environ, **(env or {})},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            self._live.add(process)
        try:
            timed_out = False
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(process)
                stdout, stderr = process.communicate()
            return Completed(process.returncode, stdout, stderr, timed_out)
        finally:
            # Only still running if something interrupted `communicate`, such as Ctrl-C.
            if process.poll() is None:
                _kill(process)
                process.wait()
            with self._lock:
                self._live.discard(process)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Kills everything still running and refuses to start more."""
        with self._lock:
            self._closed = True
            for process in self._live:
                _kill(process)


def _kill(process: subprocess.Popen[str]) -> None:
    # macOS reports a process group that has only zombies left as a permission error.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
