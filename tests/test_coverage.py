import json
import shutil
import sys
from pathlib import Path

import pytest

pytest.importorskip("pytest_cov")

from mojo_pytest.coverage import MojoReporter, uncounted_lines  # noqa: E402

BESIDE_PYTHON = Path(sys.executable).parent
needs_tools = pytest.mark.skipif(
    not all(shutil.which(tool) or (BESIDE_PYTHON / tool).exists() for tool in ("mojo", "clang", "llvm-cov")),
    reason="needs mojo, clang and llvm-cov",
)

INI = "[pytest]\nmojo_coverage = true\nmojo_include = src\npythonpath = src\n"
CONFIG = "[run]\nplugins = mojo_pytest.coverage\n"
MAIN = "\n\ndef main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n"

SHAPES = '''"""Docs."""


def absolute(x: Int) raises -> Int:
    if x == -999:
        raise Error("unlucky")
    var result = x
    if x < 0:
        result = result * -1
    return result


def never_called(x: Int) -> Int:
    var doubled = x * 2
    return doubled


struct Square:
    var side: Int

    def __init__(out self, side: Int):
        self.side = side

    def area(self) -> Int:
        return self.side * self.side

    def never_called(self) -> Int:
        return self.side
'''
TESTS = f"""from shapes import Square, absolute
from std.os import abort
from std.testing import TestSuite, assert_equal


def test_absolute() raises:
    assert_equal(absolute(2), 2)


def test_negative() raises:
    assert_equal(absolute(-2), 2)


def test_square() raises:
    assert_equal(Square(3).area(), 9)


def test_fails() raises:
    _ = absolute(-999)


def test_crashes() raises:
    abort("boom")
{MAIN}"""


@pytest.fixture
def project(pytester):
    pytester.makeini(INI)
    files = {
        ".coveragerc": CONFIG,
        "src/shapes.mojo": SHAPES,
        "src/untested.mojo": "def forgotten() -> Int:\n    return 1\n",
        "src/native.mojo": "@export\ndef PyInit_native() abi(.c) -> PythonObject:\n    abort()\n",
        "src/python_side.py": "def f():\n    return 1\n\n\ndef g():\n    return 2\n",
        "tests/test_shapes.mojo": TESTS,
        "tests/test_python.py": "import python_side\n\ndef test_f():\n    assert python_side.f() == 1\n",
    }
    for name, text in files.items():
        path = pytester.path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    return pytester


def missing(pytester):
    """Maps each file in the JSON report to its uncovered lines."""
    report = json.loads((pytester.path / "coverage.json").read_text())
    return {name: file["missing_lines"] for name, file in report["files"].items()}


EXPECTED = {
    "src/shapes.mojo": [13, 14, 15, 27, 28],
    "src/untested.mojo": [1, 2],
    "src/python_side.py": [6],
}


@needs_tools
def test_one_report_for_both_languages(project):
    options = ("--cov=src", "--cov-report=json")
    result = project.runpytest_subprocess(*options, "--cov-context=test")
    result.assert_outcomes(passed=4, failed=2)
    result.stdout.no_fnmatch_line("*profiling:*")
    assert missing(project) == EXPECTED

    from coverage import CoverageData

    data = CoverageData(str(project.path / ".coverage"))
    data.read()
    contexts = data.contexts_by_lineno(str((project.path / "src/shapes.mojo").resolve()))
    assert contexts[9] == ["tests/test_shapes.mojo::test_negative|run"]
    assert not list(project.path.glob(".coverage.*"))

    # From cached binaries, in several processes, and only for the tests that ran.
    pytest.importorskip("xdist")
    project.runpytest_subprocess(*options, "-n", "2").assert_outcomes(passed=4, failed=2)
    assert missing(project) == EXPECTED
    project.runpytest_subprocess(*options, "-k", "test_absolute").assert_outcomes(passed=1, deselected=5)
    assert missing(project)["src/shapes.mojo"] == [6, 9, 13, 14, 15, 21, 22, 24, 25, 27, 28]

    # An edit moves the lines, and leaves nothing behind from before it.
    source = project.path / "src/shapes.mojo"
    source.write_text("\n\n" + source.read_text())
    project.runpytest_subprocess(*options)
    assert missing(project)["src/shapes.mojo"] == [line + 2 for line in EXPECTED["src/shapes.mojo"]]


@needs_tools
def test_default_import_directory_and_settings(pytester):
    """Imports from the root directory, chosen in coverage.py's configuration."""
    pytester.makeini("[pytest]\nmojo_coverage = true\n")
    (pytester.path / ".coveragerc").write_text(
        f"{CONFIG}source = .\nrelative_files = true\nomit = tests/*\n    pkg/skipped.mojo\n"
    )
    for name, text in {
        "pkg/__init__.mojo": "from .used import one\n",
        "pkg/used.mojo": "def one() -> Int:\n    return 1\n",
        "pkg/skipped.mojo": "def two() -> Int:\n    return 2\n",
        "tests/test_pkg.mojo": (
            "from pkg import one\nfrom std.testing import TestSuite, assert_equal\n\n\n"
            f"def test_one() raises:\n    assert_equal(one(), 1)\n{MAIN}"
        ),
    }.items():
        path = pytester.path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    pytester.runpytest_subprocess("--cov", "--cov-report=json").assert_outcomes(passed=1)
    assert missing(pytester) == {"pkg/__init__.mojo": [], "pkg/used.mojo": []}


@needs_tools
def test_same_code_in_two_directories(pytester, monkeypatch):
    """Mojo's own cache would answer the second build with the first one's paths."""
    for name in ("first", "second"):
        root = pytester.path / name
        root.mkdir()
        (root / "pytest.ini").write_text("[pytest]\nmojo_coverage = true\n")
        (root / ".coveragerc").write_text(CONFIG)
        (root / "one.mojo").write_text("def one() -> Int:\n    return 1\n")
        (root / "test_one.mojo").write_text(
            "from one import one\nfrom std.testing import TestSuite\n\n\n"
            f"def test_one() raises:\n    _ = one()\n{MAIN}"
        )
        monkeypatch.chdir(root)
        pytester.runpytest_subprocess("--cov=one", "--cov-report=json").assert_outcomes(passed=1)
        report = json.loads((root / "coverage.json").read_text())
        assert report["totals"]["percent_covered"] == 100


@needs_tools
def test_off_unless_asked_for(project):
    options = ("--cov=src", "--cov-report=json", "-k", "test_python or test_absolute")
    project.runpytest_subprocess("-o", "mojo_coverage=false", *options).assert_outcomes(passed=2, deselected=4)
    assert missing(project) == {"src/python_side.py": [6]}
    # Without --cov there is nothing to report to.
    project.runpytest_subprocess("-k", "test_absolute").assert_outcomes(passed=1, deselected=5)
    assert not (project.path / ".mojo-coverage.json").exists()


@needs_tools
def test_clang_that_cannot_compile(project, monkeypatch):
    clang = project.path / "bin/clang"
    clang.parent.mkdir()
    clang.write_text("#!/bin/sh\n[ \"$1\" = --version ] || { echo 'error: bad attribute' >&2; exit 1; }\n")
    clang.chmod(0o755)
    monkeypatch.setenv("PATH", str(clang.parent), prepend=":")
    result = project.runpytest_subprocess("--cov=src", "-k", "test_absolute")
    result.assert_outcomes(errors=1, deselected=5)
    result.stdout.fnmatch_lines(["*It may be too old for this Mojo.", "error: bad attribute"])


def test_settings_it_cannot_work_with(project):
    def error(*options):
        result = project.runpytest_subprocess("--cov=src", *options)
        assert result.ret == pytest.ExitCode.USAGE_ERROR
        return result.stderr.str()

    assert "can't measure branches" in error("--cov-branch")
    (project.path / ".coveragerc").write_text("")
    assert 'plugins = ["mojo_pytest.coverage"]' in error()


def test_uncounted_functions():
    source = (
        "def called():\n    pass\n\n"
        '@inline(.always)\ndef inlined():\n    pass\n\n'
        'def never(\n    x: Int,\n) -> Int:\n    """Docs."""\n\n    return x\n\n'
        '@always_inline("nodebug")\n@staticmethod\ndef older_spelling():\n    pass\n\n'
        "trait T:\n    def on_its_own_line(self):\n        ...\n    def on_one_line(self): ...\n"
        '    def documented(self):\n        """Docs."""\n\n'
        "struct S:\n    def method(self):\n        def nested():\n            pass\n        nested()\nvar after = 1\n"
    )
    assert uncounted_lines(source, {1, 2}) == {8, 13, 28, 29, 30, 31}
    # A counted line anywhere in a function means that Mojo compiled it.
    assert uncounted_lines(source, {1, 13, 31}) == {29, 30}


def test_pragma_excludes_a_line_or_function(tmp_path):
    source = tmp_path / "a.mojo"
    source.write_text("def f():  # pragma: no cover\n    pass\n\ndef g():\n    pass\n    pass  # pragma: no cover\n")
    reporter = MojoReporter(str(source), tmp_path / "none.json")
    assert reporter.lines() == {1, 2, 4, 5, 6}
    assert reporter.excluded_lines() == {1, 2, 6}


PASSING = TESTS.split("def test_fails")[0].rstrip() + "\n" + MAIN


def mojo_cov(pytester, *args):
    return pytester.run(BESIDE_PYTHON / "mojo-cov", "run", "-I", "src", "--source", "src", *args)


def missing_in_lcov(path):
    """Maps each file in an lcov report to its uncovered lines."""
    found = {}
    for line in path.read_text().splitlines():
        kind, _, value = line.partition(":")
        if kind == "SF":
            lines = found[value] = []
        elif kind == "DA":
            number, hits = value.split(",")
            assert hits in ("0", "1")
            if hits == "0":
                lines.append(int(number))
    return found


@needs_tools
def test_command_writes_lcov(project):
    # It needs no plugin setting, and the branch setting is for Python.
    (project.path / ".coveragerc").write_text("[run]\nbranch = true\nparallel = true\n")
    (project.path / "tests/test_shapes.mojo").write_text(PASSING)
    result = mojo_cov(project, "--lcov", "out/coverage.info", "tests/test_shapes.mojo")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*3 passed*"])
    expected = {"src/shapes.mojo": [6, 13, 14, 15, 27, 28], "src/untested.mojo": [1, 2]}
    assert missing_in_lcov(project.path / "out/coverage.info") == expected
    assert not list(project.path.glob(".coverage")) + list(project.path.glob(".mojo-coverage.json"))


@needs_tools
def test_command_carries_on_after_a_failure(project):
    tests = project.path / "tests"
    (tests / "test_passing.mojo").write_text(PASSING)
    (tests / "test_broken.mojo").write_text("def main():\n    nonsense\n")
    files = [f"tests/test_{name}.mojo" for name in ("broken", "shapes", "passing")]
    result = mojo_cov(project, "--lcov", "coverage.info", *files)
    assert result.ret == 1
    result.stderr.fnmatch_lines(["*test_broken.mojo did not build", "*test_shapes.mojo crashed with signal *"])
    assert missing_in_lcov(project.path / "coverage.info")["src/shapes.mojo"] == [6, 13, 14, 15, 27, 28]


@needs_tools
def test_command_writes_a_data_file(project):
    (project.path / "tests/test_shapes.mojo").write_text(PASSING)
    assert mojo_cov(project, "tests/test_shapes.mojo").ret == 0
    assert project.run(sys.executable, "-m", "coverage", "json").ret == 0
    assert missing(project)["src/shapes.mojo"] == [6, 13, 14, 15, 27, 28]


def test_command_cannot_start(project):
    result = mojo_cov(project, "tests/no_such_file.mojo")
    assert result.ret == 2
    result.stderr.fnmatch_lines(["*no such file: tests/no_such_file.mojo"])
    (project.path / ".coveragerc").write_text("")
    result = mojo_cov(project, "tests/test_shapes.mojo")
    assert result.ret == 2
    result.stderr.fnmatch_lines(["*plugins = *mojo_pytest.coverage*"])


def test_command_does_not_load_pytest(pytester):
    code = "import sys, mojo_pytest.cli, mojo_pytest.coverage; sys.exit('pytest' in sys.modules)"
    assert pytester.run(sys.executable, "-c", code).ret == 0
