"""Revalidate the entry's collection graph before reusing a check or build."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend import lockfile
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental import module_cache, program_join, semantic_dependencies as dep
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.tooling import build_receipt, build_watch


MODE = "[resolution]\ntransitive = true\n"
ROOTS = '[collections]\nlib = "../lib"\n'
GRANTS = '[permissions]\nproject = ["output"]\n'
INDIRECT = '[collections]\ntokens = "../tokens"\n'
INVALID = '[collections]\ntokens = "../absent"\n'


class CollectionCacheTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        for name in ("app", "lib", "tokens", "other"):
            (self.root / name).mkdir()
        self.entry = self.root / "app/main.crk"
        self.config = self.entry.with_name("crank.toml")
        self.config.write_text(MODE + ROOTS + GRANTS)
        self.entry.write_text('import "lib:item"\nfn main() { print(item.get()) }\n')
        (self.root / "lib/item.crk").write_text("pub fn get() -> i32 { return 1 }\n")
        self.leaf = self.root / "lib/crank.toml"
        self.assertEqual(lockfile.lock_command(self.entry, out=lambda line: None), 0)

    def manifest(self):
        loader = dep._RecordingLoader()
        loader.load(self.entry)
        return dep._manifest_for_loader(loader, str(self.entry), str(self.entry), None, _check_compiler=False)

    def test_graph_changes_without_a_source_change(self):
        store = program_join.keep(ModuleStore(self.entry))
        self.assertFalse(store.transitive)

        def check():
            self.assertFalse(program_join.check_program(store).diagnostics)
            self.assertTrue(store.transitive)
            ir = program_join.verify(store)
            manifest = self.manifest()
            self.assertEqual(ir.source_collections, manifest.collections)
            self.assertTrue(dep.manifest_still_holds(manifest, str(self.entry)))
            return manifest

        first = check()
        self.leaf.write_text(INDIRECT)
        self.assertFalse(dep.manifest_still_holds(first, str(self.entry)))
        expanded = check()
        self.assertFalse(store.rechecked)
        self.assertIn("tokens", dict(expanded.collections))
        # A redundant edge leaves the effective table and the pins alone.
        nested = self.root / "tokens/crank.toml"
        nested.write_text(ROOTS)
        self.assertTrue(dep.manifest_still_holds(expanded, str(self.entry)))
        nested.write_text(INVALID)
        self.assertFalse(dep.manifest_still_holds(expanded, str(self.entry)))
        with self.assertRaises(WholeProgram):
            program_join.check_program(store)
        self.assertTrue(store.transitive)
        self.assertFalse(store.modules_checked)
        nested.unlink()
        self.assertEqual(check(), expanded)
        self.leaf.unlink()
        self.assertEqual(check(), first)

    def test_direct_and_transitive_without_named_imports_or_permissions(self):
        self.entry.write_text("fn main() {}\n")
        self.config.write_text(ROOTS)
        direct = self.manifest()
        self.assertFalse(direct.collections)
        self.config.write_text(MODE + ROOTS)
        self.assertFalse(dep.manifest_still_holds(direct, str(self.entry)))
        graph = self.manifest()
        self.assertIn("lib", dict(graph.collections))
        self.assertTrue(dep.manifest_still_holds(graph, str(self.entry)))
        self.leaf.write_text(INDIRECT)
        self.assertFalse(dep.manifest_still_holds(graph, str(self.entry)))
        store = ModuleStore(self.entry)
        with self.assertRaises(WholeProgram):
            store.check_modules()
        self.assertTrue(store.transitive)
        self.config.write_text(ROOTS)
        self.assertFalse(dep.manifest_still_holds(graph, str(self.entry)))
        self.assertTrue(dep.manifest_still_holds(direct, str(self.entry)))
        self.assertFalse(store.check_modules().diagnostics)
        self.assertFalse(store.transitive)

    def test_imported_leaf_rebinding_checks_pins_before_reusing_modules(self):
        self.leaf.write_text(INDIRECT)
        self.entry.write_text('import "tokens:item"\nfn main() { print(item.get()) }\n')
        selected = self.root / "tokens/item.crk"
        selected.write_text("pub fn get() -> i32 { return 1 }\n")
        alternate = self.root / "other/item.crk"
        alternate.write_text("pub fn get() -> i32 { return 2 }\n")
        self.assertEqual(lockfile.lock_command(self.entry, out=lambda line: None), 0)
        store = ModuleStore(self.entry)
        self.assertFalse(store.check_modules().diagnostics)
        self.assertFalse(store.check_modules().modules)
        self.leaf.write_text('[collections]\ntokens = "../other"\n')
        with self.assertRaisesRegex(WholeProgram, "E802"):
            store.check_modules()
        self.assertFalse(store.modules_checked)
        with patch.object(lockfile, "_unlocked", True):
            self.assertIn(str(alternate), store.check_modules().modules)
            self.assertEqual(store.targets[self.entry][1]["tokens:item"], alternate)
        self.leaf.write_text(INDIRECT)
        self.assertFalse(store.check_modules().diagnostics)
        self.assertEqual(store.targets[self.entry][1]["tokens:item"], selected)
        self.assertEqual(list(module_cache.differences(store)), [])

    def test_disk_check_rejects_bad_leaf_then_recovers(self):
        def cached():
            return module_cache.check_cached(self.entry)[0]
        with patch.object(module_cache, "cache_key", return_value=bytes(32)):
            self.assertTrue(cached().modules)
            self.assertFalse(cached().modules)
            self.leaf.write_text(INVALID)
            self.assertIsNone(cached())
            self.leaf.unlink()
            self.assertFalse(cached().modules)

    @unittest.skipUnless(build_receipt.supported(), "build receipts require Linux")
    def test_build_receipt_tracks_absent_manifest_and_new_indirect_root(self):
        # Exercise the warm receipt path without running the native toolchain.
        options = dict.fromkeys(build_receipt.UNRECORDED, False)
        args = SimpleNamespace(**options, target_cpu=None, release=False, file=self.entry, output=self.root)
        recorder = build_receipt.Recorder(args, None, "on")
        self.addCleanup(recorder.close)
        recorder.entry = str(self.entry)
        recorder.watch()
        ModuleLoader().discover(self.entry)
        recorder.close()
        receipt = dict(request=build_receipt.request(recorder.options, recorder.entry, self.root),
                       asked=recorder.asked, tools={}, programs=None, absent=[], objects=False,
                       compiler=recorder.compiler[0], outputs={}, trace=None, version=None)
        self.assertIn(str(self.leaf), recorder.asked)
        self.assertTrue(recorder._holds(receipt, self.root))
        for text in (INVALID, INDIRECT):
            self.leaf.write_text(text)
            self.assertFalse(recorder._holds(receipt, self.root))
        self.leaf.unlink()
        self.assertTrue(recorder._holds(receipt, self.root))

    def test_watch_tracks_retargeted_directories_and_dangling_manifests(self):
        link = self.root / "alias"
        try:
            link.symlink_to(self.root / "tokens", target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.leaf.write_text('[collections]\ntokens = "../alias"\n')
        files = build_watch.BuildFiles()
        with files:
            ModuleLoader().discover(self.entry)
        self.assertFalse(files.changed())
        link.unlink()
        link.symlink_to(self.root / "other", target_is_directory=True)
        self.assertTrue(files.changed())
        with files:
            ModuleLoader().discover(self.entry)
        former_leaf = self.root / "other/crank.toml"
        former_leaf.symlink_to("missing")
        self.assertIn(str(former_leaf), files.changed())
        former_leaf.unlink()
        self.assertFalse(files.changed())
