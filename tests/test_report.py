from mojo_pytest.process import Completed
from mojo_pytest.report import Outcome, read_result, read_script_result, without_report

HEADER = "\nRunning 2 tests for /p/test_x.mojo \n"
SUMMARY = "--------\nSummary [ 0.030 ] 2 tests run: 1 passed , 0 failed , 1 skipped \n"
PASS = HEADER + "    pass [ 0.030 ] test_a\n    skip [ 0.001 ] test_b\n" + SUMMARY + "\n"
FAIL = (
    "stack trace was not collected. Enable stack trace collection with environment variable `X`\n"
    "Unhandled exception caught during execution: \n"
    "Running 2 tests for /p/test_x.mojo \n"
    "    fail [ 0.016 ] test_a\n"
    "      At /p/test_x.mojo:15:17: AssertionError: `left == right` comparison failed:\n"
    "         left: 2\n        right: 3\n      \n      end\n"
    "    skip [ 0.001 ] test_b\n" + SUMMARY + "Test suite' /p/test_x.mojo 'failed! \n\n"
)


def read(completed, name="test_a", quiet=False):
    return read_result(name, completed, quiet, 5.0)


def test_pass_and_skip():
    assert read(Completed(0, PASS, "")).outcome is Outcome.PASSED
    assert read(Completed(0, PASS, ""), "test_b").outcome is Outcome.SKIPPED


def test_failure_message_ends_with_its_location():
    result = read(Completed(1, "", FAIL))
    assert result.outcome is Outcome.FAILED
    assert result.message == (
        "`left == right` comparison failed:\n   left: 2\n  right: 3\n\nend\n\n/p/test_x.mojo:15: AssertionError"
    )


def test_output_that_looks_like_a_report_line_does_not_win():
    fake = "    pass [ 0.001 ] test_a\n"
    assert read(Completed(1, fake, FAIL)).outcome is Outcome.FAILED


def test_exit_without_a_report_is_a_failure():
    result = read(Completed(0, "hi\n", ""))
    assert result.outcome is Outcome.FAILED and "without a test report" in result.message
    assert read(Completed(0, "hi\n", ""), quiet=True).outcome is Outcome.PASSED
    assert "code 3" in read(Completed(3, "", "")).message


def test_nonzero_exit_after_a_pass_is_a_failure():
    assert "after the test finished" in read(Completed(1, PASS, "")).message


def test_unregistered_test():
    error = "Unhandled exception caught during execution: explicitly allowed test not found in suite: test_a\n"
    assert "doesn't register this test" in read(Completed(1, "", error)).message


def test_crash_and_timeout():
    crash = read(Completed(-5, "ABORT: /p/x.mojo:1:1: boom\n#0 0x0\n", ""))
    assert crash.message == "crashed with SIGTRAP\nABORT: /p/x.mojo:1:1: boom"
    assert read(Completed(-9, "", "", timed_out=True)).message == "timed out after 5s"
    assert read_script_result(Completed(-11, "", ""), None).message == "crashed with SIGSEGV"


def test_script_result():
    assert read_script_result(Completed(0, "", ""), None).outcome is Outcome.PASSED
    failed = read_script_result(Completed(1, "", "Unhandled exception caught during execution: nope\n"), None)
    assert failed.message == "nope"


def test_without_report_keeps_the_tests_own_output():
    assert without_report("before\n" + PASS + "after\n") == "before\nafter\n"
    assert without_report("warning\n" + FAIL) == "warning\n"
