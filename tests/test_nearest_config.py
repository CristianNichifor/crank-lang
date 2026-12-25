"""nearest_config lists a folder once per caller's table, and gives every answer and fault it gave without one."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import dependency_file
from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ConfigError, ModuleLoader, nearest_config

LIMITS = '[permissions]\nproject = ["output"]\n'
MAIN = "fn main(host: Host) { print(1) }\n"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class Listed:
    """The folders that os.listdir was asked for during a block, in order."""
    def __enter__(self):
        self.folders = []
        original = os.listdir
        def listing(folder):
            self.folders.append(str(folder))
            return original(folder)
        self.patch = mock.patch.object(os, "listdir", listing)
        self.patch.__enter__()
        return self.folders

    def __exit__(self, *failure):
        return self.patch.__exit__(*failure)


class Folder(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name).resolve()

    def fault_of(self, action):
        with self.assertRaises(ConfigError) as caught: action()
        return str(caught.exception), caught.exception.hint


class TableTest(Folder):
    def test_a_folder_is_listed_once_for_all_its_files(self):
        write(self.root / "crank.toml", LIMITS)
        files = [write(self.root / "a/b" / f"m{i}.crk", "") for i in range(5)] + [write(self.root / "a/top.crk", "")]
        expected = [nearest_config(path) for path in files]
        self.assertEqual(expected, [self.root / "crank.toml"] * 6)
        seen = {}
        with Listed() as folders:
            self.assertEqual([nearest_config(path, seen) for path in files], expected)
        self.assertEqual(folders, [str(self.root / "a/b"), str(self.root / "a"), str(self.root)])
        self.assertEqual(seen, {self.root / "a/b": expected[0], self.root / "a": expected[0], self.root: expected[0]})

    def test_without_a_table_every_call_looks_again(self):
        entry = write(self.root / "main.crk", MAIN)
        with Listed() as folders:
            first = nearest_config(entry)
            write(self.root / "crank.toml", LIMITS)
            second = nearest_config(entry)
        self.assertIsNone(first)
        self.assertEqual(second, self.root / "crank.toml")
        self.assertEqual(folders.count(str(self.root)), 2)

    def test_no_config_is_an_answer_shared_with_the_folders_above(self):
        deep = write(self.root / "a/b/c/deep.crk", "")
        seen = {}
        self.assertIsNone(nearest_config(deep, seen))
        self.assertEqual(set(seen), set(deep.parents))
        with Listed() as folders:
            self.assertIsNone(nearest_config(self.root / "a/other.crk", seen))
            self.assertIsNone(nearest_config(write(self.root / "a/x/new.crk", ""), seen))
        self.assertEqual(folders, [str(self.root / "a/x")])

    def test_the_nearest_file_wins_in_either_order(self):
        outer, inner = write(self.root / "crank.toml", LIMITS), write(self.root / "pkg/crank.toml", LIMITS)
        above, below = write(self.root / "main.crk", MAIN), write(self.root / "pkg/src/part.crk", "")
        beside = write(self.root / "pkg/lib.crk", "")
        for order in ([above, below, beside], [below, beside, above], [beside, above, below]):
            seen = {}
            found = {path: nearest_config(path, seen) for path in order}
            self.assertEqual(found, {above: outer, below: inner, beside: inner})
            self.assertEqual(found, {path: nearest_config(path) for path in order})
        # The search stopped at the inner file: nothing is recorded for a folder that was not asked about.
        seen = {}
        nearest_config(below, seen)
        self.assertEqual(set(seen), {self.root / "pkg/src", self.root / "pkg"})

    def test_a_link_keeps_the_parents_it_was_spelled_with(self):
        real, via = write(self.root / "real/crank.toml", LIMITS), write(self.root / "via/crank.toml", LIMITS)
        target = write(self.root / "real/app/main.crk", MAIN)
        os.symlink(self.root / "real/app", self.root / "via/app")
        linked = self.root / "via/app/main.crk"
        for order in ([target, linked], [linked, target]):
            seen = {}
            self.assertEqual({path: nearest_config(path, seen) for path in order}, {target: real, linked: via})
        self.assertEqual(nearest_config(linked), via)

    def test_a_linked_config_is_returned_as_spelled(self):
        write(self.root / "shared.toml", LIMITS)
        entry = write(self.root / "app/main.crk", MAIN)
        os.symlink(self.root / "shared.toml", self.root / "app/crank.toml")
        seen = {}
        self.assertEqual(nearest_config(entry, seen), self.root / "app/crank.toml")
        self.assertEqual(nearest_config(entry, seen), nearest_config(entry))

    def test_a_relative_path_is_read_from_the_working_directory(self):
        write(self.root / "crank.toml", LIMITS)
        write(self.root / "app/main.crk", MAIN)
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.root / "app")
        seen = {}
        self.assertEqual(nearest_config("main.crk", seen), self.root / "crank.toml")
        self.assertEqual(nearest_config(Path("main.crk"), seen), nearest_config("main.crk"))


class FaultTest(Folder):
    def test_a_fault_is_never_kept(self):
        entry = write(self.root / "app/src/main.crk", MAIN)
        wrong = write(self.root / "app/Crank.toml", LIMITS)
        plain = self.fault_of(lambda: nearest_config(entry))
        self.assertEqual(plain[0], f"{wrong} is not read, because the name is crank.toml")
        seen = {}
        for _ in range(2):
            with Listed() as folders:
                self.assertEqual(self.fault_of(lambda: nearest_config(entry, seen)), plain)
            self.assertEqual(folders, [str(self.root / "app/src"), str(self.root / "app")])
            self.assertEqual(seen, {})
        wrong.rename(self.root / "app/crank.toml")
        self.assertEqual(nearest_config(entry, seen), self.root / "app/crank.toml")

    def test_the_fault_below_a_known_folder_is_still_found(self):
        write(self.root / "crank.toml", LIMITS)
        seen = {}
        self.assertEqual(nearest_config(write(self.root / "main.crk", MAIN), seen), self.root / "crank.toml")
        inner = write(self.root / "pkg/part.crk", "")
        (self.root / "pkg/crank.toml").mkdir()
        plain = self.fault_of(lambda: nearest_config(inner))
        self.assertEqual(plain[0], f"{self.root / 'pkg/crank.toml'} is not a file that can be read")
        self.assertEqual(self.fault_of(lambda: nearest_config(inner, seen)), plain)
        self.assertEqual(set(seen), {self.root})

    def test_another_case_beside_the_file_is_a_fault_before_the_file_is_read(self):
        write(self.root / "crank.toml", LIMITS)
        write(self.root / "CRANK.toml", LIMITS)
        entry = write(self.root / "main.crk", MAIN)
        if sorted(os.listdir(self.root)) != ["CRANK.toml", "crank.toml", "main.crk"]:
            self.skipTest("the file system folds case")
        self.assertEqual(self.fault_of(lambda: nearest_config(entry, {})), self.fault_of(lambda: nearest_config(entry)))

    def test_a_folder_that_cannot_be_listed_shows_the_exact_name(self):
        write(self.root / "crank.toml", LIMITS)
        entry = write(self.root / "main.crk", MAIN)
        def refused(folder): raise PermissionError(13, "listing refused", str(folder))
        seen = {}
        with mock.patch.object(os, "listdir", refused):
            self.assertEqual(nearest_config(entry, seen), self.root / "crank.toml")
            self.assertEqual(nearest_config(entry, seen), nearest_config(entry))


class LoaderTest(Folder):
    def test_one_load_shares_the_search_and_the_next_load_starts_again(self):
        entry = write(self.root / "main.crk", MAIN)
        first = ModuleLoader()
        first.load(entry)
        self.assertIsNone(first.permissions)
        write(self.root / "crank.toml", LIMITS)
        second = ModuleLoader()
        with Listed() as folders:
            second.load(entry)
        self.assertEqual(second.permissions.config, str(self.root / "crank.toml"))
        self.assertEqual(second.permissions.limits, (("project", ("output",)),))
        # load_permissions and the owners of discover share the table; permissions.py asks without one.
        self.assertEqual(folders.count(str(self.root)), 2)
        # The module functions keep no table.
        self.assertIsNone(modules.load_permissions(write(self.root.parent / f"{self.root.name}-other.crk", MAIN)))
        os.unlink(self.root.parent / f"{self.root.name}-other.crk")

    def test_the_table_of_a_named_import_serves_the_rest_of_the_load(self):
        write(self.root / "crank.toml", '[collections]\nlib = "lib"\n\n[permissions]\nproject = ["output"]\nlib = []\n')
        write(self.root / "lib/tool.crk", "pub fn twice(n: i32) -> i32 { return 2 * n }\n")
        entry = write(self.root / "main.crk", 'import "lib:tool"\nfn main(host: Host) { print(tool.twice(1)) }\n')
        from crank_lang.frontend.lockfile import lock_command
        self.assertEqual(lock_command(entry, out=lambda *lines: None), 0)
        loader = ModuleLoader()
        with Listed() as folders:
            program = loader.discover(entry)
        self.assertEqual(loader.collection_table(), (("lib", str(self.root / "lib")), ("project", str(self.root))))
        self.assertEqual(loader._config_folders, {self.root: self.root / "crank.toml"})
        self.assertLess(folders.count(str(self.root)), 5)
        self.assertEqual(program.attrs["module_names"], ModuleLoader().discover(entry).attrs["module_names"])

    def fault(self, entry):
        with self.assertRaises(Fault) as caught: ModuleLoader().load(entry)
        d = caught.exception.diagnostic
        return d.code, d.message, d.hint, d.token.file, d.token.line, d.token.col

    def test_fault_places(self):
        write(self.root / "named/Crank.toml", '[collections]\nlib = "lib"\n')
        named = write(self.root / "named/main.crk", '\n  import "lib:tool"\nfn main(host: Host) { print(1) }\n')
        message = f"{self.root / 'named/Crank.toml'} is not read, because the name is crank.toml"
        # A named import asks first: the fault is at that import.
        self.assertEqual(self.fault(named), ("E414", message, "Rename it to crank.toml.", str(named), 2, 3))
        (self.root / "plain/crank.toml").mkdir(parents=True)
        plain = write(self.root / "plain/main.crk", "\n\nfn main() { }\n")
        # Without one the table is asked after resolution: the fault is at the first declaration.
        self.assertEqual(self.fault(plain), ("E414", f"{self.root / 'plain/crank.toml'} is not a file that can be read",
                                             "Make it a regular file or a link to one, or remove it.", str(plain), 3, 1))
        write(self.root / "table/crank.toml", "[permissions]\nproject = []\nother = []\n")
        table = write(self.root / "table/main.crk", "fn main() { }\n")
        code, text, _, file, line, _ = self.fault(table)
        self.assertEqual((code, file, line), ("E414", str(self.root / "table/crank.toml"), 3))
        self.assertIn("unknown library other", text)

    def test_a_loader_reports_its_fault_again(self):
        entry = write(self.root / "main.crk", MAIN)
        write(self.root / "CRANK.TOML", LIMITS)
        loader = ModuleLoader()
        loader._entry = entry
        seen = []
        for _ in range(2):
            with self.assertRaises(Fault) as caught: loader.load_permissions(None)
            seen.append((caught.exception.diagnostic.code, caught.exception.diagnostic.message))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(loader._config_folders, {})


class DependencyFileTest(Folder):
    def test_the_rule_names_the_config_of_every_folder_and_lists_each_folder_once(self):
        outer, inner = write(self.root / "crank.toml", LIMITS), write(self.root / "pkg/crank.toml", LIMITS)
        sources = [write(self.root / "main.crk", MAIN), write(self.root / "a.crk", ""),
                   *(write(self.root / "pkg" / f"p{i}.crk", "") for i in range(4)),
                   *(write(self.root / "pkg/deep" / f"d{i}.crk", "") for i in range(4)),
                   write(self.root / "side/s.crk", ""), self.root / "missing.crk"]
        expected = dict.fromkeys(str(path) for path in sources if path.is_file())
        for path in list(expected):
            config = nearest_config(path)
            if config is not None: expected[str(config)] = None
        self.assertEqual(list(expected)[-2:], [str(outer), str(inner)])
        with Listed() as folders:
            rule = dependency_file("out", ["module.c", "module.h"], [str(path) for path in sources])
        self.assertEqual(sorted(folders), sorted(str(self.root / name) for name in ("", "pkg", "pkg/deep", "side")))
        head = os.path.join("out", "module.c") + " " + os.path.join("out", "module.h") + ":"
        self.assertEqual(rule, " \\\n  ".join([head, *expected]) + "\n" + "".join(f"\n{path}:\n" for path in expected))

    def test_two_rules_do_not_share_a_table(self):
        entry = write(self.root / "main.crk", MAIN)
        self.assertNotIn("crank.toml", dependency_file("out", ["module.c"], [str(entry)]))
        config = write(self.root / "crank.toml", LIMITS)
        self.assertIn(f"\n{config}:\n", dependency_file("out", ["module.c"], [str(entry)]))


if __name__ == "__main__":
    unittest.main()
