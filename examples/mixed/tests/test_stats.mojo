"""Tests the Mojo package directly, without going through Python."""

from stats import mean, standard_deviation
from std.testing import TestSuite, assert_almost_equal, assert_equal, assert_raises


def test_mean() raises:
    assert_equal(mean([1.0, 2.0, 6.0]), 3.0)


def test_mean_of_nothing_raises() raises:
    with assert_raises(contains="no values"):
        _ = mean([])


def test_standard_deviation() raises:
    assert_almost_equal(standard_deviation([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]), 2.0)


def test_standard_deviation_of_equal_values_is_zero() raises:
    assert_equal(standard_deviation([3.0, 3.0]), 0.0)


def main() raises:
    TestSuite.discover_tests[__functions_in_module()]().run()
