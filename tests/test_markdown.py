import shutil
import sys
from pathlib import Path

import pytest

from mojo_pytest.markdown import find_examples

needs_mojo = pytest.mark.skipif(
    not (shutil.which("mojo") or (Path(sys.executable).parent / "mojo").exists()), reason="needs mojo"
)


def test_finds_complete_examples():
    text = """```mojo
before()
```
# The `Thing::open` method!
```python
# not a heading
```
```mojo
one()
```
~~~Mojo,no_run
```
two()
~~~
```mojo snippet
...
```
````markdown
```mojo
nested()
```
````
## List ##
- item
  ```mojo no_run
  if x:
      three()

  ```
Inline ```mojo``` code.
```mojo
unclosed()"""
    found = [(e.name, e.line, e.code, e.runs) for e in find_examples(text)]
    assert found == [
        ("example", 0, "before()\n", True),
        ("the-thingopen-method", 7, "one()\n", True),
        ("the-thingopen-method-2", 10, "```\ntwo()\n", False),
        ("list", 24, "if x:\n    three()\n\n", False),
        ("list-2", 30, "unclosed()\n", True),
    ]


README = """# shapes

```mojo
from shapes import area

def main() raises:
    print("area", area(2))
    with open("made_by_example.txt", "w") as file:
        file.write("x")
```

## Errors

```mojo
def main() raises:
    var a: Int = "nope"
```

```mojo
def main() raises:
    raise Error("example failed")
```

```mojo
from std.testing import assert_equal

def main() raises:
    assert_equal(1, 2)
```

```mojo
var values = [1, 2]
```

## Other

```mojo no_run
def main() raises:
    raise Error("this must not run")
```

```mojo snippet
...
```
"""


@needs_mojo
def test_examples_are_tests(pytester):
    (pytester.path / "README.md").write_text(README)
    (pytester.path / "shapes.mojo").write_text("def area(side: Int) -> Int:\n    return side * side\n")
    # Only collected when asked for.
    pytester.runpytest_subprocess("--collect-only").assert_outcomes()

    result = pytester.runpytest_subprocess("-v", "-rP", "README.md")
    result.assert_outcomes(passed=2, failed=2, errors=2)
    result.stdout.fnmatch_lines(["README.md::shapes PASSED*", "README.md::other PASSED*", "area 4"])
    output = result.stdout.str()
    assert f"{pytester.path / 'README.md'}:16:" in output
    assert f"{pytester.path / 'README.md'}:28:" in output
    assert "example failed" in output
    assert output.partition("short test summary info")[0].count("start the block with ```mojo snippet") == 1
    assert "/examples/example_" not in output
    assert not list(pytester.path.rglob("made_by_example.txt"))

    pytester.makeini("[pytest]\nmojo_markdown = README.md")
    pytester.runpytest_subprocess("-k", "shapes").assert_outcomes(passed=1, deselected=5)


@needs_mojo
def test_build_args_add_to_the_settings(pytester):
    pytester.makeini("[pytest]\nmojo_defines = A=1\nmojo_build_args = -D B=2")
    (pytester.path / "test_defines.mojo").write_text(
        "from std.sys.defines import get_defined_int\nfrom std.testing import assert_equal\n\n"
        "def main() raises:\n"
        '    assert_equal(get_defined_int["A"](), 1)\n    assert_equal(get_defined_int["B"](), 2)\n'
        '    assert_equal(get_defined_int["C"](), 3)\n    assert_equal(get_defined_int["D"](), 4)\n'
    )
    result = pytester.runpytest_subprocess("--mojo-build-args=-D C=3", "--mojo-build-args", "-D D=4")
    result.assert_outcomes(passed=1)
    result = pytester.runpytest_subprocess("--mojo-build-args='")
    assert "--mojo-build-args: No closing quotation" in result.stderr.str()
