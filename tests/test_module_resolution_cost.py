"""Module loading keeps its answers while doing less work per import."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader, builtin_module_name


def write(folder, name, text):
    (folder / name).write_text(text)
    return folder / name


class ModuleResolutionCostTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def chain(self, depth, last_import=""):
        for i in range(depth):
            following = f"import m{i + 1}.{{f{i + 1}}}\n" if i + 1 < depth else last_import
            call = f"f{i + 1}()" if i + 1 < depth else "1"
            write(self.folder, f"m{i}.crk", f"{following}pub fn f{i}() -> i32 {{ return {call} }}\n")
        return write(self.folder, "main.crk", "import m0.{f0}\nfn main() { print(f0()) }\n")

    def test_deep_cycle_is_reported_with_its_loop(self):
        entry = self.chain(40, last_import="import m37.{f37}\n")
        with self.assertRaises(Fault) as caught:
            ModuleLoader().discover(entry)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E201")
        self.assertEqual(diagnostic.message, "Import cycle: m37.crk -> m38.crk -> m39.crk -> m37.crk")
        self.assertEqual((Path(diagnostic.token.file).name, diagnostic.token.line), ("m39.crk", 1))

    def test_shared_dependency_is_not_a_cycle_and_loads_once(self):
        write(self.folder, "leaf.crk", "pub fn leaf() -> i32 { return 1 }\n")
        for name in ("left", "right"):
            write(self.folder, f"{name}.crk", f"import leaf.{{leaf}}\npub fn {name}() -> i32 {{ return leaf() }}\n")
        entry = write(self.folder, "main.crk",
                      "import left.{left}\nimport right.{right}\nimport leaf.{leaf}\n"
                      "fn main() { print(left() + right() + leaf()) }\n")
        loader = ModuleLoader()
        loader.discover(entry)
        self.assertEqual([path.name for path in loader.modules], ["main.crk", "left.crk", "leaf.crk", "right.crk"])
        self.assertEqual(loader.active, [])
        self.assertEqual(loader._active_paths, set())
        self.assertEqual([(a.name, spelling, b.name) for a, spelling, b, _ in loader.imports],
                         [("main.crk", "left", "left.crk"), ("left.crk", "leaf", "leaf.crk"),
                          ("main.crk", "right", "right.crk"), ("right.crk", "leaf", "leaf.crk"),
                          ("main.crk", "leaf", "leaf.crk")])

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symbolic links")
    def test_two_spellings_of_one_file_are_one_module_and_a_cycle_through_a_link_is_found(self):
        write(self.folder, "real.crk", "pub fn value() -> i32 { return 1 }\n")
        try: os.symlink(self.folder / "real.crk", self.folder / "alias.crk")
        except OSError: self.skipTest("cannot create symbolic links")
        entry = write(self.folder, "main.crk",
                      "import real.{value}\nimport alias_user.{twice}\nfn main() { print(value() + twice()) }\n")
        write(self.folder, "alias_user.crk", "import alias.{value}\npub fn twice() -> i32 { return 2 * value() }\n")
        loader = ModuleLoader()
        loader.discover(entry)
        self.assertEqual(sorted(path.name for path in loader.modules), ["alias_user.crk", "main.crk", "real.crk"])
        # The link back to the entry closes a loop on the same file identity.
        os.symlink(self.folder / "main.crk", self.folder / "again.crk")
        write(self.folder, "alias_user.crk", "import again.{main}\npub fn twice() -> i32 { return 2 }\n")
        with self.assertRaises(Fault) as caught:
            ModuleLoader().discover(entry)
        self.assertEqual(caught.exception.diagnostic.code, "E201")
        self.assertEqual(caught.exception.diagnostic.message, "Import cycle: main.crk -> alias_user.crk -> main.crk")

    def test_builtin_module_names_are_unchanged(self):
        root = Path(modules.__file__).resolve().parents[2]
        self.assertEqual(builtin_module_name(root / "core" / "text.crk"), "core.text")
        self.assertEqual(builtin_module_name(str(root / "base" / "cleanup.crk")), "base.cleanup")
        self.assertEqual(builtin_module_name(modules.COMPILER_ENUMS / "task.crk"), "compiler.task")
        self.assertIsNone(builtin_module_name(write(self.folder, "text.crk", "")))
        self.assertIsNone(builtin_module_name(root / "tests" / "pass" / "missing.crk"))
        if hasattr(os, "symlink"):
            try: os.symlink(root / "core" / "text.crk", self.folder / "linked.crk")
            except OSError: return
            self.assertEqual(builtin_module_name(self.folder / "linked.crk"), "core.text")

    def test_a_load_resolves_each_path_once_and_never_the_compiler_folder(self):
        entry = self.chain(12)
        resolved = []
        original = Path.resolve
        def counting(path, *args, **options):
            resolved.append(str(path))
            return original(path, *args, **options)
        loader = ModuleLoader()
        with mock.patch.object(Path, "resolve", counting):
            loader.visit(entry, entry=True)
        compiler = str(Path(modules.__file__))
        self.assertNotIn(compiler, resolved)
        self.assertEqual(len(loader.modules), 13)
        # One realpath per distinct spelling of a module file, whatever the number of imports.
        self.assertEqual(sorted(resolved), sorted(set(resolved)))
        self.assertEqual(len(resolved), 13)

    def test_a_later_load_sees_an_edited_import_graph(self):
        entry = self.chain(3)
        first = ModuleLoader()
        first.discover(entry)
        self.assertEqual(len(first.modules), 4)
        write(self.folder, "m2.crk", "import m0.{f0}\npub fn f2() -> i32 { return 1 }\n")
        with self.assertRaises(Fault) as caught:
            ModuleLoader().discover(entry)
        self.assertEqual(caught.exception.diagnostic.message, "Import cycle: m0.crk -> m1.crk -> m2.crk -> m0.crk")
        write(self.folder, "m2.crk", "pub fn f2() -> i32 { return 2 }\n")
        again = ModuleLoader()
        again.discover(entry)
        self.assertEqual(again.sources[str(self.folder / "m2.crk")], "pub fn f2() -> i32 { return 2 }\n")


if __name__ == "__main__":
    unittest.main()
