"""Repeated module requests always read the file, but decode only changed bytes."""
from hashlib import sha256
from io import TextIOWrapper
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.frontend import modules
from crank_lang.frontend.modules import BUNDLED_CORE
from crank_lang.incremental import module_store
from crank_lang.incremental.module_store import ModuleStore, WholeProgram


class TemporarySource(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.store = ModuleStore(self.entry)


class SourceIdentityTests(TemporarySource):
    def read(self, raw, expected, hashes, *, encoding="utf-8"):
        self.entry.write_bytes(raw)
        def decode(stream):
            return TextIOWrapper(stream, encoding=encoding)
        with (mock.patch.object(module_store, "TextIOWrapper", decode),
              mock.patch.object(module_store, "sha256", wraps=sha256) as digest):
            record = self.store.read_file(self.entry)
        self.assertEqual(digest.call_count, hashes)
        self.assertEqual(record[:3], (sha256(raw).hexdigest(), expected, sha256(expected.encode()).hexdigest()))
        self.store.held[self.entry] = record
        return record

    def test_whole_program_prefilter_preserves_boundaries_comments_and_whitespace(self):
        with mock.patch.object(module_store, "_WHOLE", wraps=module_store._WHOLE) as pattern:
            self.entry.write_text("fn main() {}\n")
            self.store.check_modules()
            pattern.search.assert_not_called()
        for spelling in ("own fn", "own\tfn", "own\nfn", "own\u2003fn", "closure_in"):
            with self.subTest(spelling=spelling):
                self.entry.write_text(f"// ignored closure_in\nfn main() {{ {spelling} }}\n")
                with self.assertRaises(WholeProgram) as found:
                    self.store.check_modules()
                self.assertEqual(str(found.exception), spelling)
        self.entry.write_text("// own fn and closure_in\nfn owner() {}\nfn closure_inside() {}\nfn main() {}\n")
        self.store.check_modules()

    def test_digest_work_for_utf8_and_translated_sources(self):
        for text in ("", "one line", "π\n", "日本\n語\n"):
            with self.subTest(text=text):
                record = self.read(text.encode(), text, 1)
                self.assertIs(record[0], record[2])
        self.read(b"one\r\ntwo\nthree\r", "one\ntwo\nthree\n", 2)
        self.read(b"\xe9", "é", 2, encoding="latin-1")
        self.read(b"\xef\xbb\xbfhello", "hello", 2, encoding="utf-8-sig")

    def test_line_ending_edits_preserve_text_and_change_raw_pins(self):
        text = "error_name\nsecond\n"
        previous = self.read(text.encode(), text, 1)
        self.assertIn("error_name", previous[3])
        for raw in (b"error_name\r\nsecond\r\n", b"error_name\rsecond\n", text.encode()):
            record = self.read(raw, text, 1)
            self.assertNotEqual(previous[0], record[0])
            for i in (1, 2, 3): self.assertIs(previous[i], record[i])
            previous = record
        self.assertIs(previous, self.read(text.encode(), text, 1))

    def test_unreadable_replacement_does_not_replace_the_last_source(self):
        record = self.read(b"input", "input", 1)
        self.entry.write_bytes(b"\xff")
        with mock.patch.object(module_store, "TextIOWrapper", lambda stream: TextIOWrapper(stream, encoding="utf-8")):
            with self.assertRaisesRegex(WholeProgram, "source unreadable"):
                self.store._text(self.entry)
        self.assertIs(self.store.held[self.entry], record)

    def test_one_collection_resolution_per_request_including_manifest_remaps(self):
        from crank_lang.frontend.lockfile import lock_command

        manifest = self.root / "crank.toml"
        self.entry.write_text('import "plan:work"\nfn main() { work.act() }\n')
        for folder in ("plan", "replacement"):
            directory = self.root / folder
            directory.mkdir()
            leaf = directory / "work.crk"
            leaf.write_text("pub fn act() {}\n")
            manifest.write_text(f'[collections]\nplan = "{folder}"\n[permissions]\nproject = []\nplan = []\n')
            self.assertEqual(lock_command(self.root, out=lambda line: None), 0)
            for cold in (True, False):
                with (mock.patch.object(modules, "_checked_collection_table", wraps=modules._checked_collection_table) as resolve,
                      mock.patch.object(self.store, "read_file", wraps=self.store.read_file) as read):
                    found = self.store.check_modules()
                self.assertEqual(resolve.call_count, 1)
                self.assertEqual(read.call_args_list, [mock.call(self.entry), mock.call(leaf)])
                self.assertEqual(found.modules, [str(leaf), str(self.entry)] if cold else [])
                self.assertEqual(self.store.named["plan"], directory)
                self.assertIsNotNone(self.store.lock_sha256)

    def test_private_edits_reuse_import_owners_but_not_changed_edges_or_roots(self):
        manifest = self.root / "crank.toml"
        for folder in ("one", "two"): (self.root / folder).mkdir()
        for name in ("left", "right"):
            (self.root / f"{name}.crk").write_text("pub fn act() {}\n")

        def request(name, folder, count):
            manifest.write_text(f'[collections]\nlib = "{folder}"\n[permissions]\nproject = []\nlib = []\n')
            self.entry.write_text(f"import {name}.{{act}}\nfn main() {{ act() }}\n")
            self.store.check_modules()
            self.assertEqual(owners.call_count, count)

        with mock.patch.object(module_store, "module_owners", wraps=module_store.module_owners) as owners:
            request("left", "one", 1)
            (self.root / "left.crk").write_text("pub fn act() { hidden() }\nfn hidden() {}\n")
            request("left", "one", 1)
            self.assertEqual(self.store.rechecked, [str(self.root / "left.crk")])
            request("right", "one", 2)
            request("right", "two", 3)
            request("left", "two", 4)

    def test_manifest_changes_the_entry_owner_without_rechecking_the_graph(self):
        from tests.test_module_store import shown, whole

        (self.root / "other").mkdir()
        (self.root / "lib").mkdir()
        entry = self.root / "lib/main.crk"
        entry.write_text("fn main() { print(1) }\n")
        store = ModuleStore(entry)
        for step, (folder, codes) in enumerate((("other", []), ("lib", ["E410"]), ("other", []))):
            (self.root / "crank.toml").write_text(
                f'[collections]\nlib = "{folder}"\n[permissions]\nproject = ["output"]\nlib = []\n')
            found = store.check()
            self.assertEqual(found.modules, [str(entry)] if step == 0 else [])
            self.assertEqual([d.code for d in found.diagnostics], codes)
            self.assertEqual(shown(found.diagnostics), whole(entry))

    def test_library_uses_reuse_the_graph_but_recheck_the_manifest_and_pins(self):
        from crank_lang.frontend.lockfile import lock_command
        from tests.test_module_store import shown, whole

        manifest = self.root / "crank.toml"
        settings = '[collections]\nplan = "plan"\n[permissions]\nproject = ["output"]\nplan = ["output"]\n'
        manifest.write_text(settings)
        plan = self.root / "plan"
        plan.mkdir()
        leaf = plan / "work.crk"
        leaf.write_text("pub fn act() { print(1) }\n")
        self.entry.write_text('import "plan:work"\nfn main() { work.act() }\n')

        def lock():
            self.assertEqual(lock_command(self.root, out=lambda line: None), 0)

        def check(codes, joins):
            found = self.store.check()
            self.assertEqual([d.code for d in found.diagnostics], codes)
            self.assertEqual(shown(found.diagnostics), whole(self.entry))
            self.assertEqual(join.call_count, joins)

        lock()
        with mock.patch.object(module_store, "join_library_uses", wraps=module_store.join_library_uses) as join:
            check([], 1)
            check([], 1)
            manifest.write_text(settings.replace('["output"]', '[]'))
            check(["E410"], 1)
            manifest.write_text(settings)
            check([], 1)
            leaf.write_text("pub fn act() {}\n")
            check(["E802"], 1)
            lock()
            check([], 2)
            manifest.write_text(settings.replace('["output"]', '[]'))
            check([], 2)
            leaf.write_text("pub fn act() { print(2) }\n")
            lock()
            check(["E410"], 3)

    def test_unchanged_branches_skip_transitive_interface_lookups(self):
        reads = []

        class Counted(dict):
            def __getitem__(self, path):
                reads.append(path.stem)
                return super().__getitem__(path)

        leaf = self.root / "leaf.crk"
        middle = self.root / "middle.crk"
        leaf.write_text("pub fn value() -> i32 { return 1 }\n")
        middle.write_text("import leaf.{value}\npub fn answer() -> i32 { return value() }\n")
        main = "import middle.{answer}\nfn main() { print(answer()) }\n"
        self.entry.write_text(main)
        self.store.check_modules()
        for module in self.store.modules.values(): module.used = Counted(module.used)
        self.assertEqual(self.store.check_modules().modules, [])
        self.entry.write_text(main + "// private edit\n")
        self.assertEqual(self.store.check_modules().modules, [str(self.entry)])
        self.assertEqual(reads, [])

        # A leaf replacement must reach main even though middle remains valid.
        entry = self.store.modules[self.entry]
        leaf.write_text("pub fn value() -> i32 { return 2 }\n")
        self.assertEqual(self.store.check_modules().modules, [str(leaf)])
        self.assertIs(entry.used[leaf], self.store.modules[leaf])
        reads.clear()
        self.assertEqual(self.store.check_modules().modules, [])
        self.assertEqual(reads, [])

        leaf.write_text("pub fn value() -> i64 { return 2 }\n")
        self.assertEqual([d.code for d in self.store.check().diagnostics], ["E103"])
        leaf.write_text("pub fn value() -> i32 { return 3 }\n")
        self.store.check_modules()
        self.assertIs(self.store.modules[self.entry].used[leaf], self.store.modules[leaf])

    def test_implicit_and_explicit_imports_share_resolution_only_within_a_check(self):
        # The implicit Host module also imports base:mem.
        self.entry.write_text('import "base:mem"\nfn main(host: Host) {}\n')
        for _ in range(2):
            with mock.patch.object(modules, "select_file", wraps=modules.select_file) as select:
                self.store.check_modules()
            self.assertEqual(sum(call.args[0] == BUNDLED_CORE / "mem.crk" for call in select.call_args_list), 1)
            self.assertEqual(sum(name == "base:mem" for _, name, _, _ in self.store.imports), 2)

    def test_repeated_selective_imports_keep_both_sites_and_reprobe_after_edits(self):
        leaf = self.root / "leaf.crk"
        leaf.write_text("pub fn a() {}\npub fn b() {}\n")
        self.entry.write_text("import leaf.{a}\nimport leaf.{b}\nfn main() { a() b() }\n")

        def check():
            with mock.patch.object(self.store, "_file", wraps=self.store._file) as resolve:
                self.store.check_modules()
            self.assertEqual(resolve.call_args_list.count(mock.call(leaf)), 1)
            self.assertEqual([token.line for _, name, _, token in self.store.imports if name == "leaf"], [1, 2])

        check()
        check()
        variant = self.root / "leaf.native.crk"
        variant.write_text(leaf.read_text())
        self.assertEqual([d.code for d in self.store.check().diagnostics], ["E298"])
        variant.unlink()
        check()

    def test_implicit_import_diamond_uses_one_loader_per_walk(self):
        names = {name: BUNDLED_CORE / (name + ".crk") for name in ("host", "a", "b", "shared")}
        graph = {"host": ("a", "b"), "a": ("shared",), "b": ("shared",), "shared": ()}
        visits = []
        def read(path, loader):
            self.assertEqual(loader._entry, self.entry)
            visits.append((path.stem, loader))
            self.store.texts[path] = "read"
            return [names[name] for name in graph[path.stem]]
        with mock.patch.object(self.store, "_read", read):
            for _ in range(2):
                self.store.texts = {}
                self.store._read_unnamed(names["host"])
        self.assertEqual([name for name, _ in visits], ["host", "a", "shared", "b"] * 2)
        for group in (visits[:4], visits[4:]):
            self.assertTrue(all(loader is group[0][1] for _, loader in group))
        self.assertIsNot(visits[0][1], visits[4][1])

    def test_a_late_dependency_is_read_each_round_and_decoded_only_after_an_edit(self):
        # Use the store's discovery and pruning. Stub just the load and
        # check steps that normally discover the second file via a builtin.
        store = self.store
        late = self.root / "late.crk"
        late.write_bytes(b"first")
        self.entry.write_bytes(b"entry")

        def read(path, loader):
            store._text(path)
            return ()

        def check(path):
            store._text(late)

        with (mock.patch.object(store, "_read", read),
              mock.patch.object(store, "module", check),
              mock.patch.object(store, "finished", return_value=None),
              mock.patch.object(module_store, "TextIOWrapper", wraps=TextIOWrapper) as decode):
            store.check_modules()
            self.assertEqual(decode.call_count, 2)
            original = store.held[late]
            store.check_modules()
            self.assertEqual(decode.call_count, 2)
            self.assertIs(store.held[late], original)
            late.write_bytes(b"other")
            store.check_modules()
            self.assertEqual(decode.call_count, 3)
            self.assertEqual(store.sources[late], "other")
            late.unlink()
            with self.assertRaisesRegex(WholeProgram, "source unreadable"):
                store.check_modules()
            self.assertNotIn(late, store.held)
            late.write_bytes(b"first")
            store.check_modules()
            self.assertEqual(decode.call_count, 4)
            self.assertEqual(store.held[late], original)
            self.assertIsNot(store.held[late], original)


class PreludeTests(TemporarySource):
    def test_resident_prelude_survives_private_edit_then_leaves_with_last_use(self):
        host = (BUNDLED_CORE / "host.crk").resolve()
        self.entry.write_text("fn main(host: Host) { print(1) }\n")
        store = self.store
        store.check_resident()
        first = store.held[host]
        self.entry.write_text("fn main(host: Host) { print(2) }\n")
        store.check_resident()
        self.assertIs(store.held[host], first)
        self.assertEqual(store.held, self.fresh())
        self.entry.write_text("fn main() { print(2) }\n")
        store.check_resident()
        self.assertNotIn(host, store.held)
        self.assertEqual(store.held, self.fresh())

    def fresh(self):
        store = ModuleStore(self.entry)
        store.check_resident()
        return store.held
