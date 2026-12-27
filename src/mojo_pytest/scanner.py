"""Finds the tests and imports in Mojo source without compiling it."""

from __future__ import annotations

import re
from dataclasses import dataclass

# Triple-quoted strings come first so `"""` isn't read as an empty string and an open quote. The
# single-line forms stop at the end of the line, so a quote this misreads can't swallow the file.
_STRING_OR_COMMENT = re.compile(
    r'''"""(?:\\.|[^\\])*?"""'''
    r"""|'''(?:\\.|[^\\])*?'''"""
    r'''|"(?:\\.|[^"\\\n])*"?'''
    r"""|'(?:\\.|[^'\\\n])*'?"""
    r"""|\#[^\n]*""",
    re.DOTALL,
)
_NOT_NEWLINE = re.compile(r"[^\n]")
_FUNCTION = re.compile(r"^def[ \t]+(\w+)", re.MULTILINE)
_REGISTERED = re.compile(r"\.test\[\s*(\w+)\s*\]")
_QUIET = re.compile(r"\bquiet\s*=\s*True\b")
_IMPORT = re.compile(
    r"^[ \t]*(?:from[ \t]+(?P<source>\.*[ \t]*[\w.]*)[ \t]+import\b|import[ \t]+(?P<modules>[^\n;]+))",
    re.MULTILINE,
)

SCRIPT_ITEM = "main"
"""The item name for a file that doesn't use `TestSuite`, which can only run as a whole."""


@dataclass(frozen=True)
class MojoTest:
    name: str
    line: int
    """The zero-based line of the function's `def`, as pytest wants it."""


@dataclass(frozen=True)
class Scan:
    tests: tuple[MojoTest, ...]
    is_script: bool
    """Whether `main()` runs as one test because the file registers no tests we can select."""
    has_main: bool
    quiet: bool
    """Whether the suite runs with `quiet=True`, so that passing prints no report."""


def strip_strings_and_comments(source: str) -> str:
    """Blanks strings and comments, keeping every line and column where it was."""
    return _STRING_OR_COMMENT.sub(lambda m: _NOT_NEWLINE.sub(" ", m[0]), source)


def scan(source: str) -> Scan:
    """Finds the tests a file's `TestSuite` will register.

    `discover_tests[__functions_in_module()]` registers module-scope functions named `test_*`;
    `suite.test[f]()` registers `f`, whatever its name.
    """
    code = strip_strings_and_comments(source)
    lines: dict[str, int] = {}
    line = position = 0
    for match in _FUNCTION.finditer(code):
        # Counted from the previous function, because counting from the top each time is slow in a long file.
        line += code.count("\n", position, match.start())
        position = match.start()
        lines[match[1]] = line

    names: list[str] = []
    if "__functions_in_module" in code:
        names += [name for name in lines if name.startswith("test_")]
    names += _REGISTERED.findall(code)
    tests = tuple(MojoTest(name, lines.get(name, 0)) for name in dict.fromkeys(names))

    has_main = "main" in lines
    if not tests and has_main:
        return Scan((MojoTest(SCRIPT_ITEM, lines["main"]),), True, True, False)
    if not has_main:
        # Kept so that the caller can tell a test file that forgot `main()` from a helper module.
        tests = tuple(MojoTest(n, line) for n, line in lines.items() if n.startswith("test_"))
    return Scan(tests, False, has_main, bool(_QUIET.search(code)))


def imported_modules(source: str) -> set[str]:
    """Lists the modules a file imports, as written: `pkg.mod`, or `.mod` when relative."""
    modules: set[str] = set()
    for match in _IMPORT.finditer(strip_strings_and_comments(source)):
        if match["source"] is not None:
            modules.add(re.sub(r"\s", "", match["source"]))
        else:
            modules.update(part.split()[0] for part in match["modules"].split(",") if part.strip())
    return modules
