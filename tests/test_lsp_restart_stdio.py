"""Cross-process editor restart parity on a tiny project, with no timing assertions."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tools.bench import benchmark_lsp as bench, profile_lsp_restart as profile


MAIN = 'import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.value()) }\n'
WORKER = 'pub fn value() -> i32 { return 7 }\n'


class RestartStdio(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.folder = root / "trial"
        self.folder.mkdir()
        project = root / "project"
        project.mkdir()
        (project / "crank.toml").write_text("")
        entry = project / "main.crk"
        entry.write_text(MAIN, newline="")
        self.worker = project / "worker.crk"
        self.worker.write_text(WORKER, newline="")
        self.entry = bench.open_document(entry.as_uri(), MAIN)
        self.initialize = {"rootUri": project.as_uri(), "capabilities": {}}
        self.navigation = {"textDocument": {"uri": entry.as_uri()},
                           "position": {"line": 2, "character": MAIN.splitlines()[2].index("value")},
                           "context": {"includeDeclaration": True}}

    @contextmanager
    def session(self, arm, status, *, errors=()):
        command = [sys.executable, "-B", profile.__file__, "--serve", str(self.folder), arm]
        client = bench.Client(timeout=30, cwd=bench.ROOT, command=command)
        try:
            self.assertNotIn("error", client.request("initialize", self.initialize))
            client.notify("initialized", {})
            client.notify("textDocument/didOpen", self.entry)
            initial = client.diagnostics_for(self.entry["textDocument"]["uri"])
            self.assertEqual([item["code"] for item in initial], list(errors))
            yield client
            self.assertEqual(client.close(), 0)
        finally:
            client.stop()
        stats = json.loads(profile._stats_path(self.folder, arm).read_text())
        self.assertEqual(stats["status"], status, stats)
        if status == "hit":
            self.assertEqual(stats["rechecked"], 0)
        elif status == "partial":
            self.assertEqual(stats["rechecked"], 1 if arm == "selective" else 2)
            self.assertGreater(stats["modules"], 2)
        elif not errors:  # Failing checks fall back to whole analysis without module counters.
            self.assertGreater(stats["rechecked"], 0)

    def parity(self, client, line, overlay=None, *, references_first=False):
        documents = [self.entry] if overlay is None else [self.entry, overlay]
        expected = bench.fresh_answers(self.initialize, documents, self.navigation)
        self.assertEqual(expected[0], {})
        definition = expected[1]["textDocument/definition"][0]
        self.assertEqual(definition["uri"], self.worker.as_uri())
        self.assertEqual(definition["range"]["start"]["line"], line)
        self.assertIn(definition, expected[1]["textDocument/references"])
        bench.require_parity(client, self.navigation, expected, "restart", references_first=references_first)

    def test_restore_unwatched_edits_repair_overlay_and_cold_fallback(self):
        with self.session("empty", "saved") as client:
            self.parity(client, 0)
        record = self.folder / "restart.json"
        seed = record.read_bytes()
        uri = self.worker.as_uri()
        with self.session("restart", "hit") as client:
            self.parity(client, 0)
            # No workspace notification. The next semantic request must
            # validate the files behind the restored captures.
            stat = self.worker.stat()
            self.worker.write_text("\n" + WORKER.rstrip("\n"), newline="")
            os.utime(self.worker, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.parity(client, 1, references_first=True)
            self.worker.write_text(WORKER.replace("7", "missing"), newline="")
            expected, _ = bench.fresh_answers(self.initialize, [self.entry], self.navigation)
            self.assertEqual([item["code"] for item in expected[uri]], ["E101"])
            reply = client.request("textDocument/documentSymbol", {"textDocument": self.navigation["textDocument"]})
            self.assertNotIn("error", reply)
            self.assertEqual(bench.active_diagnostics(client.published), expected)
            self.worker.write_text(WORKER, newline="")
            self.parity(client, 0)
            overlay = bench.open_document(uri, "// overlay\n\n" + WORKER)
            client.notify("textDocument/didOpen", overlay)
            self.parity(client, 2, overlay)
            self.worker.write_text("// newer disk\n" + WORKER, newline="")
            self.parity(client, 2, overlay, references_first=True)
            client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            self.parity(client, 1)

        with self.session("control", "miss") as client:
            self.parity(client, 1)
        self.assertEqual(record.read_bytes(), seed)

    def test_partial_restart_rechecks_private_edit_and_rejects_changed_contract(self):
        original = "fn helper() -> i32 { return 7 }\n" + WORKER.replace("7", "helper()")
        self.worker.write_text(original, newline="")
        with self.session("empty", "saved") as client:
            self.parity(client, 1)
        record = self.folder / "restart.json"
        seed = record.read_bytes()

        # Only the private body changes. All public locations move by one
        # line, including the target captured in the unchanged importer's index.
        changed = original.replace("return 7", "\n    return 8")
        for arm in ("partial", "selective"):
            self.worker.write_text(changed, newline="")
            with self.session(arm, "partial") as client:
                self.parity(client, 2, references_first=True)
                self.worker.write_text(original, newline="")
                self.parity(client, 1)

            # A different public return type still compiles at this call site.
            # Reject it even though there is no diagnostic to force a fallback.
            signature = changed.replace("value() -> i32 { return helper()", "value() -> bool { return helper() > 0")
            self.worker.write_text(signature, newline="")
            with self.session(arm, "miss") as client:
                self.parity(client, 2)

            arity = changed.replace("value()", "value(n: i32)").replace("return helper()", "return n + helper()")
            for text, code in ((arity, "E108"), (changed.replace("value()", "other()"), "E204")):
                with self.subTest(code=code):
                    self.worker.write_text(text, newline="")
                    expected = bench.fresh_answers(self.initialize, [self.entry], self.navigation)
                    with self.session(arm, "miss", errors=(code,)) as client:
                        bench.require_parity(client, self.navigation, expected, code)
        self.worker.write_text(original, newline="")
        with self.session("partial", "hit") as client:
            self.parity(client, 1)
        self.assertEqual(record.read_bytes(), seed)
