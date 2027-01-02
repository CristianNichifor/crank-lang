"""Entry opt-in, validation and request lifetime for local collection resolution."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import collection_graph, modules
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.lockfile import lock_command


ENABLED = "[resolution]\ntransitive = true\n"
DIRECT = '[collections]\nparser = "../parser"\n'
INDIRECT = '[collections]\ntokens = "../tokens"\n'


class TransitiveResolutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for name in ("app", "parser", "tokens"):
            (self.root / name).mkdir()
        self.entry = self.root / "app/main.crk"
        self.entry.write_text("fn main() {}\n")
        self.config = self.entry.with_name("crank.toml")
        self.lock = self.entry.with_name("crank.lock")
        self.dependency = self.root / "parser/crank.toml"
        self.dependency.write_text(INDIRECT)
        self.flags = [f"parser={self.root / 'tokens'}"]

    def reject(self, expected):
        loader = modules.ModuleLoader()
        with self.assertRaisesRegex(Fault, expected) as caught:
            loader.discover(self.entry)
        self.assertEqual(caught.exception.diagnostic.code, "E414")
        return loader

    def test_fresh_union_resolves_each_edge_once_but_offline_reports_recheck(self):
        self.config.write_text(ENABLED + DIRECT + "[permissions]\n")
        resolves = []
        resolve = Path.resolve

        def observe(path, *args, **kwargs):
            resolves.append(path)
            return resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", observe), \
                patch.object(Path, "lstat", autospec=True, side_effect=Path.lstat) as probe:
            roots = modules.named_collections(self.entry)
        expected = [self.config.parent, self.config.parent / "../parser"]
        if os.name == "posix":
            probe.assert_called_once_with(self.root / "tokens")
        else:
            expected.append(self.dependency.parent / "../tokens")
            probe.assert_not_called()
        self.assertEqual(resolves, expected)
        report = collection_graph.collection_graph(self.entry)
        self.assertEqual(roots, {**collection_graph.validated_union(report), "project": report.project})
        (self.root / "tokens").rmdir()
        with self.assertRaises(modules.CollectionDirectoryError):
            collection_graph.validated_union(report)
        with self.assertRaisesRegex(ValueError, "missing root"):
            modules.named_collections(self.entry)

    def test_disabled_does_not_walk_even_with_permissions_and_overrides(self):
        self.dependency.write_text("broken = [")
        with patch.object(collection_graph, "walk", side_effect=AssertionError):
            for mode in ("", "[resolution]\ntransitive = false\n"):
                self.config.write_text(mode + DIRECT + "[permissions]\n")
                loader = modules.ModuleLoader()
                loader.discover(self.entry)
                self.assertFalse(loader.transitive)
                self.assertEqual(dict(loader.permissions.roots)["parser"], str(self.root / "parser"))
                roots = modules.named_collections(self.entry, flags=self.flags)
                self.assertEqual(roots["parser"], self.root / "tokens")
                self.assertEqual(lock_command(self.entry, out=lambda _: None), 0)

    def test_import_hints_only_recommend_overrides_in_direct_mode(self):
        self.entry.write_text('import "missing:thing"\nfn main() {}\n')
        for mode in ("", ENABLED):
            for code, table in (("E291", DIRECT), ("E296", '[collections]\nparser = "../absent"\n')):
                with self.subTest(mode=mode, code=code):
                    self.config.write_text(mode + table + "[permissions]\n")
                    with self.assertRaises(Fault) as caught:
                        modules.ModuleLoader().discover(self.entry)
                    diagnostic = caught.exception.diagnostic
                    self.assertEqual(diagnostic.code, code)
                    if mode:
                        self.assertNotIn("--collection", diagnostic.hint)
                        self.assertIn("[collections]", diagnostic.hint)
                    else:
                        self.assertIn("--collection", diagnostic.hint)

    def test_resolution_schema_is_checked_before_lock_replacement(self):
        self.lock.write_bytes(b"keep")
        for value in ("true", "{}", "{transitive=1}", "{transitive='yes'}",
                      "{transitive=true, other=false}"):
            with self.subTest(value=value):
                self.config.write_text(f"resolution = {value}\n" + DIRECT)
                self.reject("transitive = true or false")
                self.assertEqual(lock_command(self.entry, out=lambda _: None), 2)
                self.assertEqual(self.lock.read_bytes(), b"keep")

    def test_unused_graph_requires_entry_policy_and_rejects_bad_grants(self):
        self.dependency.write_text(INDIRECT + "[permissions]\ntokens = []\n")
        self.config.write_text(ENABLED + DIRECT)
        loader = self.reject("indirect collection tokens")
        self.assertTrue(loader.transitive)
        self.assertEqual(lock_command(self.entry, out=lambda _: None), 2)
        self.assertFalse(self.lock.exists())
        self.config.write_text(ENABLED + DIRECT + "[permissions]\ntokens = 1\n")
        self.reject("permissions of tokens")
        self.assertEqual(lock_command(self.entry, check=True, as_json=True, out=lambda _: None), 2)

    def test_overrides_cannot_replace_or_repair_transitive_bindings(self):
        self.config.write_text(ENABLED + DIRECT + "[permissions]\n")
        with self.assertRaisesRegex(ValueError, "--collection"):
            modules.named_collections(self.entry, flags=self.flags)
        self.assertEqual(lock_command(self.entry, flags=self.flags, out=lambda _: None), 2)
        with patch.dict(modules._cli_collections, clear=True):
            modules.set_cli_collections(self.flags)
            self.assertTrue(self.reject("--collection").transitive)

    def test_no_imports_still_freezes_the_table_and_revalidates_unused_branches(self):
        self.config.write_text(ENABLED + DIRECT + "[permissions]\n")
        loader = modules.ModuleLoader()
        with patch.object(collection_graph, "walk", wraps=collection_graph.walk) as walk:
            loader.discover(self.entry)
            self.dependency.write_text('[collections]\ntokens = "../absent"\n')
            self.assertEqual(loader.named_collections()["tokens"], self.root / "tokens")
            walk.assert_called_once()
        self.assertEqual(loader.permissions.roots, loader.collection_table())
        self.assertEqual(list(dict(loader.collection_table())), ["parser", "project", "tokens"])
        self.assertTrue(self.reject("absent").transitive)
        self.dependency.unlink()
        self.config.write_text(ENABLED + DIRECT)
        other = modules.ModuleLoader()
        other.discover(self.entry)
        self.assertTrue(other.transitive)
        self.assertIsNone(other.permissions)
        self.assertEqual(list(dict(other.collection_table())), ["parser", "project"])

    def test_candidate_entry_replaces_disk_table_even_on_return_edge(self):
        self.config.write_text('[collections]\nmissing = "../missing"\n')
        self.dependency.write_text(INDIRECT + 'app = "../app"\n')
        candidate = {"resolution": {"transitive": True}, "permissions": {},
                     "collections": {"parser": "../parser"}}
        roots = modules.named_collections(self.entry, entry_document=candidate)
        self.assertEqual(list(roots), ["app", "parser", "project", "tokens"])
        self.assertEqual(roots["app"], roots["project"])
        self.assertIn("missing", self.config.read_text())
