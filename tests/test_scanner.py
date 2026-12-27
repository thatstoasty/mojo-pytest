from mojo_pytest.scanner import SCRIPT_ITEM, imported_modules, scan, strip_strings_and_comments

MAIN = "def main() raises:\n    TestSuite.discover_tests[__functions_in_module()]().run()\n"


def names(source):
    return [test.name for test in scan(source).tests]


def test_finds_module_scope_tests_and_their_lines():
    source = "def helper():\n    pass\n\ndef test_a() raises:\n    pass\n\ndef test_b() raises:\n    pass\n" + MAIN
    assert [(t.name, t.line) for t in scan(source).tests] == [("test_a", 3), ("test_b", 6)]


def test_ignores_methods_strings_and_comments():
    source = (
        '"""Docs.\n\ndef test_in_docs() raises:\n    pass\n"""\n'
        "# def test_commented() raises:\n"
        "struct S:\n    def test_method(self) raises:\n        pass\n"
        "def test_real() raises:\n    var s = '''\ndef test_in_string():\n'''\n" + MAIN
    )
    assert names(source) == ["test_real"]


def test_odd_quotes_do_not_hide_later_tests():
    source = (
        "def test_a() raises:\n"
        '    var a = "\\"" + \'"\' + "#" + r"\\"  # it\'s "fine\n'
        '    var b = t"{d["k"]}" + ""\n'
        "def test_b() raises:\n    pass\n" + MAIN
    )
    assert names(source) == ["test_a", "test_b"]


def test_blanking_keeps_positions():
    source = 'x = """a\nb""" # c\ny'
    assert strip_strings_and_comments(source) == "x =     \n" + " " * 8 + "\ny"


def test_manually_registered_tests():
    source = (
        "def some_check() raises:\n    pass\ndef test_unregistered() raises:\n    pass\n"
        "def main() raises:\n    var suite = TestSuite()\n    suite.test[some_check]()\n"
        "    # suite.test[test_unregistered]()\n    suite^.run()\n"
    )
    assert [(t.name, t.line) for t in scan(source).tests] == [("some_check", 0)]


def test_file_without_a_suite_is_one_script():
    found = scan("def test_x() raises:\n    pass\n\ndef main() raises:\n    test_x()\n")
    assert found.is_script
    assert [(t.name, t.line) for t in found.tests] == [(SCRIPT_ITEM, 3)]


def test_file_without_main():
    assert not scan("def helper():\n    pass\n").tests
    found = scan("def test_x() raises:\n    pass\n")
    assert found.tests and not found.has_main


def test_quiet():
    assert scan("def test_x() raises:\n    pass\n" + MAIN.replace("run()", "run(quiet=True)")).quiet
    assert not scan("def test_x() raises:\n    pass  # quiet=True\n" + MAIN).quiet


def test_imports():
    source = (
        "from pkg.sub import (\n    a,\n    b,\n)\nimport one, two.three as t\nfrom . import near\n"
        "from ..up import x\ndef f():\n    from inner import y\n# import no\n"
    )
    assert imported_modules(source) == {"pkg.sub", "one", "two.three", ".", "..up", "inner"}
