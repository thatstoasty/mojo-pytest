"""Cache behavior, checked with a stand-in for `mojo` that records each build."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from mojo_pytest.builder import Builder, BuildError, BuildOptions, MojoCompiler
from mojo_pytest.process import ProcessRunner

FAKE_MOJO = """#!/bin/sh
if [ "$1" = --version ]; then cat "{root}/version"; exit; fi
echo build >> "{root}/builds"
if [ -f "{root}/during_build" ]; then . "{root}/during_build"; fi
if [ -f "{root}/broken" ]; then echo "x.mojo:1:1: error: broken" >&2; exit 1; fi
for output; do :; done
echo binary > "$output"
"""


class Project:
    def __init__(self, root):
        self.root = root
        self.test = root / "test" / "test_a.mojo"
        self.write("version", "Mojo 1")
        self.write("fake-mojo", FAKE_MOJO.format(root=root)).chmod(0o755)
        self.write("test/test_a.mojo", "from pkg.used import f\nfrom helper import g\n")
        self.write("test/test_b.mojo", "")
        self.write("test/helper.mojo", "import third\n")
        self.write("pkg/__init__.mojo", "")
        self.write("pkg/used.mojo", "")
        self.write("third.mojo", "")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return path

    def build(self, **options):
        return self.builder(**options).build(self.test)

    def builder(self, jobs=4, compiler=None, **options):
        """Makes a new `Builder`, as a new pytest session would."""
        options = BuildOptions(root=self.root, mojo=str(self.root / "fake-mojo"), **options)
        return Builder(options, self.root / "cache", ProcessRunner(), jobs, compiler)

    @property
    def builds(self):
        log = self.root / "builds"
        return len(log.read_text().splitlines()) if log.exists() else 0


@pytest.fixture
def project(tmp_path):
    return Project(tmp_path)


def test_reuses_a_binary(project):
    first = project.build()
    assert first.read_text() == "binary\n"
    assert project.build() == first
    assert project.builds == 1


@pytest.mark.parametrize("name", ["test/test_a.mojo", "test/helper.mojo", "pkg/__init__.mojo", "third.mojo", "version"])
def test_rebuilds_when_something_it_uses_changes(project, name):
    project.build()
    project.write(name, (project.root / name).read_text() + "\n# changed")
    project.build()
    assert project.builds == 2


def test_rebuilds_when_a_new_file_joins_an_imported_package(project):
    project.build()
    project.write("pkg/new.mojo", "")
    project.build()
    assert project.builds == 2


def test_relative_imports_are_followed(project):
    project.write("test/test_a.mojo", "from .near import x\nfrom ..pkg import used\n")
    project.write("test/near.mojo", "")
    project.build()
    for builds, name in enumerate(("test/near.mojo", "pkg/used.mojo"), start=2):
        project.write(name, "# changed")
        project.build()
        assert project.builds == builds


def test_an_unrelated_file_does_not_cause_a_rebuild(project):
    project.build()
    project.write("test/test_b.mojo", "# changed")
    project.build()
    assert project.builds == 1


def test_flags_and_linked_files_are_part_of_the_key(project):
    project.build(defines=("A=1",))
    project.build(defines=("A=2",))
    assert project.builds == 2
    project.write("lib.a", "1")
    project.build(extra_args=("-Xlinker", "lib.a"))
    project.write("lib.a", "2")
    project.build(extra_args=("-Xlinker", "lib.a"))
    assert project.builds == 4
    project.build(defines=("A=2",))
    assert project.builds == 4


def test_include_directories_in_extra_args_are_followed(project):
    project.write("vendor/dep.mojo", "")
    project.write("test/test_a.mojo", "import dep\n")
    project.build(extra_args=("-I", "vendor"))
    project.write("vendor/dep.mojo", "# changed")
    project.build(extra_args=("-I", "vendor"))
    assert project.builds == 2


def test_an_edit_during_the_build_is_not_cached_under_the_old_sources(project):
    script = f'rm "{project.root}/during_build"; echo "# edited" >> "{project.test}"\n'
    original = project.test.read_text()
    project.write("during_build", script)
    project.build()
    assert project.builds == 2
    project.test.write_text(original)
    project.build()
    assert project.builds == 3


def test_failed_builds_are_reported_and_not_cached(project):
    broken = project.write("broken", "")
    with pytest.raises(BuildError, match="error: broken"):
        project.build()
    broken.unlink()
    project.build()
    assert project.builds == 2


def test_old_binaries_are_removed(project):
    for i in range(6):
        project.build(defines=(f"A={i}",))
    assert len(list((project.root / "cache").glob("*/*/test_a"))) == 3


def test_missing_mojo(tmp_path):
    options = BuildOptions(root=tmp_path, mojo="no-such-mojo")
    with pytest.raises(BuildError, match="could not find `no-such-mojo`"):
        Builder(options, tmp_path / "cache", ProcessRunner()).build(tmp_path / "test_a.mojo")


def test_simultaneous_sessions_build_a_file_once(project):
    with ThreadPoolExecutor(4) as pool:
        binaries = set(pool.map(lambda _: project.build(), range(4)))
    assert len(binaries) == 1
    assert project.builds == 1


def test_a_file_being_built_elsewhere_is_left_alone(project):
    project.write("during_build", f'touch "{project.root}/started"; sleep 1\n')
    with ThreadPoolExecutor(1) as pool:
        build = pool.submit(project.build)
        while not (project.root / "started").exists():
            time.sleep(0.01)
        assert project.builder().build_unless_busy(project.test) is None
        binary = build.result()
    assert project.builder().build_unless_busy(project.test) == binary
    assert project.builds == 1


def test_builders_sharing_a_cache_share_the_job_limit(project):
    running = project.root / "running"
    running.mkdir()
    # Each build records how many were running, itself included, while it ran.
    project.write(
        "during_build",
        f'touch "{running}/$$"; sleep 0.2; ls "{running}" | wc -l >> "{project.root}/counts"; rm "{running}/$$"\n',
    )
    files = [project.write(f"test/test_{i}.mojo", "") for i in range(6)]
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda file: project.builder(jobs=2).build(file), files))
    counts = [int(line) for line in (project.root / "counts").read_text().split()]
    assert len(counts) == 6
    assert max(counts) == 2


def test_rebuilds_when_the_compiler_changes(project):
    class Described(MojoCompiler):
        def __init__(self, description):
            self.description = description

        def describe(self, processes, root):
            return [self.description]

    plain = project.build()
    first = project.build(compiler=Described("clang 1"))
    second = project.build(compiler=Described("clang 2"))
    assert len({plain, first, second}) == 3
    assert project.build(compiler=Described("clang 1")) == first
    assert project.builds == 3
