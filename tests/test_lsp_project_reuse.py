"""One resident main can donate only checked bundled results to another."""
import gc
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from weakref import ref

from crank_lang.frontend.modules import BUNDLED_CORE, in_bundled_folder
from crank_lang.tooling.lsp_index import IndexStore, OpeningStore
from crank_lang.tooling.lsp_server import Server


BYTES = BUNDLED_CORE / "bytes.crk"
MAIN = ('import "project:worker"\nimport "core:bytes"\n'
        'fn main() { print(bytes.inspect(view("hi")).bytes + worker.value()) }\n')
WORKER = 'pub fn value() -> usize { return 1 }\n'


class ProjectReuse(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.a, self.b = (root / name / "main.crk" for name in ("left", "right"))
        for path, number in ((self.a, "1"), (self.b, "2")):
            path.parent.mkdir()
            path.write_text(MAIN)
            path.with_name("worker.crk").write_text(WORKER.replace("1", number))
            path.with_name("crank.toml").write_text('[permissions]\nproject = ["output"]\n')
        self.server = Server(BytesIO(), stores=2)

    def send(self, path, method="didOpen", text=None, server=None):
        params = {"textDocument": {"uri": path.as_uri()}}
        if method == "didOpen":
            params["textDocument"]["text"] = path.read_text() if text is None else text
        elif method == "didChange":
            params["contentChanges"] = [{"text": text}]
        (server or self.server).handle({"method": "textDocument/" + method, "params": params})

    def query(self, server, path, name, method):
        return server.handle({"method": "textDocument/" + method, "params": {
            "textDocument": {"uri": path.as_uri()},
            "position": {"line": 2, "character": MAIN.splitlines()[2].index(name)}}})

    def compare(self, path):
        fresh = Server(BytesIO(), stores=0)
        for file, text in self.server.documents.items(): self.send(Path(file), text=text, server=fresh)
        self.assertEqual(self.server.published, fresh.published)
        for name in ("inspect", "value"):
            for method in ("references", "definition", "hover"):
                expected = self.query(fresh, path, name, method)
                self.assertTrue(expected)
                self.assertEqual(self.query(self.server, path, name, method), expected)

    def test_share_only_bundled_closure_and_keep_overlays_separate(self):
        for navigated in (False, True):
            with self.subTest(navigated=navigated):
                self.server = Server(BytesIO(), stores=2)
                self.send(self.a)
                if navigated: self.query(self.server, self.a, "inspect", "references")
                self.send(self.b)
                donor, current = [self.server.stores.held[str(file)][0] for file in (self.a, self.b)]
                self.assertEqual(current.rechecked, [str(self.b.with_name("worker.crk")), str(self.b)])
                self.assertIsNone(current.bundled_donor)
                self.assertNotIn(self.a, current.files)
                for path, module in current.modules.items():
                    if not in_bundled_folder(path): continue
                    self.assertIsNot(module, donor.modules[path])
                    self.assertIs(module.graph_version, donor.modules[path].graph_version)
                    self.assertNotIn(str(self.a), module.files)
                    if not navigated:
                        self.assertIsNot(current.opening_parts[path][1][0], donor.opening_parts[path][1][0])
                with patch.object(IndexStore, "_recheck", side_effect=AssertionError):
                    for method in ("references", "definition"):
                        self.assertTrue(self.query(self.server, self.b, "inspect", method))
                    self.assertFalse(self.server.analyses.unfinished(str(self.b)).whole)
                self.compare(self.b)
                self.compare(self.a)
                for text in ("// moved\n" + MAIN, MAIN):
                    self.send(self.b, "didChange", text)
                    if text == MAIN: self.compare(self.b)
                before = ref(donor)
                del donor
                self.send(self.a, "didClose")
                gc.collect()
                self.assertIsNone(before())
                self.assertEqual(set(self.server.stores.held), {str(self.b)})
                self.compare(self.b)

    def test_changed_bundled_source_invalidates_every_user(self):
        self.send(self.a)
        donor = self.server.stores.held[str(self.a)][0]
        changed = BUNDLED_CORE / "option.crk"
        overlay = {str(changed): "// moved\n" + donor.sources[changed]}
        current = OpeningStore(self.b, overlay, bundled_donor=donor)
        self.assertFalse(current.check_resident().diagnostics)
        self.assertIn(str(changed), current.rechecked)
        self.assertIn(str(BYTES), current.rechecked)
        self.assertNotEqual(current.sources[changed], donor.sources[changed])
        self.assertIsNot(current.modules[BYTES].graph_version, donor.modules[BYTES].graph_version)

    def test_changed_slot_requires_current_names(self):
        self.send(self.a)
        self.send(self.b, text=MAIN.replace('import "core:bytes"', 'import "core:bytes"\nimport "core:views"'))
        store = self.server.stores.held[str(self.b)][0]
        self.assertIn(str(BYTES), store.rechecked)

    def test_permission_mode_mismatch_does_not_share(self):
        self.a.with_name("crank.toml").write_text("")
        self.send(self.a)
        self.send(self.b)
        self.assertIn(str(BYTES), self.server.stores.held[str(self.b)][0].rechecked)
        self.compare(self.b)

    def test_second_project_enforces_its_own_policy(self):
        self.send(self.a)
        self.b.with_name("crank.toml").write_text('[permissions]\nproject = []\n')
        self.send(self.b)
        self.assertNotIn(str(self.b), self.server.stores.held)
        self.assertIn("E410", [d["code"] for group in self.server.published[str(self.b)].values() for d in group])
        self.assertFalse(any(self.server.published[str(self.a)].values()))

    def test_full_store_does_not_evict_the_first_entry(self):
        self.server = Server(BytesIO(), stores=1)
        self.send(self.a)
        self.send(self.b)
        self.assertEqual(list(self.server.stores.held), [str(self.a)])
        self.compare(self.b)
