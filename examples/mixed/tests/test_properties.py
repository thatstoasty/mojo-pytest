"""Checks the Mojo functions against Python's `statistics`, on inputs that Hypothesis makes up."""

import statistics

import pytest
from hypothesis import given
from hypothesis import strategies as st

from report import stats_native

numbers = st.lists(st.floats(min_value=-1e6, max_value=1e6), min_size=1, max_size=50)


def close_to(expected, values):
    # Rounding errors grow with the size of the inputs, even if the result is near zero.
    return pytest.approx(expected, abs=1e-9 * max(1.0, *map(abs, values)))


@given(numbers)
def test_mean_agrees_with_python(values):
    assert stats_native.mean(values) == close_to(statistics.fmean(values), values)


@given(numbers)
def test_standard_deviation_agrees_with_python(values):
    assert stats_native.standard_deviation(values) == close_to(statistics.pstdev(values), values)
