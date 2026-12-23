"""One load asks the file system once per import spelling, and keeps every answer and fault."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Fault, Parser
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental.semantic_dependencies import _RecordingLoader


def write(folder, name, text):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class Counted:
    """The calls of one Path method or module function during a block, with their first argument."""
    def __init__(self, owner, name):
        self.owner, self.name, self.calls = owner, name, []

    def __enter__(self):
        original = getattr(self.owner, self.name)
        def counting(first, *args, **options):
            self.calls.append(str(first))
            return original(first, *args, **options)
        self.patch = mock.patch.object(self.owner, self.name, counting)
        self.patch.__enter__()
        return self.calls

    def __exit__(self, *failure):
        return self.patch.__exit__(*failure)


class RepeatedResolutionTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def shared(self, users=6):
        """users modules of one folder that all import the same leaf and the same bundled modules."""
        write(self.folder, "leaf.crk", "pub type Leaf { value: i32 }\nimpl Equal for Leaf from fields\n"
                                       "pub fn leaf(n: i32) -> Leaf { return Leaf { value: n } }\n")
        for i in range(users):
            write(self.folder, f"u{i}.crk",
                  'import leaf.{leaf}\nimport "core:text"\nimport "base:mem"\n'
                  f"pub type P{i} {{ x: i32 }}\nimpl Equal for P{i} from fields\n"
                  f"pub fn f{i}(n: i32) -> i32 {{\n    if leaf(n) == leaf(n) {{ return n + {i} }}\n    return 0\n}}\n")
        imports = "".join(f"import u{i}.{{f{i}}}\n" for i in range(users))
        calls = " + ".join(f"f{i}(1)" for i in range(users))
        return write(self.folder, "main.crk", f"{imports}fn main(host: Host) {{ print({calls}) }}\n")

    def test_each_import_spelling_is_looked_up_once_per_load(self):
        entry = self.shared()
        loader = ModuleLoader()
        with Counted(modules, "select_file") as selected, Counted(Path, "resolve") as resolved, \
                Counted(Path, "is_file") as tested:
            loader.visit(entry, entry=True)
        # No spelling is asked for twice, however many modules import it. Two spellings of
        # one file (base:mem and core:mem) are two questions; the prelude adds its two modules.
        spellings = {(spelling, None if ":" in spelling else importer.parent) for importer, spelling, _, _ in loader.imports}
        spellings |= {("core:host", None), ("base:equal", None)}
        self.assertEqual(len(selected), len(spellings) + len(loader._enum_files))
        self.assertEqual(len(loader._resolved_imports), len(spellings))
        self.assertEqual(selected.count(str(self.folder / "leaf.crk")), 1)
        self.assertEqual(selected.count(str(modules.BUNDLED_CORE / "text.crk")), 1)
        # One realpath per module file: the prelude and the shared imports add none.
        self.assertEqual(sorted(resolved), sorted(set(resolved)))
        self.assertEqual(len(resolved), len(loader.modules))
        # Two tests for a file per target of each spelling, and one for each file read.
        self.assertEqual(len(tested), 2 * len(selected) + len(loader.modules))
        # The answers are those of an import-by-import lookup.
        self.assertEqual([(a.name, spelling, b.name) for a, spelling, b, _ in loader.imports][:4],
                         [("main.crk", "u0", "u0.crk"), ("u0.crk", "leaf", "leaf.crk"),
                          ("u0.crk", "core:text", "text.crk"), ("text.crk", "base:mem", "mem.crk")])
        self.assertEqual(sum(spelling == "leaf" for _, spelling, _, _ in loader.imports), 6)
        self.assertIn(modules.BUNDLED_CORE / "host.crk", loader.unnamed_imports)
        self.assertIn(modules.BUNDLED_CORE.parent / "base" / "equal.crk", loader.unnamed_imports)

    def test_memoized_load_equals_a_load_without_the_tables(self):
        entry = self.shared()
        fast = ModuleLoader()
        fast.discover(entry)

        class Plain(ModuleLoader):
            def resolve_import(self, importer, module_name, token=None):
                return modules.resolve_import(importer, module_name, named=self.named_collections,
                                              target=self.target, token=token)
            def real(self, path): return Path(path).resolve()
        plain = Plain()
        plain.discover(entry)
        self.assertEqual(list(fast.modules), list(plain.modules))
        self.assertEqual(fast.modules, plain.modules)
        self.assertEqual(fast.sources, plain.sources)
        self.assertEqual(fast.unnamed_imports, plain.unnamed_imports)
        self.assertEqual([entry[:3] for entry in fast.imports], [entry[:3] for entry in plain.imports])
        self.assertEqual([(unit.kind, unit.value, unit.token.file, unit.token.line) for unit in fast.units],
                         [(unit.kind, unit.value, unit.token.file, unit.token.line) for unit in plain.units])

    def test_one_spelling_in_two_folders_names_two_files(self):
        write(self.folder, "a/util.crk", "pub fn value() -> i32 { return 1 }\n")
        write(self.folder, "b/util.crk", "pub fn value() -> i32 { return 2 }\n")
        write(self.folder, "a/first.crk", "import util.{value}\npub fn first() -> i32 { return value() }\n")
        write(self.folder, "b/second.crk", "import util.{value}\npub fn second() -> i32 { return value() }\n")
        entry = write(self.folder, "main.crk", "import a.first.{first}\nimport b.second.{second}\n"
                                               "fn main() { print(first() + second()) }\n")
        loader = ModuleLoader()
        loader.discover(entry)
        self.assertEqual([(a.name, spelling, b.relative_to(self.folder).as_posix()) for a, spelling, b, _ in loader.imports],
                         [("main.crk", "a.first", "a/first.crk"), ("first.crk", "util", "a/util.crk"),
                          ("main.crk", "b.second", "b/second.crk"), ("second.crk", "util", "b/util.crk")])
        self.assertEqual(loader.resolve_import(self.folder / "a" / "first.crk", "util"), self.folder / "a" / "util.crk")
        self.assertEqual(loader.resolve_import(self.folder / "b" / "second.crk", "util"), self.folder / "b" / "util.crk")

    def test_a_fault_is_not_kept_and_carries_the_token_of_its_own_import(self):
        write(self.folder, "os.crk", "pub fn name() -> i32 { return 0 }\n")
        write(self.folder, "os.native.crk", "pub fn name() -> i32 { return 1 }\n")
        loader = ModuleLoader(target="native")
        importer = self.folder / "main.crk"
        for line in (3, 9):
            token = Parser("\n" * (line - 1) + "x", file=str(importer)).t
            with self.assertRaises(Fault) as caught:
                loader.resolve_import(importer, "os", token)
            self.assertEqual((caught.exception.diagnostic.code, caught.exception.diagnostic.token.line), ("E298", line))
        self.assertEqual(loader._resolved_imports, {})
        # Once the fault is repaired the same loader answers, and then keeps the answer.
        (self.folder / "os.crk").unlink()
        self.assertEqual(loader.resolve_import(importer, "os"), self.folder / "os.native.crk")
        with Counted(modules, "select_file") as selected:
            self.assertEqual(loader.resolve_import(importer, "os"), self.folder / "os.native.crk")
        self.assertEqual(selected, [])

    def test_the_target_is_part_of_the_answer(self):
        write(self.folder, "os.native.crk", "pub fn name() -> i32 { return 1 }\n")
        write(self.folder, "os.wasm.crk", "pub fn name() -> i32 { return 2 }\n")
        importer = self.folder / "main.crk"
        loader = ModuleLoader(target="native")
        self.assertEqual(loader.resolve_import(importer, "os").name, "os.native.crk")
        loader.target = "wasm"
        self.assertEqual(loader.resolve_import(importer, "os").name, "os.wasm.crk")

    def test_a_later_load_sees_files_that_appeared_or_left(self):
        write(self.folder, "os.crk", "pub fn name() -> i32 { return 0 }\n")
        entry = write(self.folder, "main.crk", "import os.{name}\nimport user.{twice}\nfn main() { print(name() + twice()) }\n")
        write(self.folder, "user.crk", "import os.{name}\npub fn twice() -> i32 { return 2 * name() }\n")
        first = ModuleLoader()
        first.discover(entry)
        self.assertEqual([path.name for path in first.modules], ["main.crk", "os.crk", "user.crk"])
        write(self.folder, "os.native.crk", "pub fn name() -> i32 { return 1 }\n")
        with self.assertRaises(Fault) as caught:
            ModuleLoader().discover(entry)
        self.assertEqual((caught.exception.diagnostic.code, caught.exception.diagnostic.token.line), ("E298", 1))
        (self.folder / "os.crk").unlink()
        write(self.folder, "os.wasm.crk", "pub fn name() -> i32 { return 2 }\n")
        again = ModuleLoader()
        again.discover(entry)
        self.assertEqual([path.name for path in again.modules], ["main.crk", "os.native.crk", "user.crk"])
        self.assertEqual(again.sources[str(self.folder / "os.native.crk")], "pub fn name() -> i32 { return 1 }\n")
        (self.folder / "os.native.crk").unlink()
        with self.assertRaises(Fault) as caught:
            ModuleLoader().discover(entry)
        self.assertEqual(caught.exception.diagnostic.code, "E297")

    def test_a_missing_file_is_reported_at_each_load(self):
        entry = write(self.folder, "main.crk", "import gone.{f}\nfn main() { print(f()) }\n")
        for _ in range(2):
            with self.assertRaises(Fault) as caught:
                ModuleLoader().discover(entry)
            self.assertEqual(caught.exception.diagnostic.code, "E202")
            self.assertEqual(caught.exception.diagnostic.message, f"Module file not found: {self.folder / 'gone.crk'}")
        write(self.folder, "gone.crk", "pub fn f() -> i32 { return 1 }\n")
        loader = ModuleLoader()
        loader.discover(entry)
        self.assertEqual(len(loader.modules), 2)

    def test_the_recording_loader_still_records_every_probe_of_every_import(self):
        entry = self.shared(users=3)
        loader = _RecordingLoader()
        loader.discover(entry)
        leaf_probes = [probe for probe in loader.resolution_probes if Path(probe.path).name.startswith("leaf.")]
        # Three importers: each records the plain file and the file of each target.
        self.assertEqual([(Path(probe.path).name, probe.is_file) for probe in leaf_probes],
                         [("leaf.crk", True), ("leaf.native.crk", False), ("leaf.wasm.crk", False)] * 3)
        self.assertEqual(sum(Path(probe.path).name == "text.native.crk" for probe in loader.resolution_probes),
                         sum(spelling == "core:text" for _, spelling, _, _ in loader.imports))
        self.assertEqual(loader._resolved_imports, {})

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symbolic links")
    def test_a_linked_folder_loads_the_same_modules_with_one_realpath_each(self):
        entry = self.shared(users=2)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        link = Path(outside.name).resolve() / "linked"
        try: os.symlink(self.folder, link, target_is_directory=True)
        except OSError: self.skipTest("cannot create symbolic links")
        direct = ModuleLoader()
        direct.discover(entry)
        through = ModuleLoader()
        with Counted(Path, "resolve") as resolved:
            through.visit(link / "main.crk", entry=True)
        self.assertEqual(list(through.modules), list(direct.modules))
        self.assertEqual(through.sources, direct.sources)
        # The linked spelling of the entry and its real one need one realpath together.
        self.assertEqual(sorted(resolved), sorted(set(resolved)))
        self.assertEqual(len(resolved), len(through.modules))
        self.assertEqual(through.real(through._entry), self.folder / "main.crk")


class PreludeNameTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def loaded(self, text):
        loader = ModuleLoader()
        loader.discover(write(self.folder, "main.crk", text))
        return {path.name for path in loader.unnamed_imports}

    def test_a_prelude_name_is_bound_for_a_whole_word_only(self):
        self.assertEqual(self.loaded("fn subHost() -> i32 { return 1 }\nfn main() { print(subHost()) }\n"), set())
        self.assertEqual(self.loaded("fn Hosts() -> i32 { return 1 }\nfn stdios() -> i32 { return 2 }\n"
                                     "fn Equals() -> i32 { return 3 }\nfn main() { print(Hosts() + stdios() + Equals()) }\n"), set())
        self.assertEqual(self.loaded("fn main(host: Host) { print(1) }\n"), {"host.crk"})
        self.assertEqual(self.loaded("type P { x: i32 }\nimpl Equal for P from fields\nfn main() { print(1) }\n"), {"equal.crk"})
        # A word in a comment still binds, as it did: the test reads the text, not the tree.
        self.assertEqual(self.loaded("// takes no Host\nfn main() { print(1) }\n"), {"host.crk"})

    def test_the_word_test_runs_only_for_a_spelling_that_occurs(self):
        entry = write(self.folder, "main.crk", "fn subHost() -> i32 { return 1 }\nfn main() { print(subHost()) }\n")
        with Counted(modules.re, "search") as searched:
            ModuleLoader().visit(entry, entry=True)
        self.assertEqual(searched, [r"\bHost\b"])


if __name__ == "__main__":
    unittest.main()
