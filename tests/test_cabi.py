import os
import re
import shutil
import sys
from pathlib import Path

import pytest

from mojo_pytest.cabi import CAbi, CAbiError, check, find_declarations, generator_source
from mojo_pytest.process import ProcessRunner
from mojo_pytest.report import Outcome

CC = os.environ.get("CC", "cc")
needs_cc = pytest.mark.skipif(not shutil.which(CC), reason="needs a C compiler")
needs_mojo = pytest.mark.skipif(
    not (shutil.which("mojo") or (Path(sys.executable).parent / "mojo").exists()), reason="needs mojo"
)

HEADER = """
#define THING_OK 0
#define THING_LOW (-5)
#define THING_BIG 0xFFFFFFFFFFFFFFFFULL
enum thing_kind { THING_ENUM = 7 };
typedef struct { int count; void *data; } thing;
struct thing_hidden;
struct thing_bits { unsigned flag : 1; int after; };
"""

BINDINGS = '''"""Docs.
comptime THING_IN_DOCS: Int = 1
"""
from std.ffi import c_int

comptime THING_OK: c_int = 0
comptime THING_LOW: c_int = -5
comptime THING_ENUM = 7
comptime THING_BIG: UInt64 = 0xFFFFFFFFFFFFFFFF
comptime THING_LINKED = True
# comptime THING_COMMENT: Int = 1


struct thing(Movable):
    var count: c_int
    var data: Int
'''


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pkg" / "raw").mkdir(parents=True)
    (tmp_path / "pkg" / "raw" / "types.mojo").write_text(BINDINGS)
    (tmp_path / "include").mkdir()
    (tmp_path / "include" / "thing.h").write_text(HEADER)
    return tmp_path


def spec(**changes):
    settings = {
        "sources": "pkg/raw/*.mojo",
        "headers": "thing.h",
        "constants": r"THING_\w+",
        "ignore": {"THING_LINKED"},
    }
    return CAbi(**{**settings, **changes})


def test_finds_declarations(project):
    found = find_declarations(spec(structs={"thing": "struct thing"}), project, [project])
    assert [(d.name, d.c_name, d.module, d.line, d.is_struct) for d in found] == [
        ("THING_OK", "THING_OK", "pkg.raw.types", 6, False),
        ("THING_LOW", "THING_LOW", "pkg.raw.types", 7, False),
        ("THING_ENUM", "THING_ENUM", "pkg.raw.types", 8, False),
        ("THING_BIG", "THING_BIG", "pkg.raw.types", 9, False),
        ("thing", "struct thing", "pkg.raw.types", 14, True),
    ]
    # The nearest import directory decides the module's name.
    found = find_declarations(spec(), project, [project, project / "pkg"])
    assert {d.module for d in found} == {"raw.types"}
    assert "from raw.types import THING_OK, THING_LOW, THING_ENUM, THING_BIG\n" in generator_source(found)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"sources": "nowhere/*.mojo"}, "no files match 'nowhere/*.mojo'"),
        ({"constants": "OTHER_.*"}, "no constants match 'OTHER_.*'"),
        ({"constants": "("}, "not a valid regular expression"),
        ({"constants": ""}, "nothing to check"),
        ({"structs": {"thing": "thing", "gone": "gone"}}, "structs not found in the sources: gone"),
    ],
)
def test_checking_nothing_is_an_error(project, changes, message):
    with pytest.raises(CAbiError, match=re.escape(message)):
        find_declarations(spec(**changes), project, [project])


def test_ambiguous_or_unimportable_sources_are_errors(project):
    with pytest.raises(CAbiError, match="not in any import directory"):
        find_declarations(spec(), project, [project / "include"])
    (project / "pkg" / "raw" / "more.mojo").write_text("comptime THING_OK = 1\n")
    with pytest.raises(CAbiError, match="THING_OK is defined twice: .*more.mojo:1 and .*types.mojo:6"):
        find_declarations(spec(), project, [project])


def test_rejects_wrong_settings():
    with pytest.raises(ValueError, match="'ignore'"):
        spec(missing="ignore")
    with pytest.raises(TypeError, match="cflags"):
        spec(cflags="-DX")


def run_check(project, facts, bindings, cc=CC, **changes):
    """Checks `facts` as if the Mojo source in `bindings` had printed them."""
    (project / "pkg" / "raw" / "types.mojo").write_text(bindings)
    settings = spec(**changes)
    declarations = find_declarations(settings, project, [project])
    text = "".join("cabi\t" + "\t".join(fact.split()) + "\n" for fact in facts)
    results = check(settings, declarations, text, ProcessRunner(), [cc], [project / "include"], project)
    return {name: (result.outcome, result.message.partition("\n\n")[0]) for name, result in results.items()}


@needs_cc
def test_compares_constants(project):
    values = {"THING_OK": 1, "THING_LOW": -5, "THING_ENUM": 7, "THING_BIG": -1, "THING_NEW": 3}
    facts = [f"constant {name} {value}" for name, value in values.items()]
    bindings = "".join(f"comptime {name} = {value}\n" for name, value in values.items())

    results = run_check(project, facts, bindings, missing="skip")
    # Not every compiler says what the C value is.
    assert results["THING_OK"][0] is Outcome.FAILED
    assert results["THING_OK"][1] in ("THING_OK is 1 in Mojo, but 0 in C", "THING_OK is 1 in Mojo, but not in C")
    for name in ("THING_LOW", "THING_ENUM", "THING_BIG"):
        assert results[name] == (Outcome.PASSED, "")
    assert results["THING_NEW"] == (Outcome.SKIPPED, "THING_NEW is not declared by thing.h")

    outcome, message = run_check(project, facts, bindings)["THING_NEW"]
    assert outcome is Outcome.FAILED and message.startswith("can't check THING_NEW in C: ")


@needs_cc
def test_compares_structs(project):
    structs = {name: name for name in ("thing", "hidden", "bits", "wrong")}
    structs |= {"hidden": "struct thing_hidden", "bits": "struct thing_bits", "wrong": "thing"}
    facts = [
        "struct thing 16 8", "field thing count 0 4", "field thing data 8 8",
        "struct hidden 8 8", "field hidden x 0 8",
        "struct bits 8 4", "field bits flag 0 4", "field bits after 4 4",
        "struct wrong 16 4", "field wrong count 0 8", "field wrong gone 8 8",
    ]  # fmt: skip
    bindings = "".join(f"struct {name}(Movable):\n    pass\n" for name in structs)
    results = run_check(project, facts, bindings, constants="", structs=structs, missing="skip")

    assert results["thing"] == (Outcome.PASSED, "")
    # A struct that can't be checked is always a failure, and its fields add nothing.
    assert results["hidden"][0] is Outcome.FAILED
    assert results["hidden"][1].startswith("can't check struct thing_hidden in C: ")
    assert "\n" not in results["hidden"][1]
    assert results["bits"][1].startswith("can't check struct thing_bits.flag in C: ")
    lines = results["wrong"][1].splitlines()
    assert [line.partition(" in ")[0] for line in lines] == [
        "_Alignof(thing) is 4",
        "sizeof(((thing *)0)->count) is 8",
        "can't check thing.gone",
    ]


@needs_cc
def test_reports_every_mismatch(project):
    """Clang stops after 20 errors by default."""
    names = [f"THING_{number}" for number in range(50)]
    (project / "include" / "thing.h").write_text("".join(f"#define {name} 1\n" for name in names))
    bindings = "".join(f"comptime {name} = 2\n" for name in names)
    results = run_check(project, [f"constant {name} 2" for name in names], bindings)
    assert {outcome for outcome, _ in results.values()} == {Outcome.FAILED}


@needs_cc
def test_compiler_problems_are_not_mismatches(project):
    facts, bindings = ["constant THING_OK 0"], "comptime THING_OK = 0\n"
    with pytest.raises(CAbiError, match="missing.h"):
        run_check(project, facts, bindings, headers=["missing.h"], missing="skip")
    with pytest.raises(CAbiError, match="the C compiler failed"):
        run_check(project, facts, bindings, cflags=["--no-such-flag"])
    with pytest.raises(CAbiError, match="set mojo_cc or CC"):
        run_check(project, facts, bindings, cc="no-such-compiler")
    with pytest.raises(CAbiError, match="printed nothing for THING_OK"):
        run_check(project, [], bindings)


@pytest.fixture
def abi_project(pytester):
    """The same project, for a pytest run of its own."""
    raw = pytester.path / "pkg" / "raw"
    raw.mkdir(parents=True)
    for package in (raw.parent, raw):
        (package / "__init__.mojo").write_text("")
    (raw / "types.mojo").write_text(BINDINGS)
    include = pytester.path / "include"
    include.mkdir()
    (include / "thing.h").write_text(HEADER)
    pytester.makeini("[pytest]\nmojo_c_include = include")
    pytester.makepyfile(
        test_abi="from mojo_pytest.cabi import CAbi\n\n"
        "things = CAbi(\n    sources='pkg/raw/*.mojo', headers=['thing.h'], constants=r'THING_\\w+',\n"
        "    ignore={'THING_LINKED'}, structs={'thing': 'thing'}, missing='skip',\n)\n\n"
        "def test_python():\n    pass\n"
    )
    return pytester


@needs_cc
@needs_mojo
def test_declarations_are_tests(abi_project):
    result = abi_project.runpytest_subprocess("-v", "-m", "mojo")
    result.assert_outcomes(passed=5, deselected=1)
    result.stdout.fnmatch_lines(["test_abi.py::things::THING_LOW PASSED*", "test_abi.py::things::thing PASSED*"])

    types = abi_project.path / "pkg" / "raw" / "types.mojo"
    changed = BINDINGS.replace("THING_OK: c_int = 0", "THING_OK: c_int = 1").replace("data: Int", "data: c_int")
    types.write_text(changed + "\n\ncomptime THING_NEW = 3\n")
    result = abi_project.runpytest_subprocess("-rs", "-m", "mojo", "-n", "2")
    result.assert_outcomes(passed=3, failed=2, skipped=1)
    result.stdout.fnmatch_lines_random(
        [
            "THING_OK is 1 in Mojo, but * in C",
            "sizeof(thing) is 8 in Mojo, but * in C",
            f"{types}:6: THING_OK doesn't match thing.h",
            "SKIPPED * THING_NEW is not declared by thing.h",
        ]
    )
    result = abi_project.runpytest_subprocess("test_abi.py::things::THING_ENUM")
    result.assert_outcomes(passed=1)


@needs_cc
@needs_mojo
def test_setup_problems_are_shown_once(abi_project):
    abi_project.makeini("[pytest]\nmojo_c_include = nowhere")
    result = abi_project.runpytest_subprocess("-m", "mojo")
    result.assert_outcomes(errors=5, deselected=1)
    output = result.stdout.str().partition("short test summary info")[0]
    assert output.count("the C compiler failed") == 1
    assert output.count("the reason is with its first error") == 4

    types = abi_project.path / "pkg" / "raw" / "types.mojo"
    types.write_text(BINDINGS + '\n\ncomptime THING_TEXT = "text"\n')
    result = abi_project.runpytest_subprocess("-m", "mojo", "-k", "THING_OK")
    result.assert_outcomes(errors=1, deselected=6)
    assert "THING_TEXT" in result.stdout.str()


def test_mistakes_are_collection_errors(abi_project):
    abi_project.makepyfile(
        test_abi="from mojo_pytest.cabi import CAbi\nthings = CAbi('pkg/raw/*.mojo', 'thing.h', 'NOPE')\n"
    )
    result = abi_project.runpytest_subprocess()
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*things: no constants match 'NOPE'*"])


@needs_cc
@needs_mojo
def test_generator_is_not_measured_by_coverage(abi_project):
    pytest.importorskip("pytest_cov")
    if not (shutil.which("clang") and shutil.which("llvm-cov")):
        pytest.skip("needs clang and llvm-cov")
    abi_project.makeini("[pytest]\nmojo_c_include = include\nmojo_coverage = true")
    (abi_project.path / ".coveragerc").write_text("[run]\nplugins = mojo_pytest.coverage\n")
    result = abi_project.runpytest_subprocess("--cov=pkg", "-m", "mojo")
    result.assert_outcomes(passed=5, deselected=1)
    assert "cabi_" not in result.stdout.str()
