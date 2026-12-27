"""Times the Mojo functions against Python ones that do the same arithmetic."""

import math

import pytest

from report import stats_native

VALUES = [float(n % 97) for n in range(10_000)]


def python_mean(values):
    return sum(values) / len(values)


def python_standard_deviation(values):
    center = python_mean(values)
    return math.sqrt(sum((value - center) ** 2 for value in values) / len(values))


@pytest.mark.benchmark(group="mean")
@pytest.mark.parametrize("mean", [stats_native.mean, python_mean], ids=["mojo", "python"])
def test_mean_speed(benchmark, mean):
    assert benchmark(mean, VALUES) == pytest.approx(python_mean(VALUES))


@pytest.mark.benchmark(group="standard deviation")
@pytest.mark.parametrize(
    "standard_deviation", [stats_native.standard_deviation, python_standard_deviation], ids=["mojo", "python"]
)
def test_standard_deviation_speed(benchmark, standard_deviation):
    assert benchmark(standard_deviation, VALUES) == pytest.approx(python_standard_deviation(VALUES))
