"""A module is searched for the entry's function names without a list of all its words, and reads the same."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Node
from crank_lang.frontend.modules import ModuleLoader, _entry_names_read


def words(names, source):
    """What the loader computed before: the names among every word of the source."""
    return frozenset(names).intersection(re.findall(r"\w+", source))


SOURCES = (
    "",
    "helper",
    "helper()",
    "a helper b",
    "helper_two helpers xhelper",
    "x.helper + helper2",
    "main\nhelper\n",
    "domain remaining mainly",
    "// helper in a comment\nfn f() { return \"helper\" }",
    "héllo helper_é été",
    "9main main9 _main main_",
    "a.b main-helper (run)",
)
NAMES = (
    frozenset(),
    frozenset({"main"}),
    frozenset({"helper", "main"}),
    frozenset({"helper", "helper_two", "run", "été"}),
    frozenset({"a", "b", "f", "x"}),
    # Names no source word can equal: they are found by neither way.
    frozenset({"", "a.b", "main-helper", "impl$x", "helper"}),
)


class EntryNamesReadTest(unittest.TestCase):
    def test_few_names_match_the_words_of_the_source(self):
        for names in NAMES:
            for source in SOURCES:
                with self.subTest(names=sorted(names), source=source):
                    found = _entry_names_read(names, source)
                    self.assertEqual(found, words(names, source))
                    self.assertIsInstance(found, frozenset)

    def test_many_names_match_the_words_of_the_source(self):
        many = frozenset(f"f{i}" for i in range(modules._FEW_ENTRY_NAMES + 4)) | {"helper"}
        for source in SOURCES + ("f1 f22 f3x f0",):
            with self.subTest(source=source):
                self.assertEqual(_entry_names_read(many, source), words(many, source))

    def test_few_names_make_no_list_of_words(self):
        with mock.patch.object(modules.re, "findall", side_effect=AssertionError("every word was listed")):
            self.assertEqual(_entry_names_read(frozenset({"helper"}), "x helper y " * 50), {"helper"})
            self.assertEqual(_entry_names_read(frozenset({"helper"}), "helpers " * 50), frozenset())


def names_of(node, found):
    """Every name a tree reads, through children and the attributes that hold nodes."""
    if node.kind == "name": found.append(node.value)
    for child in node.children: names_of(child, found)
    for value in node.attrs.values():
        for item in (value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else ()):
            if isinstance(item, Node): names_of(item, found)
    return found


class HiddenEntryNameTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def load(self, body):
        (self.folder / "util.crk").write_text(f"pub fn twice(n: i32) -> i32 {{ return {body} }}\n")
        entry = self.folder / "main.crk"
        entry.write_text("import util.{twice}\nfn helper() -> i32 { return 1 }\n"
                         "fn main(host: Host) { print(twice(helper())) }\n")
        loader = ModuleLoader()
        program = loader.discover(entry)
        util = str(self.folder / "util.crk")
        return sorted(name for unit in program.children if unit.token.file == util
                      for name in names_of(unit, []))

    def both(self, body):
        """The names of util.crk by the search for each name and by the words of the source."""
        searched = self.load(body)
        with mock.patch.object(modules, "_FEW_ENTRY_NAMES", -1):
            listed = self.load(body)
        self.assertEqual(searched, listed)
        return searched

    def test_a_read_of_an_entry_function_gets_a_name_of_the_module(self):
        names = self.both("n + helper")
        self.assertNotIn("helper", names)
        self.assertTrue(any(re.fullmatch(r"m\d+__helper", name) for name in names), names)

    def test_a_longer_word_is_left_as_written(self):
        names = self.both("n + helper_two")
        self.assertIn("helper_two", names)
        self.assertFalse(any(name.endswith("__helper") for name in names), names)

    def test_a_module_that_names_no_entry_function_is_unchanged(self):
        names = self.both("n + n")
        self.assertFalse(any("helper" in name for name in names), names)


if __name__ == "__main__":
    unittest.main()
