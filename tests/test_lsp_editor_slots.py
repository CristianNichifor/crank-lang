"""Fresh editor controls for the offline bundled slot alignment experiment."""
from io import BytesIO
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.frontend.modules import BUNDLED_CORE, in_bundled_folder
from crank_lang.ir.stable_names import module_names
from crank_lang.tooling.lsp_index import OpeningStore
from crank_lang.tooling.lsp_server import Server
from tools.bench import editor_slots, editor_rotation, profile_lsp_slots


IMPORTS = ['import "project:worker"', 'import "core:bytes"']
BODY = 'fn main() { print(bytes.inspect(view("hi")).bytes + worker.value()) }'
WORKER = 'pub fn value() -> usize { return 7 }\n'
BYTES = BUNDLED_CORE / "bytes.crk"


class EditorSlots(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.first, self.second = (root / name / "main.crk" for name in ("left", "right"))
        for file, imports in ((self.first, IMPORTS), (self.second, IMPORTS[::-1])):
            file.parent.mkdir()
            file.with_name("crank.toml").write_text('[permissions]\nproject = ["output"]\n')
            file.write_text("\n".join([*imports, BODY, ""]))
            file.with_name("worker.crk").write_text(WORKER if file == self.first else "// second\n" + WORKER)
        self.worker = self.second.with_name("worker.crk")
        self.server = Server(BytesIO(), stores=2)

    def send(self, path, text=None):
        document = {"uri": path.as_uri()}
        if text is None:
            method, params = "didOpen", {"textDocument": dict(document, text=path.read_text())}
        else:
            method, params = "didChange", {"textDocument": document, "contentChanges": [{"text": text}]}
        self.server.handle({"method": "textDocument/" + method, "params": params})

    def fresh(self):
        server = Server(BytesIO(), stores=0)
        for file, text in self.server.documents.items():
            server.handle({"method": "textDocument/didOpen", "params": {
                "textDocument": {"uri": Path(file).as_uri(), "text": text}}})
        return server

    def compare(self, path, worker, line):
        fresh = self.fresh()
        text = self.server.documents[str(path)].splitlines()
        for symbol, target in (("inspect", BYTES), ("value", worker)):
            params = {"textDocument": {"uri": path.as_uri()}, "context": {"includeDeclaration": True},
                      "position": {"line": len(text) - 1, "character": text[-1].index(symbol)}}
            for method in ("definition", "references", "hover"):
                request = {"method": "textDocument/" + method, "params": params}
                expected = fresh.handle(request)
                self.assertTrue(expected)
                if method == "definition":
                    self.assertEqual(expected[0]["uri"], target.as_uri())
                    if symbol == "value": self.assertEqual(expected[0]["range"]["start"]["line"], line)
                self.assertEqual(self.server.handle(request), expected)
        self.assertEqual(self.server.published, fresh.published)

    def test_slot_pressure_close_and_reopen(self):
        root = self.first.parent.parent
        for name, template in zip(editor_rotation.PROJECTS, (self.first, self.second, self.first)):
            copytree(template.parent, root / name)
        snapshots = []
        with (editor_slots.installed() as events,
              patch.object(editor_rotation, "peak_rss_kib", return_value=100)):
            self.server = editor_rotation.observed_server(snapshots, events)(BytesIO())
            opens = []
            for action, name, live in editor_rotation.schedule():
                path = root / name / "main.crk"
                if action == "didOpen":
                    self.send(path)
                    opens.append(dict(project=name, open_ms=1, through_navigation_ms=2))
                else:
                    self.server.handle({"method": "textDocument/didClose", "params": {
                        "textDocument": {"uri": path.as_uri()}}})
                if len(live) == 3:
                    self.compare(path, path.with_name("worker.crk"), 0)
        self.assertEqual(len(events), 8)
        self.assertEqual(len(opens), 10)
        self.assertFalse(self.server.stores.held)
        row = dict(opens=opens, events=events, snapshots=snapshots, parity="passed",
                   peak_rss_kib=100, shutdown_rss_kib=98)

        def validate():
            editor_rotation.validate(row, root, "candidate", profile_lsp_slots.check_event)

        validate()
        with patch.dict(snapshots[-1], peak_rss_kib=99):
            validate()
        with patch.dict(row, peak_rss_kib=98), self.assertRaisesRegex(ValueError, "expected 100, observed 98"):
            validate()
        for key, bad in (("held", ["stale"]), ("events", 9), ("peak_rss_kib", 0), ("peak_rss_kib", True)):
            with patch.dict(snapshots[-1], {key: bad}), self.assertRaisesRegex(ValueError, "expected .*observed"):
                validate()
        with patch.dict(row, {"events": events[:-1]}), self.assertRaises(ValueError):
            validate()

    def test_alignment_preserves_positions_and_invalidates_changed_imports(self):
        with editor_slots.installed() as events:
            self.send(self.first)
            self.send(self.second)
            event, = [item for item in events if item["entry"] == str(self.second)]
            self.assertGreater(event["aligned"], 0)
            self.assertIn(str(BYTES), event["reused"])
            self.assertTrue(all(in_bundled_folder(Path(path)) for path in event["reused"]))
            self.compare(self.second, self.worker, 1)
            self.compare(self.first, self.first.with_name("worker.crk"), 0)

            self.worker.write_text("// moved\n\n" + WORKER)
            self.compare(self.second, self.worker, 2)
            other = self.worker.with_name("other.crk")
            other.write_text(WORKER)
            original = self.second.read_text()
            self.send(self.second, '// shifted\n' + original.replace('"project:worker"', '"project:other" as worker'))
            self.compare(self.second, other, 0)
            self.send(self.second, "// shifted\n" + original.replace("worker.value()", "worker.missing()"))
            self.assertEqual(self.server.published, self.fresh().published)
            fault, = self.server.published[str(self.second)][str(self.second)]
            self.assertEqual((fault["code"], fault["range"]["start"]["line"]), ("E204", 3))
            self.send(self.second, original)
            self.compare(self.second, self.worker, 2)
            self.compare(self.first, self.first.with_name("worker.crk"), 0)

    def test_changed_bundled_overlay_invalidates_users_before_alignment(self):
        changed = BUNDLED_CORE / "option.crk"
        self.send(self.first)
        donor = self.server.stores.held[str(self.first)][0]
        original = donor.sources[changed]
        overlay = {str(changed): "// moved\n" + original}
        with editor_slots.installed() as events:
            current = OpeningStore(self.second, overlay, bundled_donor=donor)
            current.ownership = False
            self.assertFalse(current.check_resident().diagnostics)
        event, = events
        self.assertGreater(event["aligned"], 0)
        self.assertTrue(event["reused"])  # Independent bundled dependency remains eligible.
        for file in (changed, BYTES):
            self.assertNotIn(str(file), event["reused"])
            self.assertIn(str(file), current.rechecked)
            self.assertIsNot(current.modules[file].graph_version, donor.modules[file].graph_version)
        self.assertEqual(current.sources[changed], overlay[str(changed)])
        self.assertEqual(donor.sources[changed], original)

    def test_receiver_faults_use_its_own_policy_and_locations(self):
        with editor_slots.installed():
            self.send(self.first)
            self.second.with_name("crank.toml").write_text('[permissions]\nproject = []\n')
            self.send(self.second)
            self.assertEqual(self.server.published, self.fresh().published)
            self.assertFalse(any(self.server.published[str(self.first)].values()))
            diagnostics = self.server.published[str(self.second)][str(self.second)]
            self.assertEqual([d["code"] for d in diagnostics], ["E410"])

    def receive(self, donor, *, align=True):
        with editor_slots.installed(align=align) as events:
            current = OpeningStore(self.second, {}, bundled_donor=donor)
            current.ownership = False
            self.assertFalse(current.check_resident().diagnostics)
        event, = events
        self.assertEqual(current.files[0], self.second)
        self.assertEqual(current.numbers, {path: slot for slot, path in enumerate(current.files)})
        self.assertEqual(current.names(), module_names(tuple(current.files), current.entry, current.imports))
        return current, event

    def test_control_and_changed_name_fallback_leave_the_file_table_alone(self):
        original = OpeningStore._borrow_bundled
        self.send(self.first)
        donor = self.server.stores.held[str(self.first)][0]
        before = donor.files.copy(), donor.numbers.copy(), donor.names()
        control, base = self.receive(donor, align=False)
        self.assertEqual(base["aligned"], 0)
        self.assertNotIn(str(BYTES), base["reused"])
        candidate, event = self.receive(donor)
        self.assertGreater(event["aligned"], 0)
        self.assertEqual(set(candidate.files), set(control.files))
        self.assertEqual(candidate.numbers[BYTES], donor.numbers[BYTES])
        names = editor_slots.module_names

        def collision(files, entry, imports):
            result = names(files, entry, imports)
            return (*result[:-1], result[-1] + "~2")

        with patch.object(editor_slots, "module_names", collision):
            fallback, rejected = self.receive(donor)
        self.assertEqual(fallback.files, control.files)
        self.assertEqual(rejected, base)
        self.assertEqual((donor.files, donor.numbers, donor.names()), before)
        self.assertIs(OpeningStore._borrow_bundled, original)

    def test_receiver_never_pads_with_donor_only_modules(self):
        # Discovery follows these extra direct imports before reaching bytes.
        extra = []
        for i in range(7):
            self.first.with_name(f"extra{i}.crk").write_text(WORKER)
            extra.append(f'import "project:extra{i}"')
        self.first.write_text("\n".join([*IMPORTS, *extra, BODY, ""]))
        self.send(self.first)
        donor = self.server.stores.held[str(self.first)][0]
        current, event = self.receive(donor)
        self.assertGreaterEqual(donor.numbers[BYTES], len(current.files))
        self.assertNotIn(str(BYTES), event["reused"])
        self.assertFalse(any(path.name.startswith("extra") for path in current.files))
