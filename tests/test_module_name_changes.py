"""A changed table of C names rescans only the kept texts that a changed entry can concern."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c import backend  # noqa: E402
from crank_lang.incremental import module_c, program_join  # noqa: E402
from crank_lang.incremental.module_store import ModuleStore  # noqa: E402

LIB = ("pub fn twice(x: i32) -> i32 { return x + x }\n"
       "pub fn total(x: i32) -> i32 { return twice(x) + 2 }\n")
MAIN = "import lib.{twice, total}\nfn main() { print(twice(2) + total(1)) }\n"
ADDED = "fn added(x: i32) -> i32 { return x + 41 }\n"


class NameChangeTests(unittest.TestCase):
    def test_a_kept_answer_is_that_of_a_full_scan(self):
        base = {"u_function_run": "run", "u_function_add": "add", "uni_type_1": "uni_type_1"}
        tables = {
            "equal": dict(base),
            "function added": base | {"u_function_new": "new"},
            "prefix of a word added": base | {"u_function_ad": "ad"},
            "function removed": {name: answer for name, answer in base.items() if answer != "add"},
            "type removed": {name: answer for name, answer in base.items() if answer != "uni_type_1"},
            "another answer": base | {"u_function_run": "other"},
            "replaced": {"u_function_run": "run", "u_function_new": "add", "uni_type_1": "uni_type_1"},
        }
        texts = ("", "int x;", "u_function_run(u_function_add(1));", "uni_type_1 u_function_new(void);",
                 "u_function_added();", 'x = "é"; u_function_new(uni_type_1);')
        for title, table in tables.items():
            changes = module_c._name_changes(base, table)
            self.assertIsNotNone(changes)
            for text in texts:
                with self.subTest(table=title, text=text):
                    before = frozenset(backend.referenced_names(text, base))
                    if module_c._names_hold(text, before, changes):
                        self.assertEqual(before, backend.referenced_names(text, table))
                    self.assertTrue(module_c._names_hold("int x;", frozenset(), changes))
        for title, text in (("function added", texts[3]), ("function removed", texts[2]),
                            ("another answer", texts[2]), ("type removed", texts[3]), ("replaced", texts[3])):
            with self.subTest(rescanned=title):
                before = frozenset(backend.referenced_names(text, base))
                self.assertFalse(module_c._names_hold(text, before, module_c._name_changes(base, tables[title])))

    def test_many_changes_or_no_earlier_table_scan_everything(self):
        limit = module_c.NAME_CHANGES
        many = {f"u_function_{at}": str(at) for at in range(limit + 1)}
        some = dict(list(many.items())[:limit])
        self.assertIsNone(module_c._name_changes(None, {}))
        self.assertIsNotNone(module_c._name_changes({}, some))
        self.assertIsNone(module_c._name_changes({}, many))
        # Tables of one size can differ in every entry as well.
        self.assertIsNone(module_c._name_changes(some, {name: answer + "x" for name, answer in some.items()}))


class EmissionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.write("lib.crk", LIB)
        self.write("main.crk", MAIN)
        self.store = module_c.keep(program_join.keep(ModuleStore(self.folder / "main.crk")))

    def write(self, name, text): (self.folder / name).write_text(text)

    def request(self):
        """The bundle, the texts it scanned, and what the store kept before and after it."""
        program_join.check_program(self.store)
        before = self.store.keep_lowered.c
        with patch.object(backend, "referenced_names", wraps=backend.referenced_names) as scan:
            result = module_c.emit(self.store)
        scanned = {call.args[0] for call in scan.call_args_list}
        return result, scanned, before, self.store.keep_lowered.c

    def assert_clean(self, result):
        self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))

    def test_adding_and_removing_a_function_scans_no_kept_body(self):
        self.assert_clean(self.request()[0])
        for text in (LIB + ADDED, LIB):
            with self.subTest(added=text != LIB):
                self.write("lib.crk", text)
                result, scanned, before, after = self.request()
                self.assertNotEqual(before.named, after.named)
                kept = before.names.keys() & after.names.keys()
                self.assertEqual(len(kept), 3)
                bodies = {module_c.unpacked(after.fragments[key].body.text) for key in kept}
                self.assertTrue(bodies.isdisjoint(scanned))
                self.assertTrue((before.support.keys() & after.support.keys()) - scanned)
                # Nothing of the removed function stays behind.
                self.assertEqual(after.names.keys(), after.fragments.keys())
                self.assert_clean(result)

    def test_above_the_limit_the_output_is_the_same(self):
        self.request()
        self.write("lib.crk", LIB + ADDED)
        with patch.object(module_c, "NAME_CHANGES", 0):
            result, scanned, _, after = self.request()
        bodies = {module_c.unpacked(fragment.body.text) for fragment in after.fragments.values()}
        self.assertLessEqual(bodies, scanned)
        self.assert_clean(result)

    def test_a_replaced_callee_matches_a_clean_build(self):
        self.request()
        self.write("lib.crk", LIB.replace("twice", "double"))
        self.write("main.crk", MAIN.replace("twice", "double"))
        self.assert_clean(self.request()[0])
        self.write("lib.crk", LIB)
        self.write("main.crk", MAIN)
        self.assert_clean(self.request()[0])


if __name__ == "__main__":
    unittest.main()
