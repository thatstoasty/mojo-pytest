# mojo-pytest

A [pytest](https://docs.pytest.org) plugin that runs Mojo tests. It collects ordinary `TestSuite` files, so they need no changes and still run on their own with `mojo run`.

```console
$ pytest -v
test/test_math.mojo::test_add PASSED                                     [ 33%]
test/test_math.mojo::test_divide FAILED                                  [ 66%]
test/test_python_side.py::test_import PASSED                             [100%]

=================================== FAILURES ===================================
_________________________________ test_divide __________________________________
`left == right` comparison failed:
   left: 2
  right: 3
  reason: rounds down

/project/test/test_math.mojo:12: AssertionError
```

> NOTE: This project is just an experiment and is mainly AI generated with some manual tweaking. If it works well, I'll spend more time refining the design and code myself!

## Install

It needs Python 3.10+, pytest 8.4+, and `mojo` on `PATH` or in the same environment as Python. It is developed against Mojo 1.3, on macOS and Linux only (Mojo has no native Windows support).

It isn't on PyPI yet, so install it from GitHub. These install version 0.3.0; leave out the tag (`@v0.3.0`, `--tag v0.3.0` or `tag = "v0.3.0"`) to get the latest commit.

With pip:

```bash
pip install git+https://github.com/thatstoasty/mojo-pytest@v0.3.0
```

With [uv](https://docs.astral.sh/uv/), as a development dependency:

```bash
uv add --dev git+https://github.com/thatstoasty/mojo-pytest --tag v0.3.0
```

With [pixi](https://pixi.sh), in `pixi.toml`:

```toml
[dependencies]
python = ">=3.10"

[pypi-dependencies]
mojo-pytest = { git = "https://github.com/thatstoasty/mojo-pytest", tag = "v0.3.0" }
```

or from the command line, in a project that already has Python:

```bash
pixi add --pypi "mojo-pytest @ git+https://github.com/thatstoasty/mojo-pytest@v0.3.0"
```

Pixi can also build it as a conda package, which needs pixi's `pixi-build` preview feature:

```toml
[workspace]
preview = ["pixi-build"]

[dependencies]
mojo-pytest = { git = "https://github.com/thatstoasty/mojo-pytest", tag = "v0.3.0" }
```

### Extras

Two optional extras install what these features need:

| Extra | For |
| --- | --- |
| `xdist` | [Running in parallel](#running-in-parallel), with pytest-xdist |
| `coverage` | [Coverage](#coverage). The conda package also brings in the LLVM tools; the Python package can only bring in pytest-cov |

In `pixi.toml`, for either kind of package, add them to the `mojo-pytest` entry:

```toml
mojo-pytest = { git = "https://github.com/thatstoasty/mojo-pytest", tag = "v0.3.0", extras = ["coverage", "xdist"] }
```

With pip:

```bash
pip install "mojo-pytest[coverage,xdist] @ git+https://github.com/thatstoasty/mojo-pytest@v0.3.0"
```

With uv:

```bash
uv add --dev "mojo-pytest[coverage,xdist] @ git+https://github.com/thatstoasty/mojo-pytest" --tag v0.3.0
```

### From a checkout

To work from a checkout, use `pip install -e path/to/mojo-pytest`, or `mojo-pytest = { path = "path/to/mojo-pytest", editable = true }` under pixi's `[pypi-dependencies]`.

## How it works

Each file is built once with `mojo build`. Each test then runs in its own process, as `./binary --only test_name`:

- A crash, hang or `abort()` fails one test, and its output is attached to that test.
- Your `main()` runs every time, so setup in it and `suite.skip[...]()` work as usual.
- Tests can't share state, even within a file. Expensive setup in `main()` is repeated for every test.

Files build in the background, `mojo_jobs` at a time, and tests start as soon as the first file is ready.

### What is collected

| File | Collected as |
| --- | --- |
| Uses `discover_tests[__functions_in_module()]` | Each `test_*` function |
| Registers tests with `suite.test[f]()` | Each registered function |
| Has a `main()` but no tests it can select | One test named `main`, which passes if the program exits with 0 |
| Has `test_*` functions but no `main()` | A collection error |
| Has neither | Nothing |

Collection reads the source without compiling it. A file named on the command line is collected even if its name doesn't match `mojo_files`.

A test that exits with 0 but never reports a result counts as a failure, because it may not have run.

### Examples in Markdown

Complete programs in a README or other Markdown file can be tests too. Name the file on the command line or in `testpaths`, or set `mojo_markdown` to the patterns to look for:

```console
$ pytest -v README.md
README.md::quick-start PASSED                                            [ 50%]
README.md::transactions FAILED                                           [100%]
```

Each block fenced as `mojo` is built, then run in an empty temporary directory, and passes if it exits with 0. Tests are named after the heading they are under, with `-2`, `-3` and so on when it has several. Errors point to the line in the Markdown file.

Words after `mojo` change what happens to a block, and GitHub still highlights it:

| Fence | Meaning |
| --- | --- |
| ` ```mojo ` | Build it and run it |
| ` ```mojo no_run ` | Only build it, for example because it needs a file or a server |
| ` ```mojo snippet ` | Not a complete program, so leave it out |

A block without a `main()` fails unless it is marked `snippet`.

### C ABI checks

If your project declares C constants and structs in Mojo, the plugin can check them against the C headers. Describe them in a Python test file, such as `test_cabi.py`:

```python
from mojo_pytest.cabi import CAbi

sqlite3 = CAbi(
    sources="slight/sqlite3/*.mojo",
    headers=["sqlite3.h"],
    constants=r"SQLITE_\w+",
    ignore={"SQLITE_LINK_STATIC"},
    structs={"sqlite3_vtab": "sqlite3_vtab", "index_orderby": "struct sqlite3_index_orderby"},
    missing="skip",
)
```

Each constant and struct is then a test:

```console
$ pytest -v test_cabi.py
test_cabi.py::sqlite3::SQLITE_OK PASSED                                  [ 25%]
test_cabi.py::sqlite3::SQLITE_BUSY FAILED                                [ 50%]
test_cabi.py::sqlite3::sqlite3_vtab PASSED                               [ 75%]
test_cabi.py::sqlite3::index_orderby PASSED                              [100%]

=================================== FAILURES ===================================
_____________________________ sqlite3.SQLITE_BUSY ______________________________
SQLITE_BUSY is 6 in Mojo, but 5 in C

/project/slight/sqlite3/result.mojo:17: SQLITE_BUSY doesn't match sqlite3.h
```

| Argument | Meaning |
| --- | --- |
| `sources` | Patterns for the Mojo files with the declarations, relative to pytest's root directory |
| `headers` | The C headers to include, in order |
| `constants` | A regular expression for the whole names of the module-level `comptime` constants to check. They must be integers |
| `structs` | The structs to check: the Mojo name, and the C type. Their size, alignment, and the offset and size of each field must match |
| `ignore` | Names that `constants` matches but that shouldn't be checked |
| `cflags` | A list of extra arguments for the C compiler, such as `-D` options the headers need |
| `missing` | `"fail"` (the default) or `"skip"`, for constants the headers don't declare. A missing struct always fails |

It needs a C compiler, Clang or GCC, but doesn't link or load the C library. The headers are looked for in `$CONDA_PREFIX/include`, or in `mojo_c_include` if that is set, and then where the compiler looks by default.

Its limits:

- Constants and struct fields must have the same names in Mojo and C.
- Bitfields, structs with parameters, and function signatures can't be checked.
- Only the structs you list are checked, so remember to add new ones.

### Cached binaries

Binaries are kept in pytest's cache directory and reused until the test file, a project file it imports, the build flags, or the Mojo installation changes. `pytest --cache-clear` rebuilds everything. Compiler warnings from successful builds aren't shown.

## Options

Set these in your pytest configuration:

| Setting | Default | Meaning |
| --- | --- | --- |
| `mojo_files` | `test_*.mojo *_test.mojo` | File name patterns to collect |
| `mojo_markdown` | | File name patterns of Markdown files whose [examples](#examples-in-markdown) to collect |
| `mojo_include` | `.` | Import directories (`-I`), relative to pytest's root directory |
| `mojo_defines` | `ASSERT=all` | Defines (`-D`); setting this replaces the default |
| `mojo_build_args` | | Extra arguments for `mojo build` (`--mojo-build-args ARGS` adds more) |
| `mojo_executable` | `mojo` | The Mojo executable |
| `mojo_cc` | `$CC`, or `cc` | The C compiler for [C ABI checks](#c-abi-checks) |
| `mojo_c_include` | `$CONDA_PREFIX/include` | Directories of C headers for C ABI checks, relative to pytest's root directory; setting this replaces the default |
| `mojo_jobs` | CPU count, at most 4 | Files to build at once, across all xdist workers (or `--mojo-jobs N`) |
| `mojo_timeout` | `0` (no limit) | Seconds each test may run (or `--mojo-timeout SECONDS`) |
| `mojo_coverage` | `false` | Experimental: include Mojo in pytest-cov's reports; see [Coverage](#coverage) |

```toml
[tool.pytest.ini_options]
mojo_include = ["src"]
mojo_timeout = "60"
```

Tests run with pytest's root directory as their working directory. Mojo tests have a `mojo` marker, so `-m "not mojo"` leaves them out.

pytest fixtures and `parametrize` don't apply to Mojo tests.

### Compiler arguments and static linking

`--mojo-build-args` adds to the settings for one run, so the same tests can also run in another configuration, such as with a library linked statically:

```bash
pytest --mojo-build-args="-D SQLITE_STATIC -Xlinker build/libsqlite3.a"
```

Quote it as one argument, with the `=`. It can be given more than once. Relative paths start from pytest's root directory. Each configuration's binaries are cached separately, and a file passed as an argument of its own, like the archive here, is rebuilt against when it changes.

The tests get the same environment as pytest. If your code can also load the library at runtime, make sure that would fail, or a mistake in the static build could go unnoticed.

### Running in parallel

Mojo tests work with [pytest-xdist](https://pytest-xdist.readthedocs.io), which the `xdist` [extra](#extras) installs:

```bash
pytest -n 4
```

The workers share the building: each file is built once, and `mojo_jobs` limits how many build at once across all of them. This saves the most time when the binaries are already cached; otherwise compiling takes most of the run, and plain `pytest` already does that in parallel.

### Coverage

Experimental. With [pytest-cov](https://pytest-cov.readthedocs.io), one report can cover both languages:

```console
$ pytest --cov=src --cov-report=term-missing
Name                      Stmts   Miss  Cover   Missing
-------------------------------------------------------
src/report/__init__.py        8      0   100%
src/stats/__init__.mojo      23      8    65%   45-50, 67-69
```

It needs pytest-cov 7.1+, Mojo from conda or pixi, and `clang` and `llvm-cov` on `PATH`. For Mojo 1.3 they must be from LLVM 23. The conda package's `coverage` extra brings in everything but Mojo:

```toml
[workspace]
preview = ["pixi-build"]

[dependencies]
mojo-pytest = { git = "https://github.com/thatstoasty/mojo-pytest", tag = "v0.3.0", extras = ["coverage"] }
```

The Python package has a `coverage` extra too, but it can only bring in pytest-cov. If you install mojo-pytest from `[pypi-dependencies]`, add the rest yourself:

```toml
[dependencies]
clang = ">=23.1.6,<24"
compiler-rt = ">=23.1.6,<24"
llvm-tools = ">=23.1.6,<24"
# On Linux also sysroot_linux-64 or sysroot_linux-aarch64, ">=2.34"

[pypi-dependencies]
mojo-pytest = { git = "https://github.com/thatstoasty/mojo-pytest", tag = "v0.3.0", extras = ["coverage"] }
```

Then turn it on, and tell coverage.py about it:

```toml
[tool.pytest.ini_options]
mojo_coverage = true

[tool.coverage.run]
plugins = ["mojo_pytest.coverage"]
```

It only does anything when pytest runs with `--cov`. Test files are then built a second time, without optimization, so the first run with coverage takes longer. Test contexts (`--cov-context=test`) and `# pragma: no cover`, on a line or a `def`, work as for Python. Add `.mojo-coverage.json`, which it writes next to `.coverage`, to your `.gitignore`.

Its limits:

- It measures lines, not branches, and refuses to run with `--cov-branch`.
- Mojo code that Python tests call, through an extension module, isn't measured. Files that define an extension module are left out of the report.
- A test that crashes, aborts or times out adds nothing to the report.
- Mojo doesn't compile functions that nothing calls. They are found in the source instead, and reported as not covered. So are functions that only run at compile time.
- `@inline(.always)`, `@inline(.nodebug)` and `@always_inline` functions can't be measured, and are left out.
- A few simple lines, such as some `return` statements, aren't counted.

### Coverage without pytest

Experimental. `mojo-cov run` builds Mojo files, runs them, and writes an [lcov](https://github.com/linux-test-project/lcov) report:

```bash
mojo-cov run -I src --source src --lcov coverage.info tests/test_*.mojo
```

It needs coverage.py (`pip install coverage`), and the same Mojo, `clang` and `llvm-cov` as above, but no settings. The files can be `TestSuite` files or any other program with a `main()`. It exits with 1 if one of them fails, and still writes the report. `mojo-cov run --help` lists its options; it doesn't read the `mojo_*` settings.

Without `--lcov` it replaces `.coverage`, for `coverage report` and coverage.py's other commands. That does need the `plugins` setting above.

The limits above apply, and:

- Each file runs as one process, so a crash or timeout loses the coverage of the whole file, not of one test.
- The report says whether each line ran, as 1 or 0, not how many times. It has no function records.

Binaries are kept in `.mojo-cov`, which ignores itself in git and can be deleted at any time.

### With other plugins

Mojo tests are ordinary pytest items, so plugins that act on whole tests work on them. These have been tried: pytest-xdist, pytest-cov, pytest-randomly, pytest-html, pytest-rerunfailures and pytest-timeout. Plugins that work through fixtures, such as pytest-benchmark, or decorators, such as Hypothesis, only apply to Python tests, which can call Mojo code.

Prefer `mojo_timeout` to pytest-timeout for Mojo tests. pytest-timeout also counts the time a test waits for its file to build, and its `thread` method ends pytest without stopping the Mojo test that hung.

## Example

[examples/mixed](examples/mixed) is a pixi project with Python code, a Mojo package, and a Python extension module written in Mojo, all tested by one `pytest` run alongside Hypothesis, pytest-benchmark, pytest-randomly and pytest-html.

## Development

```bash
pixi run tests
```
