"""One spelling may name different files or expose different exports to each importer."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.module_store import ModuleStore


class ImportParts(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.store = ModuleStore(self.entry)

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def test_selective_imports_share_syntax_but_resolve_relative_to_each_importer(self):
        self.entry.write_text('import "project:left/user" as a\nimport "project:right/user" as b\n'
                              'fn main() { print(a.read() + b.read()) }\n')
        for folder, number in (("left", 1), ("right", 2)):
            self.write(f"{folder}/leaf.crk", f"pub fn value() -> i32 {{ return {number} }}\n")
            self.write(f"{folder}/user.crk", "import leaf.{value}\npub fn read() -> i32 { return value() }\n")
        with (patch.object(modules, "parse_import", wraps=modules.parse_import) as parsed,
              patch.object(modules, "bundled_core", wraps=modules.bundled_core) as core):
            self.assertFalse(self.store.check_modules().diagnostics)
        spellings = [call.args[0].value for call in parsed.call_args_list]
        self.assertEqual(spellings.count("leaf.{value}"), 1)
        paths = [call.args[0] for call in core.call_args_list]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertIsNone(self.store._request_loader)
        edges = [(source.parent.name, target.parent.name) for source, name, target, _ in self.store.imports
                 if name == "leaf"]
        self.assertCountEqual(edges, [("left", "left"), ("right", "right")])
        self.assertFalse(modules.ModuleLoader().load(self.entry)[2])

    def test_package_visibility_remains_local_and_fault_uses_failing_site(self):
        self.write("pkg/leaf.crk", "pub(package) fn value() -> i32 { return 7 }\n")
        self.write("pkg/user.crk", 'import "project:pkg/leaf"\npub fn read() -> i32 { return leaf.value() }\n')
        self.entry.write_text('import "project:pkg/user"\nimport "project:pkg/leaf"\n'
                              'fn main() { print(user.read(), leaf.value()) }\n')
        with self.assertRaises(Fault) as raised:
            modules.ModuleLoader().discover(self.entry)
        expected = raised.exception.diagnostic
        self.assertEqual((expected.code, expected.token.file, expected.token.line), ("E204", str(self.entry), 3))
        actual, = self.store.check().diagnostics
        self.assertEqual((actual.code, actual.message, actual.token), (expected.code, expected.message, expected.token))

    def test_duplicate_import_does_not_hide_namespace_conflict(self):
        self.entry.write_text('import "project:lib" as n\nimport "project:lib" as n\nfn main() {}\n')
        self.write("lib.crk", "pub fn value() -> i32 { return 7 }\n")
        fault, = self.store.check().diagnostics
        self.assertEqual((fault.code, fault.token.line), ("E293", 2))
        self.entry.write_text(self.entry.read_text().replace("as n", "as other", 1))
        self.assertFalse(self.store.check_modules().diagnostics)

    def test_qualified_calls_resolve_explicit_and_inferred_type_positions(self):
        self.write("helper.crk", "pub fn first(comptime A: Type, comptime B: Type, a: A, b: B) -> A { return a }\n")
        source = ('import "project:helper"\n'
                  'fn main() { print(helper.first(i32, bool, 4, false), helper.first(3 as i32, true)) }\n')
        self.entry.write_text(source)
        self.assertFalse(self.store.check_modules().diagnostics)
        self.assertFalse(modules.ModuleLoader().load(self.entry)[2])
        self.entry.write_text(source.replace("bool", "Missing"))
        with self.assertRaises(Fault) as failed:
            modules.ModuleLoader().discover(self.entry)
        fault = failed.exception.diagnostic
        self.assertEqual((fault.code, fault.token.text), ("E130", "Missing"))

    def test_runtime_arity_excludes_type_and_integer_parameters(self):
        self.entry.write_text("fn identity(comptime T: Type, comptime N: usize, data: [N]T) -> [N]T { return data }\n"
                              "fn main() {}\n")
        loader = modules.ModuleLoader()
        loader.discover(self.entry)
        self.assertEqual(loader.type_operands["identity"], [0])
        self.assertEqual(loader.runtime_arity["identity"], 1)
        self.assertEqual(loader.type_operands["main"], [])
        self.assertEqual(loader.runtime_arity["main"], 0)
