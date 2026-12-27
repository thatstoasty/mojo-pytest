# Mixed Python and Mojo example

A small project whose Python and Mojo tests both run with `pytest`.

| Path | What it is |
| --- | --- |
| `src/stats/` | A Mojo package |
| `src/stats_native.mojo` | A Python extension module, written in Mojo, that wraps `stats` |
| `src/report/` | A Python package that calls `stats_native` |
| `tests/test_stats.mojo` | Mojo tests for `stats`, run by mojo-pytest |
| `tests/test_report.py` | Python tests for `report` and `stats_native` |

From this directory:

```bash
pixi run tests
```

`pixi run mojo_tests` and `pixi run python_tests` run one language at a time, using the `mojo` marker that mojo-pytest adds. Arguments go to pytest, as in `pixi run tests -k mean -v`.

`pytest.ini` sets the two import paths: `pythonpath` for Python and `mojo_include` for Mojo. Python compiles `stats_native.mojo` when it is first imported, through `mojo.importer`; mojo-pytest isn't involved in that.
