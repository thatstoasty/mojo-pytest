"""Checks Mojo's declarations of C constants and structs against the C headers.

Mojo says what it thinks each value, size and offset is, and a C compiler says whether that is right.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from mojo_pytest.process import ProcessRunner
from mojo_pytest.report import Outcome, TestResult
from mojo_pytest.scanner import strip_strings_and_comments


@dataclass(frozen=True)
class CAbi:
    """Mojo declarations to compare with C headers. Each one is a test.

    Assign it to a module-level name in a Python test file.
    """

    sources: str | Sequence[str]
    """Patterns for the Mojo files with the declarations, relative to pytest's root directory."""
    headers: str | Sequence[str]
    """The C headers to include, in order."""
    constants: str = ""
    """A regular expression that matches the whole name of each constant to check."""
    structs: Mapping[str, str] = field(default_factory=dict)
    """The structs to check: the Mojo name, and the C type as `sizeof` takes it."""
    ignore: Collection[str] = ()
    """Names that `constants` matches but that shouldn't be checked."""
    cflags: Sequence[str] = ()
    """Extra arguments for the C compiler."""
    missing: Literal["fail", "skip"] = "fail"
    """What happens to a constant that the headers don't declare."""

    def __post_init__(self) -> None:
        if self.missing not in ("fail", "skip"):
            raise ValueError(f"missing must be 'fail' or 'skip', not {self.missing!r}")
        if isinstance(self.cflags, str):
            raise TypeError("cflags must be a list of arguments, not a string")


class CAbiError(Exception):
    """The declarations could not be checked; the message is what the user should see."""


@dataclass(frozen=True)
class Declaration:
    name: str
    c_name: str
    module: str
    path: Path
    line: int
    """The one-based line it is on."""
    is_struct: bool


@dataclass(frozen=True)
class _Check:
    """One line of C that only compiles if it is true."""

    declaration: str
    code: str
    subject: str
    """What it is about, in C."""
    expected: int | None = None
    """Mojo's value, or None if this only checks that `subject` exists."""


_CONSTANT = re.compile(r"^comptime[ \t]+(\w+)[ \t]*[:=]", re.MULTILINE)
_STRUCT = re.compile(r"^struct[ \t]+(\w+)", re.MULTILINE)
_EVALUATES = re.compile(r"expression evaluates to '(\d+) == ")

_GENERATOR = """\
from std.sys import align_of, size_of
{imports}


def _cabi_constant(name: StaticString, value: Int64):
    print("cabi", "constant", name, value, sep="\\t")


def _cabi_struct[T: AnyType](name: StaticString):
    comptime r = reflect[T]
    print("cabi", "struct", name, size_of[T](), align_of[T](), sep="\\t")
    comptime names = r.field_names()
    comptime types = r.field_types()
    comptime for i in range(r.field_count()):
        comptime field = names[i]
        print("cabi", "field", name, field, r.field_offset[index=i](), size_of[types[i]](), sep="\\t")


def main():
{body}
"""


def find_declarations(spec: CAbi, root: Path, include_dirs: Iterable[Path]) -> list[Declaration]:
    """Finds what `spec` asks to check, without compiling anything.

    Raises:
        CAbiError: If something it names isn't there, so that a mistake can't pass by checking nothing.
    """
    patterns = [spec.sources] if isinstance(spec.sources, str) else spec.sources
    files: set[Path] = set()
    for pattern in patterns:
        matches = {path for path in root.glob(pattern) if path.is_file()}
        if not matches:
            raise CAbiError(f"no files match {pattern!r} in {root}")
        files |= matches
    try:
        wanted = re.compile(spec.constants) if spec.constants else None
    except re.error as error:
        raise CAbiError(f"constants={spec.constants!r} is not a valid regular expression: {error}") from error

    dirs = list(include_dirs)
    constants: dict[str, Declaration] = {}
    structs: dict[str, Declaration] = {}
    for path in sorted(files):
        code = strip_strings_and_comments(path.read_text(encoding="utf-8"))
        for pattern, found in (_CONSTANT, constants), (_STRUCT, structs):
            for match in pattern.finditer(code):
                name = match[1]
                if found is structs:
                    if name not in spec.structs:
                        continue
                    c_name = spec.structs[name]
                elif wanted and wanted.fullmatch(name) and name not in spec.ignore:
                    c_name = name
                else:
                    continue
                line = code.count("\n", 0, match.start()) + 1
                if other := constants.get(name) or structs.get(name):
                    raise CAbiError(f"{name} is defined twice: {other.path}:{other.line} and {path}:{line}")
                found[name] = Declaration(name, c_name, _module_name(path, dirs), path, line, found is structs)

    if wanted and not constants:
        raise CAbiError(f"no constants match {spec.constants!r}")
    if absent := [name for name in spec.structs if name not in structs]:
        raise CAbiError(f"structs not found in the sources: {', '.join(absent)}")
    if not constants and not structs:
        raise CAbiError("nothing to check: set constants, structs or both")
    return [*constants.values(), *structs.values()]


def _module_name(path: Path, include_dirs: list[Path]) -> str:
    """The name to import `path` by."""
    parents = [directory.resolve() for directory in include_dirs]
    parents = [directory for directory in parents if path.resolve().is_relative_to(directory)]
    if not parents:
        raise CAbiError(f"{path} is not in any import directory; add one to mojo_include")
    # With both `.` and `src`, a file in `src` is imported from there.
    nearest = max(parents, key=lambda directory: len(directory.parts))
    parts = path.resolve().relative_to(nearest).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(part.isidentifier() for part in parts):
        raise CAbiError(f"{path} can't be imported from {nearest}")
    return ".".join(parts)


def generator_source(declarations: Iterable[Declaration]) -> str:
    """Writes a Mojo program that prints the value or layout of each declaration."""
    modules: dict[str, list[str]] = {}
    body: list[str] = []
    for d in declarations:
        # Named one by one, because `import *` leaves out names that start with `_`.
        modules.setdefault(d.module, []).append(d.name)
        call = f'_cabi_struct[{d.name}]("{d.name}")' if d.is_struct else f'_cabi_constant("{d.name}", Int64({d.name}))'
        body.append(f"    {call}")
    imports = [f"from {module} import {', '.join(names)}" for module, names in sorted(modules.items())]
    return _GENERATOR.format(imports="\n".join(imports), body="\n".join(body))


def check(
    spec: CAbi,
    declarations: Sequence[Declaration],
    facts: str,
    processes: ProcessRunner,
    cc: Sequence[str],
    include: Iterable[Path],
    root: Path,
) -> dict[str, TestResult]:
    """Compares `facts`, which the generated program printed, with the headers.

    Raises:
        CAbiError: If the C compiler can't be run, or fails because of something other than a declaration.
    """
    checks = _checks(declarations, facts)
    headers = [spec.headers] if isinstance(spec.headers, str) else spec.headers
    # `offsetof` is a macro from stddef.h.
    prelude = [f"#include <{header}>" for header in ("stddef.h", *headers)]
    with tempfile.TemporaryDirectory(prefix="mojo-pytest-") as directory:
        file = Path(directory) / "cabi_check.c"
        file.write_text("\n".join([*prelude, *(c.code for c in checks)]) + "\n", encoding="utf-8")
        command = [*cc, "-std=gnu11", "-fsyntax-only"]
        # As system headers, so that an error in one of their macros is reported where the macro is used.
        for path in include:
            command += ["-isystem", str(path)]
        try:
            # The messages are read below, so they mustn't be translated.
            version = processes.run([*cc, "--version"], cwd=root, env={"LC_ALL": "C"})
            if "clang" in version.stdout:
                command.append("-ferror-limit=0")  # It stops after 20 errors otherwise.
            compiled = processes.run([*command, *spec.cflags, str(file)], cwd=root, env={"LC_ALL": "C"})
        except OSError as error:
            raise CAbiError(f"could not run the C compiler `{' '.join(cc)}`: {error}; set mojo_cc or CC") from error

    errors: dict[int, str] = {}
    actual: dict[int, int] = {}
    located = re.compile(rf"{re.escape(str(file))}:(\d+):(?:\d+:)? (error|note): (.*)")
    for text in compiled.stderr.splitlines():
        match = located.match(text)
        index = int(match[1]) - len(prelude) - 1 if match else -1
        if match and index >= 0:
            if match[2] == "error":
                errors.setdefault(index, match[3])
            elif value := _EVALUATES.match(match[3]):
                actual[index] = int(value[1])
        elif re.search(r"\berror: ", text):
            raise CAbiError(f"the C compiler failed:\n{compiled.stderr.strip()}")
    if compiled.returncode != 0 and not errors:
        output = compiled.stderr.strip() or f"exit code {compiled.returncode}"
        raise CAbiError(f"the C compiler failed:\n{output}")
    return _results(spec, declarations, checks, errors, actual, ", ".join(headers))


def _checks(declarations: Iterable[Declaration], facts: str) -> list[_Check]:
    """Turns each fact into lines of C. A line that only checks existence comes before those that need it."""
    c_names = {d.name: d.c_name for d in declarations}
    checks: list[_Check] = []
    seen: set[str] = set()

    def exists(name: str, subject: str, expression: str) -> None:
        # Unlike `#ifdef`, this also finds enum members. The array has one element either way.
        code = f"extern char mojo_cabi_{len(checks)}[sizeof({expression}) ? 1 : 1];"
        checks.append(_Check(name, code, subject))

    def equals(name: str, expression: str, value: str) -> None:
        # Compared as unsigned, because C has no literal for the lowest signed value.
        expected = int(value)
        code = f'_Static_assert((unsigned long long)({expression}) == {expected % 2**64}ULL, "mismatch");'
        checks.append(_Check(name, code, expression, expected))

    for line in facts.splitlines():
        # Anything else was printed by the modules themselves.
        if not line.startswith("cabi\t"):
            continue
        _, kind, name, *values = line.split("\t")
        c_name = c_names[name]
        if kind == "field":
            c_field = f"(({c_name} *)0)->{values[0]}"
            exists(name, f"{c_name}.{values[0]}", c_field)
            equals(name, f"offsetof({c_name}, {values[0]})", values[1])
            equals(name, f"sizeof({c_field})", values[2])
            continue
        seen.add(name)
        exists(name, c_name, c_name)
        if kind == "constant":
            equals(name, c_name, values[0])
        else:
            equals(name, f"sizeof({c_name})", values[0])
            equals(name, f"_Alignof({c_name})", values[1])
    if absent := [name for name in c_names if name not in seen]:
        raise CAbiError(f"the generated program printed nothing for {', '.join(absent)}")
    return checks


def _results(
    spec: CAbi,
    declarations: Iterable[Declaration],
    checks: Sequence[_Check],
    errors: Mapping[int, str],
    actual: Mapping[int, int],
    headers: str,
) -> dict[str, TestResult]:
    problems: dict[str, list[str]] = {}
    undeclared: set[str] = set()
    usable = True
    for index, c in enumerate(checks):
        if c.expected is None:
            usable = c.declaration not in undeclared and index not in errors
            if index in errors and c.declaration not in undeclared:
                problems.setdefault(c.declaration, []).append(f"can't check {c.subject} in C: {errors[index]}")
                # A declaration's own existence is always its first check; the later ones are fields.
                if index == 0 or checks[index - 1].declaration != c.declaration:
                    undeclared.add(c.declaration)
        elif usable and index in errors:
            if index in actual:
                value = actual[index]
                if c.expected < 0 and value >= 2**63:
                    value -= 2**64
                problem = f"{c.subject} is {c.expected} in Mojo, but {value} in C"
            else:
                problem = f"{c.subject} is {c.expected} in Mojo, but not in C"
            problems.setdefault(c.declaration, []).append(problem)

    results: dict[str, TestResult] = {}
    for d in declarations:
        if d.name not in problems:
            results[d.name] = TestResult(Outcome.PASSED)
        elif d.name in undeclared and not d.is_struct and spec.missing == "skip":
            results[d.name] = TestResult(Outcome.SKIPPED, f"{d.c_name} is not declared by {headers}")
        else:
            lines = "\n".join(problems[d.name])
            results[d.name] = TestResult(
                Outcome.FAILED, f"{lines}\n\n{d.path}:{d.line}: {d.name} doesn't match {headers}"
            )
    return results
