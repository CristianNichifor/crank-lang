"""Small protocol fixtures only. Application timings belong to hosted runners."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import editor_restart as restart, profile_lsp_restart as profile


class RestartProfileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        home = patch.dict(os.environ, {"XDG_CACHE_HOME": str(root / "home")})
        home.start()
        self.addCleanup(home.stop)
        self.folder = root / "trial"
        project = root / "project"
        project.mkdir()
        (project / "crank.toml").write_text("")
        self.entry = project / "main.crk"
        self.worker = project / "worker.crk"
        self.entry.write_text('import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.value()) }\n', newline="")
        self.worker.write_text("pub fn value() -> i32 { return 7 }\n", newline="")

    def opening(self, publish=False, *, partial=False):
        server = profile.lsp_server.Server(io.BytesIO())
        stats = {}
        with restart.installed(server, self.folder, stats, publish=publish, partial=partial):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": self.entry.as_uri(), "text": self.entry.read_text()}}})
        if stats["status"] == "hit":
            self.assertIn((self.entry, True), server.stores.facts)
            self.assertIn((self.worker, False), server.stores.facts)
        return stats

    def test_stats_never_replace_the_seed_between_server_exits(self):
        def run(server, inbox):
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": self.entry.as_uri(), "text": self.entry.read_text()}}})
            return 0

        def serve():
            return profile.lsp_server.run(profile.lsp_server.Server(io.BytesIO()), None)

        self.folder.mkdir()
        with patch.object(profile.lsp_server, "serve", serve), patch.object(profile.lsp_server, "run", run):
            for arm in ("empty", "restart", "control"):
                self.assertEqual(profile.serve(self.folder, arm), 0)
                status = json.loads(profile._stats_path(self.folder, arm).read_text())["status"]
                self.assertEqual(status, "saved" if arm == "empty" else "hit")
                record = self.folder / "restart.json"
                if arm == "empty": seed = record.read_bytes()
                self.assertEqual(record.read_bytes(), seed)

    def test_seed_and_independent_readers_keep_the_same_record(self):
        seed = self.opening(publish=True)
        self.assertEqual(seed["status"], "saved")
        self.assertGreaterEqual(seed["rechecked"], 3)
        hit = self.opening()
        self.assertEqual(hit["status"], "hit")
        self.assertEqual(hit["rechecked"], 0)
        self.assertEqual(hit["bytes"], seed["bytes"])
        self.assertLessEqual(seed["pack_ms"] + seed["serialize_ms"], seed["write_ms"])
        self.assertLessEqual(sum(hit[key] for key in ("decode_ms", "prepare_ms", "validate_ms", "attach_ms")),
                             hit["read_ms"])
        original = self.worker.read_bytes()
        self.worker.write_bytes(b"// shifted\n" + original)
        changed = self.opening()
        self.assertEqual(changed["status"], "miss")
        self.assertEqual(changed["rechecked"], seed["rechecked"])
        self.worker.write_bytes(original)
        self.assertEqual(self.opening()["status"], "hit")

    def test_partial_span_budget_includes_restored_and_fresh_occurrences(self):
        seed = self.opening(publish=True)
        record = self.folder / "restart.json"
        original = record.read_bytes()
        modules = restart._read(self.folder)["modules"]
        spans = sum(len(m["closures"]) + sum(map(len, m["occurrences"].values())) for m in modules)
        changed = self.worker.read_text().replace("return 7", "let n = 7 return n + n")
        self.worker.write_text(changed, newline="")
        with patch.object(restart, "MAX_SPANS", spans):
            rejected = self.opening(partial=True)
            self.assertEqual(rejected["status"], "miss")
            self.assertEqual(rejected["rechecked"], seed["modules"])
        self.assertEqual(self.opening(partial=True)["status"], "partial")
        self.assertEqual(record.read_bytes(), original)

    def test_partial_refuses_changed_permissions_graph_and_shared_provider(self):
        manifest = self.entry.with_name("crank.toml")
        manifest.write_text('[permissions]\nproject = ["output"]\n')
        original = self.worker.read_text()
        changed = original.replace("7", "8")
        self.assertEqual(self.opening(publish=True)["status"], "saved")
        self.worker.write_text(changed, newline="")
        result = self.opening(partial=True)
        self.assertEqual(result["checked_files"], ["worker.crk", "main.crk"])
        self.assertEqual(set(result["module_check_ms"]), set(result["checked_files"]))
        self.assertLessEqual(sum(result["module_check_ms"].values()), result["validate_ms"])
        manifest.write_text('[permissions]\nproject = ["output", "args"]\n')
        self.assertEqual(self.opening(partial=True)["status"], "miss")
        manifest.write_text('[permissions]\nproject = ["output"]\n')
        self.worker.write_text('import "core:bytes"\n' + changed, newline="")
        self.assertEqual(self.opening(partial=True)["status"], "miss")

        self.worker.write_text(original, newline="")
        self.entry.write_text('import "project:other"\n' + self.entry.read_text(), newline="")
        other = self.entry.with_name("other.crk")
        other.write_text('import "project:worker"\npub fn get() -> i32 { return worker.value() }\n', newline="")
        self.assertEqual(self.opening(publish=True)["status"], "saved")
        self.worker.write_text(changed, newline="")
        self.assertEqual(self.opening(partial=True)["status"], "miss")
        other.write_text("// second edit\n" + other.read_text(), newline="")
        self.assertEqual(self.opening(partial=True)["status"], "miss")

    def test_private_replay_checks_moved_oracle_and_restores_disk(self):
        bench = profile.bench
        root = self.entry.parent
        original = self.worker.read_bytes()
        initialize, entry, imported, query = bench.project_inputs(root, "worker.crk", "worker.value(")
        previous = bench.fresh_answers(initialize, (entry, imported), query)
        inputs = initialize, entry, imported, original.decode().replace("7", "8"), query, previous

        def check(folder, arm, initialize, entry, changed, query, expected):
            self.assertEqual(expected[1][bench.NAVIGATION[0]][0]["range"]["start"]["line"], 1)
            self.assertEqual(changed["textDocument"]["text"], self.worker.read_text())
            return dict(open_ms=5, navigation_ms=2, parity="passed",
                        trial=dict(status="ordinary" if arm == "ordinary" else "miss"))

        with (patch.dict(bench.PROJECTS, {root.name: ("worker.crk", "worker.value(")}),
              patch.object(profile, "_private_session", side_effect=check)):
            result = profile.private_replay(root, self.folder, inputs, None, {"status": "miss"})
        self.assertEqual(result["summary"]["partial"]["misses"], len(profile.PRIVATE_ARMS))
        self.assertEqual(self.worker.read_bytes(), original)

    def test_definition_first_reuses_private_edit_after_restore(self):
        bench = profile.bench
        original = 'import "core:bytes"\n' + self.worker.read_text()
        self.worker.write_text(original, newline="")
        initialize, entry, worker, query = bench.project_inputs(self.entry.parent, "worker.crk", "worker.value(")
        self.assertEqual(self.opening(publish=True)["status"], "saved")
        for changed in (original.replace("7", "8"), "// moved\n" + original):
            server = profile.lsp_server.Server(io.BytesIO())
            stats = {}
            uri = self.worker.as_uri()
            expected = bench.fresh_answers(initialize, (entry, bench.open_document(uri, changed)), query)[1]
            with self.subTest(changed=changed), restart.installed(server, self.folder, stats, publish=False):
                server.handle({"method": "initialize", "params": initialize})
                for document in (entry, worker):
                    server.handle({"method": "textDocument/didOpen", "params": document})
                server.handle({"method": "textDocument/didChange", "params": {
                    "textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": changed}]}})
                self.assertEqual(stats["status"], "hit")
                store = server.stores.held[str(self.entry)][0]
                self.assertIsNotNone(store.prior_entry)
                with patch.object(restart.IndexStore, "_recheck", autospec=True,
                                  side_effect=restart.IndexStore._recheck) as recheck:
                    for method in bench.NAVIGATION:
                        self.assertEqual(server.handle({"method": method, "params": query}), expected[method])
                    self.assertNotIn(self.entry, [call.args[2] for call in recheck.call_args_list])
                self.assertFalse(server.analyses.unfinished(str(self.entry)).whole)

    def test_type_table_interns_by_child_slots_without_reencoding_types(self):
        Ty = restart.cache.Ty
        a, b = Ty("i32"), Ty("u8")
        types = [Ty("fn", a, args=(a, b)), Ty("fn", Ty("i32"), args=(Ty("i32"), Ty("u8"))),
                 Ty("fn", b, args=(a, b)), Ty("fn", a, args=(b, a)), Ty("array", b, 5), Ty("array", b, 6)]
        reference = restart.cache._Writer()
        expected = reference.value(types)
        writer = restart._Writer({})
        with patch.object(json, "dumps", side_effect=AssertionError("per-type JSON encoding")):
            self.assertEqual(writer.value(types), expected)
        self.assertEqual(writer.types, reference.types)

    def test_rejected_record_reports_encoded_size(self):
        with patch.object(restart, "MAX_BYTES", 512):
            trial = self.opening(publish=True)
        self.assertEqual(trial["status"], "miss")
        self.assertEqual(trial["write_failure"], "record byte limit")
        self.assertGreater(trial["encoded_bytes"], 512)
        self.assertFalse((self.folder / "restart.json").exists())

    def test_superseded_writer_leaves_no_record(self):
        with patch.object(restart, "_document", return_value={}):
            with self.assertRaises(restart.Superseded):
                restart.save(None, self.folder, stop=lambda: True)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_fallback_is_timed_and_never_credited_as_a_restore(self):
        def row(status, elapsed):
            return dict.fromkeys((*profile.editor_pairs.STAGES, "through_navigation_ms",
                                  "definition_ms", "references_ms"), elapsed) | {
                "open_entry_ms": elapsed / 2, "open_import_ms": elapsed / 2,
                "trial": dict(status=status, rechecked=0, bytes=20, modules=2)}

        rounds = [dict(ordinary=row("ordinary", 3), empty=row("saved", 4), restart=row("hit", 1),
                       control=row("hit", 2)) for _ in range(3)]
        rounds[1]["restart"] = row("miss", 7)
        summary = profile.summarize(rounds)["restart"]
        self.assertEqual((summary["hits"], summary["misses"]), (2, 1))
        self.assertEqual(summary["timings"]["open_ms"]["maximum"], 7)
        rounds[1]["empty"]["trial"]["bytes"] = 10
        with self.assertRaises(ValueError):
            profile.summarize(rounds)
        rounds[1]["empty"]["trial"]["bytes"] = 20
        rounds[0]["control"]["trial"]["rechecked"] = 1
        with self.assertRaises(ValueError):
            profile.summarize(rounds)
