"""Describes a series of numbers, using Mojo for the arithmetic."""

import mojo.importer  # noqa: F401  Lets Python import .mojo files, compiling them on first use.

import stats_native


def summarize(name: str, values: list[float]) -> str:
    if not values:
        return f"{name}: no data"
    mean = stats_native.mean(values)
    deviation = stats_native.standard_deviation(values)
    return f"{name}: {mean:.2f} ± {deviation:.2f} (n={len(values)})"
