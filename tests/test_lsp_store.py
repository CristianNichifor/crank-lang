"""The language server with stores says what it says without them, and never answers from an old text."""
import gc
import io
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from crank_lang.incremental.module_faults import FaultStore  # noqa: E402
from crank_lang.tooling import lsp_server  # noqa: E402
from crank_lang.tooling.lsp_server import Inbox, Server, read_message, run, uri_from_path  # noqa: E402
from crank_lang.tooling.lsp_index import ModuleAnalysis  # noqa: E402
from crank_lang.tooling.lsp_store import Later, NeedsWhole, Stores  # noqa: E402
from lsp_index_oracle import differences  # noqa: E402
from test_module_store import DEEP, MAIN, MIDDLE, PROJECT  # noqa: E402

FILES = {"deep": DEEP, "middle": MIDDLE, "main": MAIN}
POSITIONS = ("definition", "hover", "references", "documentHighlight", "prepareRename", "completion", "signatureHelp")


class Editor:
    """One client, whose steps name files and not places, so that they can be replayed on another server."""

    def __init__(self, folder, **options):
        self.folder, self.output, self.texts = folder, io.BytesIO(), {}
        for name, text in FILES.items(): self.path(name).write_text(text)
        self.path("late").unlink(missing_ok=True)
        (folder / "crank.toml").unlink(missing_ok=True)
        self.server = Server(self.output, **options)
        self.server.handle({"method": "initialize", "params": {"capabilities": {}, "rootUri": uri_from_path(folder)}})

    def path(self, name): return self.folder / f"{name}.crk"

    def send(self, event, name, **more):
        self.server.handle({"method": "textDocument/" + event, "params": {"textDocument": {"uri": uri_from_path(self.path(name))}, **more}})

    def sent(self):
        self.output.seek(0)
        found = list(iter(lambda: read_message(self.output), None))
        self.output.seek(0)
        self.output.truncate()
        return found

    def step(self, kind, name, text=None):
        if kind == "open":
            self.texts[name] = self.path(name).read_text() if text is None else text
            self.server.handle({"method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri_from_path(self.path(name)), "text": self.texts[name]}}})
        elif kind == "change":
            self.texts[name] = text
            self.send("didChange", name, contentChanges=[{"text": text}])
        elif kind == "save":
            self.path(name).write_text(self.texts[name])
            self.send("didSave", name)
        elif kind == "close":
            del self.texts[name]
            self.send("didClose", name)
        elif kind == "disk":
            new = not self.path(name).exists()
            self.path(name).write_text(text)
            self.server.handle({"method": "workspace/didChangeWatchedFiles", "params": {"changes": [{"uri": uri_from_path(self.path(name)), "type": 1 if new else 2}]}})
        elif kind == "config":
            (self.folder / "crank.toml").write_text(text)
            self.server.handle({"method": "workspace/didChangeWatchedFiles", "params": {"changes": [{"uri": uri_from_path(self.folder / "crank.toml"), "type": 1}]}})
        elif kind == "ask": return self.ask(*text)
        return self.sent()

    def ask(self, method, place, words):
        name, needle = place
        text = self.texts.get(name) or self.path(name).read_text()
        offset = max(text.find(needle), 0) + 1
        line = text.count("\n", 0, offset)
        position = {"line": line, "character": offset - (text.rfind("\n", 0, offset) + 1)}
        params = {"textDocument": {"uri": uri_from_path(self.path(name))}, "position": position, **words}
        if method in {"inlayHint", "codeAction"}: params["range"] = {"start": {"line": 0, "character": 0}, "end": {"line": 99, "character": 0}}
        try: return self.server.handle({"id": 1, "method": method if "/" in method else "textDocument/" + method, "params": params}), self.sent()
        except Exception as error: return repr(error), self.sent()


def questions(name):
    places = [(name, needle) for needle in ("choose", "pick", "Pair", "value", "note(", "return ", "fn ")]
    return [*((method, place, {}) for method in POSITIONS for place in places),
            *(("rename", place, {"newName": "renamed"}) for place in places[:4]),
            *((method, places[0], {}) for method in ("semanticTokens/full", "inlayHint", "documentSymbol", "foldingRange", "formatting")),
            ("workspace/symbol", places[0], {"query": "p"})]


class StoreTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()
        self.from_parts = 0  # states that were answered without the ordinary analysis

    def same(self, steps, **options):
        """Play steps on a server with stores and on one without, and compare all that they say."""
        with_stores, real, broken = Editor(self.folder, **options), Later._from_parts, []
        def from_parts(later):
            try: made = real(later)
            except NeedsWhole: raise
            except Exception as error:  # the server would hide it
                broken.append(repr(error))
                raise
            self.from_parts += isinstance(made, ModuleAnalysis)
            return made
        with patch.object(Later, "_from_parts", from_parts): found = [with_stores.step(*step) for step in steps]
        self.assertEqual(broken, [])
        without = Editor(self.folder, stores=0)
        for number, step in enumerate(steps):
            expected = without.step(*step)
            self.assertEqual(json.dumps(found[number]), json.dumps(expected), f"step {number}: {step} after {[step[:2] for step in steps[:number]]}")
        for held in ("analyses", "last_good"):
            old, new = getattr(without.server, held), getattr(with_stores.server, held)
            self.assertEqual(list(old), list(new))
            for entry in old:
                if isinstance(new[entry], ModuleAnalysis): self.assertEqual(differences(new[entry], old[entry]), [], (held, entry))
                else: self.assertEqual((new[entry].sources, new[entry].index.occurrences), (old[entry].sources, old[entry].index.occurrences), (held, entry))
        return with_stores.server

    def asked(self, *names): return [("ask", name, question) for name in names for question in questions(name)]

    def test_the_states_of_an_edit(self):
        private = MIDDLE + "fn helper(value: i32) -> i32 { return value }\n"
        moved = DEEP.replace("return x }", "let own = Key { x: x } let other = move own let more = move own return x }")
        steps = [("open", "middle"), ("open", "main"), ("change", "middle", private), *self.asked("middle", "main"),
                 ("change", "middle", private.replace("return value", "return missing")), *self.asked("middle"),
                 ("change", "middle", private.replace("helper", "assist")), ("change", "middle", private + "fn half( {"), *self.asked("middle", "main"),
                 ("change", "middle", MIDDLE.replace("-> i32", "-> i64")), ("change", "middle", MIDDLE), ("save", "middle"), *self.asked("main"),
                 ("open", "deep"), ("change", "deep", moved), ("save", "deep"), *self.asked("deep"), ("change", "deep", DEEP), ("close", "deep"),
                 ("disk", "deep", DEEP.replace("x: i32) -> i32", "x: i64) -> i64")), ("disk", "deep", DEEP), ("change", "main", MAIN + "import late.{later}\n"),
                 ("open", "late", "pub fn later() { }\n"), ("change", "late", "pub fn later() { print(1) }\n"), ("close", "late"), ("change", "main", MAIN),
                 ("config", "", "[permissions]\nproject = []\n"), ("change", "main", MAIN + "// x\n"), ("close", "middle"), *self.asked("main")]
        server = self.same(steps)
        self.assertEqual(list(server.stores.held), [str(self.folder / "main.crk")])

    def test_a_raw_pointer_that_an_imported_module_exports(self):
        raw = MIDDLE + "pub type Raw { at: MutPtr(u8) }\n"
        steps = [("open", "main"), ("open", "middle"), ("change", "middle", raw), ("save", "middle"), ("change", "main", MAIN + "// x\n"),
                 ("change", "middle", MIDDLE), ("save", "middle"), ("disk", "deep", DEEP + "pub fn raw(p: Ptr(u8)) { }\n"), ("change", "main", MAIN), ("disk", "deep", DEEP)]
        self.same(steps)

    def test_unsaved_removal_of_a_transitive_import_stays_in_the_store(self):
        entry, middle, leaf = (self.folder / f"{name}.crk" for name in ("main", "middle", "leaf"))
        entry.write_text("import middle.{answer}\nfn main() { print(answer()) }\n")
        imported = "import leaf.{number}\npub fn answer() -> i32 { return number() }\n"
        middle.write_text(imported)
        leaf.write_text("pub fn number() -> i32 { return 7 }\n")
        stores, buffers = Stores(1), {}
        _, original = stores.check(str(entry), buffers, make=True)

        buffers[str(middle)] = "pub fn answer() -> i32 { return 9 }\n"
        removed = stores.check(str(entry), buffers, make=True)
        self.assertIsNotNone(removed)
        found, store = removed
        self.assertIs(store, original)
        self.assertEqual(found.diagnostics, [])
        self.assertNotIn(leaf, store.modules)
        self.assertEqual(middle.read_text(), imported)

        del buffers[str(middle)]
        found, store = stores.check(str(entry), buffers, make=True)
        self.assertIs(store, original)
        self.assertEqual(found.diagnostics, [])
        self.assertIn(leaf, store.modules)

    def test_random_sessions(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                chance, opened, steps = random.Random(seed), [], []
                def variant(name):
                    text, edit = FILES[name], chance.choice(PROJECT[f"{name}.crk"])
                    text = text + edit if isinstance(edit, str) else text.replace(*edit)
                    return text[:chance.randrange(len(text))] if chance.random() < .15 else text.replace("\n", "\r\n") if chance.random() < .1 else text
                for _ in range(30):
                    name = chance.choice(list(FILES))
                    if name not in opened:
                        kind = chance.choice(("open", "open", "disk"))
                        steps.append((kind, name, variant(name)))
                        if kind == "open": opened.append(name)
                    else:
                        kind = chance.choice(("change",) * 6 + ("save", "close", "disk"))
                        steps.append((kind, name, variant(name)) if kind in {"change", "disk"} else (kind, name))
                        if kind == "close": opened.remove(name)
                    if opened and chance.random() < .5: steps += [("ask", "", question) for question in chance.sample(questions(chance.choice(opened)), 6)]
                self.same(steps, stores=chance.choice((1, 2, 4)))
        self.assertGreater(self.from_parts, 20)

    def test_a_closed_buffer_gives_way_to_a_file_of_the_same_bytes(self):
        text = MIDDLE.replace("\n", "\r\n")
        steps = [("open", "main"), ("open", "middle"), ("change", "middle", text), ("change", "main", MAIN + "// 1\n"),
                 ("save", "middle"), ("close", "middle"), *self.asked("main", "middle"), ("open", "middle"), ("change", "middle", text), *self.asked("middle")]
        real = Path.write_text
        with patch.object(Path, "write_text", lambda path, text: real(path, text, newline="")): self.same(steps)

    def test_an_edit_is_answered_before_the_analysis_is_made(self):
        editor = Editor(self.folder)
        for step in (("open", "middle"), ("open", "main"), ("change", "middle", MIDDLE + "// 1\n")): editor.step(*step)
        with patch.object(editor.server, "_analyse", side_effect=AssertionError("analysed")):
            self.assertEqual([message["params"]["diagnostics"] for message in editor.step("change", "middle", MIDDLE + "// 2\n")], [[], []])
        for entry in editor.server.analyses: self.assertIsNone(editor.server.analyses.unfinished(entry).made)
        editor.server.finish_analyses(lambda: False)
        for entry in editor.server.analyses: self.assertTrue(editor.server.analyses.unfinished(entry).made.sources[str(editor.path("middle"))].endswith("// 2\n"))

    def test_half_a_word_needs_no_ordinary_check(self):
        editor = Editor(self.folder)
        for step in (("open", "middle"), ("open", "main"), ("change", "middle", MIDDLE + "// 1\n")): editor.step(*step)
        with patch.object(Server, "_analyse", side_effect=AssertionError("asked")):
            self.assertEqual(sum(len(message["params"]["diagnostics"]) for message in editor.step("change", "middle", MIDDLE + "fn half( {")), 1)
        self.assertEqual(set(editor.server.stores.held), {str(editor.path("middle")), str(editor.path("main"))})

    def test_a_fault_of_ownership_stays_after_the_save_that_showed_it(self):
        moved = MAIN + "fn twice() -> mem.Error!void {\n    mut heap = system_allocator()\n    let own = try buffer.reserve(u8, mut heap, 4)\n    let other = move own\n    let more = move own\n}\n"
        editor = Editor(self.folder)
        for step in (("open", "main"), ("change", "main", MAIN + "// 1\n")): editor.step(*step)
        with patch.object(Server, "_analyse", side_effect=AssertionError("asked")):
            self.assertEqual(editor.step("change", "main", moved)[0]["params"]["diagnostics"], [])  # as without a store
            found = editor.step("save", "main")
        self.assertEqual([item["code"] for item in found[0]["params"]["diagnostics"]], ["E160"])
        editor.server.finish_analyses(lambda: False)
        self.assertEqual(editor.sent(), [])

    def test_half_a_word_leaves_the_answers_around_it(self):
        editor = Editor(self.folder)
        for step in (("open", "middle"), ("change", "middle", MIDDLE + "// 1\n")): editor.step(*step)
        places = [("middle", needle) for needle in ("choose", "pick(a", "p.b", "b: []u8")]
        def asked(): return [editor.ask(method, place, {})[0] for method in ("hover", "definition") for place in places]
        def lines(answers, by):
            """The answers with every place in middle.crk moved down by so many lines."""
            answers = json.loads(json.dumps(answers))
            for answer in answers:
                for item in answer if isinstance(answer, list) else [answer]:
                    if item.get("uri", "").endswith(("middle.crk", "None")) or "uri" not in item:
                        for end in ("start", "end"): item["range"][end]["line"] += by
            return answers
        sound = asked()
        self.assertTrue(all(sound))
        editor.step("change", "middle", "fn half( {\n" + MIDDLE + "// 1\n")
        found = asked()
        for answer in found[:len(places)]: self.assertNotIn("Inferred effects", answer["contents"]["value"])
        self.assertEqual([answer["range"] for answer in found[:len(places)]], [answer["range"] for answer in lines(sound[:len(places)], 1)])
        self.assertEqual(found[len(places):], lines(sound[len(places):], 1))
        editor.step("change", "middle", MIDDLE.replace("pick(a, b)", "pi(ck(a, b)") + "// 1\n")
        self.assertIsNone(editor.ask("hover", ("middle", "pi(ck"), {})[0])  # the name under edit

    def test_a_wrong_store_is_put_right_after_a_save(self):
        editor = Editor(self.folder)
        editor.step("open", "middle")
        real = Stores.check
        def blind(stores, entry, buffers, make, ownership, *, first_factory=None):
            found, store = real(stores, entry, {**buffers, entry: MIDDLE}, True, first_factory=first_factory)
            store.sources[Path(entry)] = buffers[entry]
            return found, store
        with patch.object(Stores, "check", blind):
            self.assertEqual(editor.step("change", "middle", MIDDLE + "fn broken() { missing() }\n")[0]["params"]["diagnostics"], [])
            self.assertEqual(editor.step("save", "middle")[0]["params"]["diagnostics"], [])
        editor.server.finish_analyses(lambda: False)
        self.assertIn("missing", editor.sent()[0]["params"]["diagnostics"][0]["message"])

    def test_a_store_that_is_wrong_about_permissions_is_put_right(self):
        """Nothing is lowered while the client types. A save or a hover over a function still finds what the store missed."""
        for asks in ("save", "hover"):
            editor = Editor(self.folder)
            editor.step("config", "", "[permissions]\nproject = []\n")
            for step in (("open", "main"), ("change", "main", MAIN + "// 1\n")): editor.step(*step)
            with self.subTest(asks), patch.object(FaultStore, "_enforce", lambda store, calls: None):
                with patch("crank_lang.ir.ir.lower", side_effect=AssertionError("lowered")):
                    self.assertEqual(editor.step("change", "main", MAIN + "// 2\n")[0]["params"]["diagnostics"], [])
                    editor.server.finish_analyses(lambda: False)
                self.assertEqual(editor.sent(), [])
                if asks == "save":
                    self.assertEqual(editor.step("save", "main")[0]["params"]["diagnostics"], [])
                    editor.server.finish_analyses(lambda: False)
                    sent = editor.sent()
                else: answer, sent = editor.ask("hover", ("main", "choose(a"), {})
                self.assertEqual([[item["code"] for item in message["params"]["diagnostics"]] for message in sent], [["E410"]])
                if asks == "hover": self.assertNotIn("Inferred effects", answer["contents"]["value"])  # as in a server without stores

    def test_stores_are_bounded(self):
        stores, buffers = Stores(2), {}
        for number in range(4): (self.folder / f"part{number}.crk").write_text("fn main() { }\n")
        def check(number, make=True): return stores.check(str(self.folder / f"part{number}.crk"), buffers, make) is not None
        def held(): return [Path(entry).stem for entry in stores.held]
        stores.refresh = 1
        self.assertEqual([check(0, make=False), check(0), check(1), check(2)], [False, True, True, False])  # one edit that reaches three entries
        self.assertEqual(held(), ["part0", "part1"])
        stores.refresh = 2
        self.assertEqual([check(1), check(3)], [True, True])
        self.assertEqual(held(), ["part1", "part3"])

    def session(self, messages, during=None):
        """Run a session whose idle analysis finds the messages of during, which arrive one per look."""
        output, inbox = io.BytesIO(), Inbox()
        server = Server(output)
        for message in messages: inbox.put(message)
        self.addCleanup(gc.enable)
        if during is not None: during(server, inbox)
        run(server, inbox)
        output.seek(0)
        return server, list(iter(lambda: read_message(output), None))

    def replace(self, *what):
        patched = patch.object(*what)
        patched.start()
        self.addCleanup(patched.stop)

    def message(self, event, text=None, **more):
        params = {"textDocument": {"uri": uri_from_path(self.folder / "main.crk"), "text": text}}
        if event == "didChange": params["contentChanges"] = [{"text": text}]
        return {"method": "textDocument/" + event, "params": params, **more}

    def test_an_edit_stops_the_idle_analysis_and_a_request_does_not(self):
        Editor(self.folder)
        real = Later._from_parts
        for arriving, made in ((self.message("didChange", MAIN + "// 2\n"), 0), (self.message("documentSymbol", id=5), 1)):
            with self.subTest(arriving["method"]):
                ended = []
                def during(server, inbox):
                    def finish(later):
                        if not ended:
                            ended.append(0)
                            inbox.put(arriving)
                            inbox.put(None)
                        found = real(later)
                        if later.sources[str(self.folder / "main.crk")].endswith("// 1\n"): ended[0] += 1
                        return found
                    self.replace(Later, "_from_parts", finish)
                self.session([self.message("didOpen", MAIN), self.message("didChange", MAIN + "// 1\n")], during)
                self.assertEqual(ended, [made])

    def test_a_cancelled_request_stops_its_analysis(self):
        Editor(self.folder)
        def during(server, inbox):
            server.finish_analyses = lambda enough: None
            real = Later._from_parts
            def finish(later):
                inbox.put({"method": "$/cancelRequest", "params": {"id": 5}})
                return real(later)
            self.replace(Later, "_from_parts", finish)
        server, sent = self.session([self.message("didOpen", MAIN), self.message("didChange", MAIN + "// 1\n"), self.message("documentSymbol", id=5), None], during)
        self.assertEqual(sent[-1]["error"]["code"], -32800)
        self.assertIsInstance(server.analyses.unfinished(str(self.folder / "main.crk")), Later)

    def test_a_session_collects_between_messages(self):
        Editor(self.folder)
        collected = []
        with patch.object(lsp_server.gc, "collect", lambda: collected.append(gc.isenabled())):
            self.session([self.message("didOpen", MAIN), *(step for number in range(12) for step in (
                self.message("didChange", MAIN + f"// {number}\n"), self.message("documentSymbol", id=number))), None])
        self.assertGreaterEqual(len(collected), 5)
        self.assertFalse(any(collected))
        self.assertTrue(gc.isenabled())


if __name__ == "__main__":
    unittest.main()
