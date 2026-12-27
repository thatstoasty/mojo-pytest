"""Summary statistics, in plain Mojo with no Python involved."""

from std.math import sqrt


def mean(values: List[Float64]) raises -> Float64:
    """Returns the average of `values`.

    Args:
        values: The numbers to average.

    Returns:
        Their arithmetic mean.

    Raises:
        Error: If `values` is empty.
    """
    if len(values) == 0:
        raise Error("mean of no values")
    var total = 0.0
    for value in values:
        total += value
    return total / Float64(len(values))


def standard_deviation(values: List[Float64]) raises -> Float64:
    """Returns the population standard deviation of `values`.

    Args:
        values: The numbers to measure.

    Returns:
        The square root of their mean squared distance from the mean.

    Raises:
        Error: If `values` is empty.
    """
    var center = mean(values)
    var squares = 0.0
    for value in values:
        squares += (value - center) ** 2
    return sqrt(squares / Float64(len(values)))
