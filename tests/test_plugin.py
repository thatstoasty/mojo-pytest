"""End-to-end tests: pytest runs real Mojo files."""

import re
import shutil
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not (shutil.which("mojo") or (Path(sys.executable).parent / "mojo").exists()), reason="needs mojo"
)

IMPORTS = "from std.testing import TestSuite, assert_equal\n"
MAIN = "\n\ndef main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n"

OUTCOMES = f'''"""Docs.

def test_in_docs() raises:
    pass
"""
from std.os import abort, getenv, setenv
from std.sys import exit
from std.testing import TestSuite, assert_equal
from helper import two


def test_ok() raises:
    print("printed by test_ok")
    assert_equal(two(), 2)


def test_bad() raises:
    print("printed by test_bad")
    assert_equal(1 + 1, 3, "math is hard")


def test_abort() raises:
    abort("boom")


def test_after_abort() raises:
    pass


def test_skipped() raises:
    assert_equal(1, 2)


def test_setup_in_main() raises:
    assert_equal(getenv("SET_IN_MAIN"), "yes")


def test_exits_early() raises:
    exit(0)


def main() raises:
    _ = setenv("SET_IN_MAIN", "yes")
    var suite = TestSuite.discover_tests[__functions_in_module()]()
    suite.skip[test_skipped]()
    suite^.run()
'''


def write(pytester, **files):
    for name, text in files.items():
        (pytester.path / f"{name}.mojo").write_text(text)


def test_outcomes(pytester):
    write(pytester, test_outcomes=OUTCOMES, helper="def two() -> Int:\n    return 2\n")
    pytester.makepyfile(test_python="def test_python():\n    pass")
    result = pytester.runpytest_subprocess("-v", "-rs", "--junitxml=junit.xml")
    result.assert_outcomes(passed=4, failed=3, skipped=1)
    result.stdout.fnmatch_lines(
        [
            "test_outcomes.mojo::test_ok PASSED*",
            "test_outcomes.mojo::test_bad FAILED*",
            "test_outcomes.mojo::test_abort FAILED*",
            "test_outcomes.mojo::test_after_abort PASSED*",
            "test_outcomes.mojo::test_skipped SKIPPED*",
            "test_outcomes.mojo::test_setup_in_main PASSED*",
            "test_outcomes.mojo::test_exits_early FAILED*",
            "test_python.py::test_python PASSED*",
            "`left == right` comparison failed:",
            "   left: 2",
            "  right: 3",
            "  reason: math is hard",
            "*test_outcomes.mojo:19: AssertionError",
            "*Captured stdout call*",
            "printed by test_bad",
            "crashed with SIG*",
            "ABORT: *boom",
            "exited with code 0 without a test report*",
            "SKIPPED [[]1[]] test_outcomes.mojo:30: skipped by the TestSuite in main()",
        ]
    )
    result.stdout.no_fnmatch_line("*printed by test_ok*")
    result.stdout.no_fnmatch_line("*Unhandled exception*")
    assert 'name="test_bad"' in (pytester.path / "junit.xml").read_text()


def test_build_errors_and_scripts(pytester):
    write(
        pytester,
        test_broken=f'{IMPORTS}\ndef test_x() raises:\n    var a: Int = "nope"\n\ndef test_y() raises:\n    pass\n{MAIN}',
        test_no_main="def test_z() raises:\n    pass\n",
        test_script='def main() raises:\n    raise Error("script failed")\n',
        test_script_ok="def main():\n    pass\n",
        test_helpers="def helper():\n    pass\n",
    )
    result = pytester.runpytest_subprocess("--continue-on-collection-errors")
    result.assert_outcomes(passed=1, failed=1, errors=3)
    output = result.stdout.str()
    # The summary at the end repeats whole messages when pytest runs in CI.
    reports = output.partition("short test summary info")[0]
    assert reports.count("error: cannot implicitly convert") == 1
    assert "the compiler's output is with this file's first error" in output
    assert "test_no_main.mojo has test functions but no main()" in output
    assert "script failed" in output


def test_selection_options_and_cache(pytester):
    write(
        pytester,
        test_a=f"{IMPORTS}\ndef test_one() raises:\n    pass\n\ndef test_two() raises:\n    pass\n{MAIN}",
        test_never_built="this is not Mojo\ndef test_other() raises:\n    pass\n" + MAIN,
        prop=(
            "from std.sys.defines import get_defined_int\n"
            f"{IMPORTS}\ndef test_define() raises:\n"
            f'    assert_equal(get_defined_int["ANSWER"](), 42)\n{MAIN}'
        ),
    )
    pytester.makeini("[pytest]\nmojo_defines = ANSWER=42\nmojo_jobs = 1")
    # Only the selected file is built, or the broken one would show up as an error.
    pytester.runpytest_subprocess("-k", "test_one").assert_outcomes(passed=1, deselected=2)
    pytester.runpytest_subprocess("test_a.mojo::test_two").assert_outcomes(passed=1)
    assert len(list(pytester.path.glob(".pytest_cache/d/mojo/test_a-*/*/test_a"))) == 1
    # A file named on the command line needn't match mojo_files.
    pytester.runpytest_subprocess("prop.mojo").assert_outcomes(passed=1)
    pytester.runpytest_subprocess("-m", "not mojo").assert_outcomes(deselected=3)
    collected = pytester.runpytest_subprocess("--collect-only", "-q")
    collected.stdout.fnmatch_lines(["test_a.mojo::test_one", "test_a.mojo::test_two"])


def test_timeout(pytester):
    write(
        pytester,
        test_slow=(
            f"from std.time import sleep\n{IMPORTS}\ndef test_hangs() raises:\n    sleep(60.0)\n\n"
            f"def test_quick() raises:\n    pass\n{MAIN}"
        ),
    )
    start = time.monotonic()
    result = pytester.runpytest_subprocess("--mojo-timeout", "2")
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["timed out after 2s"])
    assert time.monotonic() - start < 45


def test_xdist_and_missing_mojo(pytester):
    pytest.importorskip("xdist")
    write(pytester, test_a=OUTCOMES, helper="def two() -> Int:\n    return 2\n")
    result = pytester.runpytest_subprocess("-n", "2")
    result.assert_outcomes(passed=3, failed=3, skipped=1)
    result.stdout.fnmatch_lines(["*test_a.mojo:19: AssertionError"])
    result = pytester.runpytest_subprocess("-o", "mojo_executable=no-such-mojo", "-k", "test_ok")
    result.assert_outcomes(errors=1, deselected=6)
    assert re.search("could not find `no-such-mojo`", result.stdout.str())
