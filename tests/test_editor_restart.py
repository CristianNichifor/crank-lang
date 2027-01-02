"""Offline editor restart trial. Only an unchanged project can supply the first answers."""

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.incremental import module_cache
from crank_lang.tooling.lsp_index import OpeningStore
from crank_lang.tooling.lsp_server import Server
from tools.bench import editor_restart as restart


MAIN = 'import "project:worker"\nfn main() { print(worker.value()) }\n'
WORKER = 'import "project:leaf"\npub fn value() -> i32 { return leaf.answer() }\n'
LEAF = 'pub fn answer() -> i32 { return 7 }\n'


class EditorRestartTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        home = patch.dict(os.environ, {"XDG_CACHE_HOME": str(base / "home")})
        home.start()
        self.addCleanup(home.stop)
        self.folder = base / "trial"
        self.record = self.folder / "restart.json"
        root = base / "project"
        root.mkdir()
        self.entry, self.worker, self.leaf = [root / name for name in ("main.crk", "worker.crk", "leaf.crk")]
        self.manifest = root / "crank.toml"
        for path, text in ((self.entry, MAIN), (self.worker, WORKER), (self.leaf, LEAF), (self.manifest, "")):
            path.write_text(text, encoding="utf-8", newline="")

    def checked(self):
        store = OpeningStore(self.entry, {str(self.entry): MAIN})
        store.ownership = False
        result = store.check_resident()
        self.assertEqual(result.diagnostics, [])
        self.assertEqual(set(store.modules), {self.entry, self.worker, self.leaf})
        return store

    def snapshot(self):
        self.assertTrue(restart.save(self.checked(), self.folder))

    def restore(self, buffers=None):
        if buffers is None:
            buffers = {str(self.entry): MAIN}
        return restart.restore(self.entry, buffers, self.folder)

    def test_dependency_changes_even_with_same_size_and_timestamp(self):
        self.snapshot()
        for path, text, replacement in ((self.leaf, LEAF, LEAF.replace("7", "8")),
                                        (self.worker, WORKER, WORKER.replace("answer", "absent"))):
            with self.subTest(path=path):
                stat = path.stat()
                path.write_text(replacement, encoding="utf-8", newline="")
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertIsNone(self.restore())
                path.write_text(text, encoding="utf-8", newline="")
                self.assertIsNotNone(self.restore())
        self.leaf.unlink()
        self.assertIsNone(self.restore())

    def test_fresh_parts_alone_can_exceed_the_restore_budget(self):
        with patch.object(restart, "MAX_SPANS", 2):
            self.snapshot()
            self.assertIsNotNone(self.restore())
            changed = WORKER.replace("return leaf.answer()", "let n = leaf.answer() return n + n")
            self.worker.write_text(changed, encoding="utf-8", newline="")
            with self.assertRaises(module_cache.Miss):
                restart._restore(self.entry, {str(self.entry): MAIN}, self.folder, partial=True)
        with patch.object(restart, "MAX_SPANS", 5):
            result, _ = restart._restore(self.entry, {str(self.entry): MAIN}, self.folder, partial=True)
            self.assertEqual(result.modules, [str(self.worker), str(self.entry)])

    def test_selective_relocates_calls_and_rejects_changed_transitive_import(self):
        self.snapshot()
        seed = self.record.read_bytes()

        def selective():
            return restart._restore(self.entry, {str(self.entry): MAIN}, self.folder, selective=True)

        for prefix in ("// moved\n", "\n\n"):
            changed = prefix + WORKER.replace("answer()", "answer() + 1")
            self.worker.write_text(changed, encoding="utf-8", newline="")
            result, restored = selective()
            self.assertEqual(result.modules, [str(self.worker)])
            fresh = self.checked()
            for path in fresh.modules:
                self.assertEqual(restored.opening_parts[path][1][0].occurrences,
                                 fresh.opening_parts[path][1][0].occurrences)
        self.leaf.write_text(LEAF.replace("7", "8"), encoding="utf-8", newline="")
        with self.assertRaises(module_cache.Miss): selective()
        self.leaf.write_text(LEAF, encoding="utf-8", newline="")
        self.worker.write_text(WORKER, encoding="utf-8", newline="")
        self.assertEqual(selective()[0].modules, [])
        self.assertEqual(self.record.read_bytes(), seed)

    def test_two_direct_changes_may_share_an_unchanged_leaf_but_not_import_each_other(self):
        second = self.worker.with_name("second.crk")
        second.write_text(WORKER, encoding="utf-8", newline="")
        source = 'import "project:second"\n' + MAIN.replace("worker.value()", "worker.value(), second.value()")
        self.entry.write_text(source, encoding="utf-8", newline="")
        buffers = {str(self.entry): source}

        def fresh():
            store = OpeningStore(self.entry, buffers)
            store.ownership = False
            self.assertEqual(store.check_resident().diagnostics, [])
            return store

        self.assertTrue(restart.save(fresh(), self.folder))
        self.worker.write_text("// first\n" + WORKER, encoding="utf-8", newline="")
        second.write_text("// other\n\n" + WORKER, encoding="utf-8", newline="")
        with self.assertRaises(module_cache.Miss):
            restart._restore(self.entry, buffers, self.folder)
        result, restored = restart._restore(self.entry, buffers, self.folder, selective=True)
        self.assertCountEqual(result.modules, [str(self.worker), str(second)])
        current = fresh()
        for path in current.modules:
            self.assertEqual(restored.opening_parts[path][1][0].occurrences,
                             current.opening_parts[path][1][0].occurrences)
        self.leaf.write_text(LEAF.replace("7", "8"), encoding="utf-8", newline="")
        with self.assertRaises(module_cache.Miss):
            restart._restore(self.entry, buffers, self.folder, selective=True)

        linked = WORKER.replace("project:leaf", "project:worker").replace("leaf.answer()", "worker.value()")
        second.write_text(linked, encoding="utf-8", newline="")
        self.assertTrue(restart.save(fresh(), self.folder))
        self.worker.write_text(WORKER, encoding="utf-8", newline="")
        second.write_text("\n" + linked, encoding="utf-8", newline="")
        for mode in ("selective", "partial"):
            with self.assertRaises(module_cache.Miss):
                restart._restore(self.entry, buffers, self.folder, **{mode: True})

    def test_selective_never_guesses_an_unverified_target(self):
        self.snapshot()
        self.worker.write_text("\n" + WORKER, encoding="utf-8", newline="")
        for move in (lambda x: x + 1, float):
            document = restart._read(self.folder)
            module = document["modules"][0]
            target = module["occurrences"][str(self.entry)][0][3]
            target[1] = move(target[1])
            generation = restart._generation(document["files"], document["digests"])
            module["navigation_digest"] = restart._navigation_digest(self.entry, generation, module)
            with patch.object(restart, "_read", return_value=document), self.assertRaises(module_cache.Miss):
                restart._restore(self.entry, {str(self.entry): MAIN}, self.folder, selective=True)

    def test_overlays_and_other_entry_do_not_reuse_the_record(self):
        self.snapshot()
        self.assertIsNone(self.restore({str(self.entry): "// edit\n" + MAIN}))
        self.assertIsNone(self.restore({str(self.entry): MAIN, str(self.leaf): "// edit\n" + LEAF}))
        other = self.entry.with_name("other.crk")
        other.write_text(MAIN, encoding="utf-8", newline="")
        self.assertIsNone(restart.restore(other, {str(other): MAIN}, self.folder))

    def test_reopened_changed_entry_and_other_compiler_miss(self):
        self.snapshot()
        with patch.object(module_cache, "compiler_digest", return_value="new"):
            self.assertIsNone(self.restore())
        changed = MAIN.replace("value", "other")
        self.entry.write_text(changed, encoding="utf-8", newline="")
        self.assertIsNone(self.restore())
        self.assertIsNone(self.restore({str(self.entry): changed}))

    def test_project_policy_and_new_lock_are_inputs(self):
        self.snapshot()
        self.manifest.write_text("[permissions]\nproject = []\n", encoding="utf-8", newline="")
        self.assertIsNone(self.restore())
        self.manifest.write_text("", encoding="utf-8", newline="")
        self.assertIsNotNone(self.restore())
        self.entry.with_name("crank.lock").write_text("invalid", encoding="utf-8", newline="")
        self.assertIsNone(self.restore())

    def test_retargeted_collection_with_identical_source_is_a_miss(self):
        for name in ("left", "right"):
            folder = self.entry.parent / name
            folder.mkdir()
            (folder / "leaf.crk").write_text(LEAF, encoding="utf-8", newline="")
        self.worker.write_text(WORKER.replace("project:leaf", "local:leaf"), encoding="utf-8", newline="")
        self.leaf = self.entry.parent / "left" / "leaf.crk"
        self.manifest.write_text('[collections]\nlocal = "left"\n', encoding="utf-8", newline="")
        self.assertEqual(lock_command(self.entry.parent, out=lambda _: None), 0)
        self.snapshot()
        self.assertIsNotNone(self.restore())
        self.manifest.write_text('[collections]\nlocal = "right"\n', encoding="utf-8", newline="")
        self.assertEqual(lock_command(self.entry.parent, out=lambda _: None), 0)
        self.assertIsNone(self.restore())

    def test_interrupted_record_is_a_miss_and_a_new_save_repairs_it(self):
        self.assertIsNone(self.restore())
        self.snapshot()
        data = self.record.read_bytes()
        for partial in (b"", data[:12], data[:-7]):
            with self.subTest(length=len(partial)):
                self.record.write_bytes(partial)
                self.assertIsNone(self.restore())
        self.snapshot()
        self.assertIsNotNone(self.restore())
        with patch.object(restart, "MAX_BYTES", 8):
            self.assertIsNone(self.restore())

    def test_failed_publication_keeps_previous_complete_record(self):
        self.snapshot()
        previous = self.record.read_bytes()
        store = self.checked()
        with patch.object(os, "replace", side_effect=OSError("interrupted")) as replace:
            self.assertFalse(restart.save(store, self.folder))
            replace.assert_called_once()
        self.assertEqual(list(self.folder.iterdir()), [self.record])
        self.assertEqual(self.record.read_bytes(), previous)
        self.assertIsNotNone(self.restore())

    def test_in_range_target_from_previous_generation_is_a_miss(self):
        self.snapshot()
        old = json.loads(self.record.read_bytes().split(b"\n", 1)[1])
        self.worker.write_text("\n" + WORKER, encoding="utf-8", newline="")
        self.snapshot()
        self.assertIsNotNone(self.restore())
        new = json.loads(self.record.read_bytes().split(b"\n", 1)[1])
        old_entry, new_entry = old["modules"][0], new["modules"][0]
        self.assertNotEqual(old_entry["occurrences"], new_entry["occurrences"])
        new_entry["occurrences"] = old_entry["occurrences"]
        self.invalid(json.dumps(new).encode())
        new["modules"][0] = old_entry
        self.invalid(json.dumps(new).encode())

    def test_file_table_slots_for_tokens_and_navigation_are_bounded(self):
        self.snapshot()
        document = restart._read(self.folder)
        module = document["modules"][0]
        self.assertEqual(module["tokens"][0][-1], 0)
        site = module["occurrences"][str(self.entry)][0][3]
        self.assertEqual(document["files"][site[0]], str(self.worker))
        for bad in (-1, False, len(document["files"])):
            with self.subTest(slot=bad):
                module["tokens"][0][-1] = bad
                self.invalid(json.dumps(document).encode())
                module["tokens"][0][-1] = 0
                site[0] = bad
                generation = restart._generation(document["files"], document["digests"])
                module["navigation_digest"] = restart._navigation_digest(self.entry, generation, module)
                self.invalid(json.dumps(document).encode())
                site[0] = document["files"].index(str(self.worker))
                module["navigation_digest"] = restart._navigation_digest(self.entry, generation, module)

    def test_inconsistent_module_and_navigation_records_are_misses(self):
        self.snapshot()
        body = self.record.read_bytes().split(b"\n", 1)[1]
        for problem in ("duplicate slot", "missing module", "header", "span", "target", "invalid type"):
            with self.subTest(problem=problem):
                data = json.loads(body)
                module = data["modules"][0]
                occurrence = module["occurrences"][str(self.entry)][0]
                if problem == "duplicate slot":
                    data["files"][1] = data["files"][0]
                elif problem == "missing module":
                    data["modules"].pop()
                elif problem == "header":
                    module["indexes"][0] = -1
                elif problem == "span":
                    occurrence[0] = True
                elif problem == "target":
                    occurrence[3][2] = len(WORKER) + 1
                else:
                    module["generic"] = 0
                self.invalid(json.dumps(data).encode())

    def invalid(self, body):
        self.record.write_bytes(module_cache.seal(module_cache.cache_key(), body) + b"\n" + body)
        self.assertIsNone(self.restore())

    def test_well_framed_but_invalid_record_is_a_miss(self):
        self.snapshot()
        _, body = self.record.read_bytes().split(b"\n", 1)
        record = json.loads(body)
        for invalid in (b"{", b"[]", b"{}", json.dumps({**record, "format": "obsolete"}).encode()):
            with self.subTest(prefix=invalid[:24]):
                self.invalid(invalid)

    def open(self, server):
        server.handle({"method": "textDocument/didOpen", "params": {
            "textDocument": {"uri": self.entry.as_uri(), "text": MAIN}}})

    def navigation(self, server, source, *, restored=False):
        line = source.splitlines()[-1]
        params = {"textDocument": {"uri": self.entry.as_uri()},
                  "position": {"line": len(source.splitlines()) - 1, "character": line.index("value")},
                  "context": {"includeDeclaration": True}}
        replies = {}
        for method in ("definition", "references", "hover"):
            replies[method] = server.handle({"method": "textDocument/" + method, "params": params})
            if restored and method != "hover":  # Inferred effects may require a whole analysis.
                self.assertFalse(server.analyses.unfinished(str(self.entry)).whole)
        return replies

    def servers(self):
        self.snapshot()
        warm = Server(io.BytesIO())
        fresh = Server(io.BytesIO(), stores=0)

        def inject(entry, buffers, *args, **kwargs):
            restored = self.restore(buffers)
            self.assertIsInstance(restored, OpeningStore)
            self.assertEqual(restored.rechecked, [])
            warm.stores.held[entry] = [restored, warm.stores.refresh]
            return restored.finished(), restored

        with patch.object(warm.stores, "check", side_effect=inject) as load:
            self.open(warm)
            load.assert_called_once()
        self.open(fresh)
        return warm, fresh

    def test_transitive_fault_after_restart_and_repair_match_cold_diagnostics(self):
        warm, fresh = self.servers()
        for text in (LEAF.replace("7", "missing"), LEAF):
            with self.subTest(text=text):
                self.leaf.write_text(text, encoding="utf-8", newline="")
                for server in (warm, fresh):
                    server.handle({"method": "workspace/didChangeWatchedFiles", "params": {
                        "changes": [{"type": 2, "uri": self.leaf.as_uri()}]}})
                self.assertEqual(warm.published, fresh.published)
                diagnostics = fresh.published[str(self.entry)].get(str(self.leaf), [])
                self.assertEqual([d["code"] for d in diagnostics], ["E101"] if text != LEAF else [])
        self.assertEqual(self.navigation(warm, MAIN), self.navigation(fresh, MAIN))

    def test_first_navigation_and_edits_match_fresh_server(self):
        warm, fresh = self.servers()
        for change in (None, "// shifted\n" + MAIN, MAIN):
            with self.subTest(change=change):
                if change is not None:
                    for server in (warm, fresh):
                        server.handle({"method": "textDocument/didChange", "params": {
                            "textDocument": {"uri": self.entry.as_uri()}, "contentChanges": [{"text": change}]}})
                self.assertEqual(warm.published, fresh.published)
                expected = self.navigation(fresh, change or MAIN)
                self.assertTrue(all(expected.values()))
                self.assertEqual(expected["definition"][0]["uri"], self.worker.as_uri())
                self.assertEqual(self.navigation(warm, change or MAIN, restored=change is None), expected)
