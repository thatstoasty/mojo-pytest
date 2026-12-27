# Mixed Python and Mojo example

A small project whose Python and Mojo tests both run with `pytest`.

| Path | What it is |
| --- | --- |
| `src/stats/` | A Mojo package |
| `src/stats_native.mojo` | A Python extension module, written in Mojo, that wraps `stats` |
| `src/report/` | A Python package that calls `stats_native` |
| `tests/test_stats.mojo` | Mojo tests for `stats`, run by mojo-pytest |
| `tests/test_report.py` | Python tests for `report` and `stats_native` |
| `tests/test_properties.py` | Compares the Mojo functions with Python's `statistics`, on inputs from [Hypothesis](https://hypothesis.readthedocs.io) |
| `tests/test_benchmarks.py` | Times the Mojo functions against Python ones, with [pytest-benchmark](https://pytest-benchmark.readthedocs.io) |

From this directory:

```bash
pixi run tests
```

`pixi run mojo_tests` and `pixi run python_tests` run one language at a time, using the `mojo` marker that mojo-pytest adds. Arguments go to pytest, as in `pixi run tests -k mean -v`.

## With other pytest plugins

- **pytest-randomly** shuffles the Mojo tests along with the Python ones on every run. Repeat an order with `pixi run tests --randomly-seed=N`, using the seed printed at the top.
- **pytest-html** puts both languages in one report: `pixi run report` writes `report.html`.
- **pytest-benchmark** only runs each benchmark once, untimed, in a normal run. `pixi run benchmarks` times them.

The benchmarks show what calling Mojo from Python costs. For 10,000 numbers, Mojo's `standard_deviation` is about 5 times faster than the Python loop, but its `mean` is about 4 times slower than Python's built-in `sum`. Each call first copies the Python list into a Mojo one, so the work has to be worth more than the copy.

`pytest.ini` sets the two import paths: `pythonpath` for Python and `mojo_include` for Mojo. Python compiles `stats_native.mojo` when it is first imported, through `mojo.importer`; mojo-pytest isn't involved in that.
