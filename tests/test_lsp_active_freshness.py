"""Semantic requests see changed dependencies without client watcher support."""
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from crank_lang.frontend.lockfile import lock_command
from crank_lang.frontend.target_files import ASKED
from crank_lang.tooling.lsp_server import Server


class ActiveFreshness(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.main = root / "main.crk"
        self.worker = root / "worker.crk"
        self.config = root / "crank.toml"
        self.config.write_text("")
        self.main.write_text('import "core:bytes"\nimport "project:worker"\nfn main() { print(worker.value()) }\n')
        self.original = b"pub fn value() -> i32 { return 7 }\n"
        self.worker.write_bytes(self.original)
        self.server = Server(BytesIO(), stores=2)

    @staticmethod
    def notify(server, file, text=None, method="didOpen"):
        doc = {"uri": file.as_uri()}
        if method == "didOpen": doc["text"] = file.read_text() if text is None else text
        params = {"textDocument": doc}
        if method == "didChange": params["contentChanges"] = [{"text": text}]
        server.handle({"method": "textDocument/" + method, "params": params})

    def query(self, server):
        return server.handle({"method": "textDocument/definition", "params": {
            "textDocument": {"uri": self.main.as_uri()}, "position": {"line": 2, "character": 26}}})

    def compare(self, line):
        current = self.query(self.server)
        fresh = Server(BytesIO(), stores=0)
        fresh.documents.update(self.server.documents)
        # Ask the ordinary compiler directly, independent of input tracking.
        ordinary = fresh.analyse(str(self.main))
        expected = fresh.definition({"textDocument": {"uri": self.main.as_uri()},
                                     "position": {"line": 2, "character": 26}})
        self.assertEqual(current, expected)
        self.assertEqual([d["code"] for group in self.server.published[str(self.main)].values() for d in group],
                         [d.code for group in ordinary.grouped.values() for d in group])
        if line is None: self.assertIsNone(current)
        else: self.assertEqual(current[0]["range"]["start"]["line"], line)
        return current

    def test_open_uses_the_compilers_source_read_then_checks_fresh_bytes(self):
        for limit in (0, 2):
            for newline in (b"\n", b"\r\n"):
                with self.subTest(stores=limit, newline=newline):
                    self.server = Server(BytesIO(), stores=limit)
                    self.worker.write_bytes(self.original.replace(b"\n", newline))
                    reads, original = [], Path.read_bytes

                    def read(file):
                        if file == self.worker: reads.append(file)
                        return original(file)

                    with patch.object(Path, "read_bytes", read):
                        self.notify(self.server, self.main)
                        self.assertEqual(reads, [self.worker])
                        reads.clear()
                        with patch.object(self.server, "_refresh_entries", side_effect=AssertionError):
                            self.assertTrue(self.query(self.server))
                        self.assertEqual(reads, [self.worker])
                    self.worker.write_bytes(b"\n" + self.original)
                    self.compare(1)

    def test_disk_change_after_compiler_read_invalidates_the_first_query(self):
        for limit in (0, 2):
            with self.subTest(stores=limit):
                self.server = Server(BytesIO(), stores=limit)
                self.worker.write_bytes(self.original)
                original = Path.read_bytes

                def read(file):
                    data = original(file)
                    if file == self.worker: file.write_bytes(b"\n" + self.original)
                    return data

                with patch.object(Path, "read_bytes", read):
                    self.notify(self.server, self.main)
                self.assertEqual(self.server.analyses.unfinished(str(self.main)).sources[str(self.worker)],
                                 self.original.decode())
                self.compare(1)

    def test_selective_import_keeps_original_non_ascii_bytes_during_edit(self):
        self.server = Server(BytesIO(), stores=0)
        self.main.write_text("import worker.{value}\n\nfn main() { print(       value()) }\n")
        source = self.original + "// é\n".encode()
        self.worker.write_bytes(source)
        reads, original = [], Path.read_bytes

        def read(file):
            data = original(file)
            if file == self.worker:
                reads.append(file)
                if len(reads) == 1: file.write_bytes(b"\n" + source)
            return data

        with patch.object(Path, "read_bytes", read):
            self.notify(self.server, self.main)
        self.assertEqual(reads, [self.worker])
        self.compare(1)

    def test_conflicting_target_removed_before_publication_is_rechecked(self):
        self.server = Server(BytesIO(), stores=0)
        variant = self.worker.with_suffix(".native.crk")
        variant.write_bytes(self.original)
        remember = self.server._remember_diagnostics

        def remove(*args, **kwargs):
            result = remember(*args, **kwargs)
            variant.unlink()
            return result

        with patch.object(self.server, "_remember_diagnostics", side_effect=remove):
            self.notify(self.server, self.main)
        self.assertEqual([d["code"] for group in self.server.published[str(self.main)].values()
                          for d in group], ["E298"])
        self.compare(0)

    def test_invalid_utf8_import_recovers_after_disk_repair(self):
        for limit in (0, 2):
            with self.subTest(stores=limit):
                self.server = Server(BytesIO(), stores=limit)
                self.worker.write_bytes(b"\xff")
                self.notify(self.server, self.main)
                self.assertTrue(any("UTF-8" in d["message"]
                                    for group in self.server.published[str(self.main)].values()
                                    for d in group))
                self.worker.write_bytes(self.original)
                self.compare(0)

    def test_query_shares_one_config_read_across_sibling_folders(self):
        other = self.main.parent / "other" / "entry.crk"
        other.parent.mkdir()
        other.write_text("fn other() {}\n")
        for file in (self.main, other): self.notify(self.server, file)
        reads, original = [], Path.read_bytes

        def read(file):
            if file == self.config: reads.append(file)
            return original(file)

        with patch.object(Path, "read_bytes", read):
            self.assertTrue(self.query(self.server))
        self.assertEqual(reads, [self.config])

    def test_disk_changes_repair_and_target_siblings_keep_unrelated_entry(self):
        other = self.main.with_name("other.crk")
        other.write_text("fn other() {}\n")
        for limit in (2, 0):
            with self.subTest(stores=limit):
                self.server = Server(BytesIO(), stores=limit)
                self.worker.write_bytes(b"\n" + self.original)
                self.notify(self.server, self.main)
                self.assertEqual(bool(self.server.stores.held), bool(limit))
                self.notify(self.server, other)
                unrelated = self.server.analyses.unfinished(str(other))
                stamp = self.worker.stat()
                self.worker.write_bytes(self.original + b"\n")
                os.utime(self.worker, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.compare(0)
                self.worker.unlink()
                self.compare(None)
                self.worker.write_bytes(b"\n\n" + self.original)
                self.compare(2)
                variant = self.worker.with_suffix(".native.crk")
                variant.write_bytes(self.original)
                self.compare(None)
                variant.unlink()
                self.compare(2)
                self.assertIs(self.server.analyses.unfinished(str(other)), unrelated)

    def test_buffered_target_sibling_still_tracks_disk_presence(self):
        variant = self.worker.with_suffix(".native.crk")
        self.notify(self.server, self.main)
        self.notify(self.server, variant, self.original.decode())
        self.compare(0)
        variant.write_bytes(self.original)
        self.compare(None)
        variant.write_bytes(b"pub fn broken(\n")
        with patch.object(self.server, "_refresh_entries", side_effect=AssertionError):
            self.compare(None)
        variant.unlink()
        self.compare(0)

    def test_overlay_wins_until_close_and_failure_restores_probe(self):
        self.notify(self.server, self.main)
        self.notify(self.server, self.worker, "\n" + self.original.decode())
        self.worker.write_bytes(b"pub fn broken(\n")
        self.compare(1)
        self.notify(self.server, self.worker, "\n\n" + self.original.decode(), "didChange")
        self.compare(2)
        self.notify(self.server, self.worker, method="didClose")
        self.compare(None)
        self.worker.write_bytes(self.original)
        self.compare(0)
        self.notify(self.server, self.main, method="didClose")
        self.assertFalse(self.server.entry_inputs)
        old = ASKED[0]
        with patch.object(self.server, "analyse", side_effect=RuntimeError("stop")):
            self.server.initial_store = False
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.notify(self.server, self.main)
        self.assertIs(ASKED[0], old)
        self.assertFalse(self.server.entry_inputs)

    def test_linked_inputs_are_never_opened_by_the_editor_probe(self):
        from crank_lang.frontend.c_inputs import _LIMIT, _FILES_LIMIT
        from crank_lang.tooling.lsp_freshness import _state

        for name, limit in (("c-inputs.toml", _LIMIT), ("lib.a", _FILES_LIMIT), ("lib.o", _FILES_LIMIT)):
            file = self.main.with_name(name)
            with self.subTest(name=name), patch.object(Path, "read_bytes", side_effect=AssertionError):
                file.write_bytes(b"small")
                before = _state(file, {})
                info = file.stat()
                oversized = Mock(st_size=limit + 1, st_mode=info.st_mode, st_ino=info.st_ino,
                                 st_dev=info.st_dev, st_mtime_ns=info.st_mtime_ns, st_ctime_ns=info.st_ctime_ns)
                with patch.object(Path, "stat", return_value=oversized):
                    self.assertNotEqual(before, _state(file, {}))
                file.unlink()
                self.assertNotEqual(before, _state(file, {}))

    def test_direct_manifest_remap_lock_and_newline_sensitive_repair(self):
        for name in ("left", "right"):
            root = self.main.parent / name
            root.mkdir()
            (root / self.worker.name).write_bytes(self.original)
        self.main.write_text(self.main.read_text().replace("project:", "lib:"))
        self.config.write_text('[collections]\nlib = "left"\n')
        self.assertEqual(lock_command(self.main, out=lambda _: None), 0)
        self.notify(self.server, self.main)
        self.config.write_text('[collections]\nlib = "right"\n')
        target = self.main.parent / "right" / self.worker.name
        self.assertEqual(self.compare(0)[0]["uri"], target.as_uri())
        target.write_bytes(self.original.replace(b"\n", b"\r\n"))
        self.compare(None)
        target.write_bytes(self.original)
        self.compare(0)
        lock = self.config.with_suffix(".lock")
        saved = lock.read_bytes()
        lock.write_text("broken")
        self.compare(None)
        lock.write_bytes(saved)
        self.compare(0)
        self.config.write_text("[bad")
        self.compare(None)
        self.config.write_text('[collections]\nlib = "left"\n')
        self.assertEqual(self.compare(0)[0]["uri"], (self.main.parent / "left" / self.worker.name).as_uri())
