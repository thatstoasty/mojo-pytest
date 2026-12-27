"""Finds the Mojo examples in a Markdown file."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

MARKDOWN_SUFFIXES = (".md", ".markdown")

# Any indentation is allowed, because a block inside a list item is indented.
_FENCE = re.compile(r"(?P<indent>[ \t]*)(?P<fence>`{3,}(?=[^`]*$)|~{3,})(?P<info>.*)")
_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(?P<title>.*?)[ \t#]*")


@dataclass(frozen=True)
class Example:
    name: str
    """The heading it is under, as in a link to it, with a number if that heading has several."""
    line: int
    """The zero-based line of the opening fence."""
    code: str
    runs: bool
    """Whether to run it, and not only build it."""


def find_examples(text: str) -> Iterator[Example]:
    """Yields the blocks fenced as `mojo`, except those also marked `snippet`."""
    lines = text.splitlines()
    names: set[str] = set()
    heading = "example"
    number = 0
    while number < len(lines):
        start = number
        number += 1
        if title := _HEADING.fullmatch(lines[start]):
            heading = _slug(title["title"]) or "example"
            continue
        if not (opening := _FENCE.fullmatch(lines[start])):
            continue

        fence = opening["fence"]
        closing = re.compile(rf"[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*")
        code: list[str] = []
        while number < len(lines) and not closing.fullmatch(lines[number]):
            code.append(_dedent(lines[number], len(opening["indent"])))
            number += 1
        number += 1

        language, *marks = re.split(r"[\s,]+", opening["info"].strip().lower())
        if language == "mojo" and "snippet" not in marks:
            name = _unused(heading, names)
            names.add(name)
            yield Example(name, start, "\n".join(code) + "\n", "no_run" not in marks)


def _slug(title: str) -> str:
    return re.sub(r"\s+", "-", re.sub(r"[^\w\s-]", "", title.lower()).strip())


def _dedent(line: str, width: int) -> str:
    """Removes the indentation that the opening fence had, as far as `line` has it."""
    return line[min(width, len(line) - len(line.lstrip(" \t"))) :]


def _unused(name: str, taken: set[str]) -> str:
    candidate, count = name, 1
    while candidate in taken:
        count += 1
        candidate = f"{name}-{count}"
    return candidate
