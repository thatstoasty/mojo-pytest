"""Tests the Python code, and the Mojo extension module it calls."""

import pytest

from report import stats_native, summarize


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([1, 2, 6], "load: 3.00 ± 2.16 (n=3)"),
        ([5.0], "load: 5.00 ± 0.00 (n=1)"),
        ([], "load: no data"),
    ],
    ids=["several", "one", "none"],
)
def test_summarize(values, expected):
    assert summarize("load", values) == expected


def test_mojo_errors_become_python_exceptions():
    with pytest.raises(Exception, match="mean of no values"):
        stats_native.mean([])
