"""Reads what a `TestSuite` binary prints when it runs a single test."""

from __future__ import annotations

import re
import signal
from dataclasses import dataclass
from enum import Enum, auto

from mojo_pytest.process import Completed


class Outcome(Enum):
    PASSED = auto()
    FAILED = auto()
    SKIPPED = auto()


@dataclass(frozen=True)
class TestResult:
    outcome: Outcome
    message: str = ""


_REPORT = re.compile(
    r"\n?^Running \d+ tests for .*?^Summary \[[^\n]*(?:\n+Test suite' [^\n]* 'failed![^\n]*)?\n*",
    re.DOTALL | re.MULTILINE,
)
_UNHANDLED = re.compile(
    r"^stack trace was not collected\.[^\n]*\n|^Unhandled exception caught during execution:[ \t]*\n?",
    re.MULTILINE,
)
_LOCATED = re.compile(r"At (?P<where>.+?:\d+):\d+: (?P<kind>\w+): (?P<message>.*)", re.DOTALL)
_ABORT = re.compile(r"^ABORT: .*", re.MULTILINE)
_NOT_REGISTERED = "test not found in suite"


def read_result(name: str, completed: Completed, quiet: bool, timeout: float | None) -> TestResult:
    """Decides what happened to test `name`, which ran alone with `--only`."""
    if stopped := _stopped_early(completed, timeout):
        return stopped

    output = f"{completed.stdout}\n{completed.stderr}"
    # A test can print anything, including text like a report line; the real report comes last.
    lines = re.findall(rf"^ +(pass|fail|skip) \[ [\d.]+ \] {re.escape(name)}[ \t]*$((?:\n      .*)*)", output, re.M | re.I)
    status, error = lines[-1] if lines else ("", "")
    status = status.lower()

    if status == "fail":
        return TestResult(Outcome.FAILED, _format_error(error))
    if completed.returncode != 0:
        if status:
            return TestResult(Outcome.FAILED, f"exited with code {completed.returncode} after the test finished")
        reason = _UNHANDLED.sub("", completed.stderr).strip()
        if _NOT_REGISTERED in reason:
            reason += "\n(main() doesn't register this test with its TestSuite)"
        return TestResult(
            Outcome.FAILED, f"exited with code {completed.returncode} without a test report\n{reason}".strip()
        )
    if status == "skip":
        return TestResult(Outcome.SKIPPED, "skipped by the TestSuite in main()")
    if status == "pass" or quiet:
        return TestResult(Outcome.PASSED)
    return TestResult(
        Outcome.FAILED,
        "exited with code 0 without a test report, so the test may not have run\n"
        "(does it call exit(), or does main() not run its TestSuite?)",
    )


def read_script_result(completed: Completed, timeout: float | None) -> TestResult:
    """Decides what happened to a file that ran as a whole, where only the exit code counts."""
    if stopped := _stopped_early(completed, timeout):
        return stopped
    if completed.returncode == 0:
        return TestResult(Outcome.PASSED)
    reason = _UNHANDLED.sub("", completed.stderr).strip()
    return TestResult(Outcome.FAILED, reason or f"exited with code {completed.returncode}")


def without_report(text: str) -> str:
    """Removes the suite's own report, leaving what the test printed."""
    return _UNHANDLED.sub("", _REPORT.sub("", text))


def _stopped_early(completed: Completed, timeout: float | None) -> TestResult | None:
    if completed.timed_out:
        return TestResult(Outcome.FAILED, f"timed out after {timeout:g}s")
    if completed.returncode < 0:
        number = -completed.returncode
        try:
            description = signal.Signals(number).name
        except ValueError:
            description = f"signal {number}"
        message = f"crashed with {description}"
        if abort := _ABORT.search(f"{completed.stdout}\n{completed.stderr}"):
            message += f"\n{abort[0]}"
        return TestResult(Outcome.FAILED, message)
    return None


def _format_error(error: str) -> str:
    """Undoes the report's indentation, and moves an assertion's location to the end as pytest does."""
    text = "\n".join(line[6:] for line in error.lstrip("\n").split("\n"))
    if located := _LOCATED.fullmatch(text):
        return f"{located['message']}\n\n{located['where']}: {located['kind']}"
    return text or "failed without an error message"
