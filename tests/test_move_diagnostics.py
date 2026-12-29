"""The original move site as a related location of E160, in text, JSON and the language server."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.tooling.lsp_server import Server, uri_from_path

CONSUME = 'import "base:mem"\n\nfn consume(data: Buffer(u8)) {}\n'

BOTH_BRANCHES = CONSUME + """fn pick(flag: bool) -> mem.Error!usize {
    mut heap = system_allocator()
    let data = try buffer(u8, mut heap, 3)
    if flag {
        consume(move data)
    } else {
        consume(move data)
    }
    return data.len
}
fn main() { }
"""

ELSE_ONLY = CONSUME + """fn pick(flag: bool) -> mem.Error!void {
    mut heap = system_allocator()
    let data = try buffer(u8, mut heap, 3)
    if flag {
        print(1)
    } else {
        consume(move data)
    }
    consume(move data)
    return
}
fn main() { }
"""

REBOUND = CONSUME + """fn main() -> mem.Error!void {
    mut heap = system_allocator()
    if true {
        let data = try buffer(u8, mut heap, 3)
        consume(move data)
    }
    let data = try buffer(u8, mut heap, 3)
    let kept = move data
    let again = move data
    return
}
"""

DEFERRED = """import "core:host" as core_host
import "core:fs"
fn main(host: core_host.Host) -> fs.Error!void {
    mut file = try fs.open_path(host.anywhere, view("x"))
    with IO = stdio(host) {
        defer fs.discard(move file)
    }
    try fs.close(move file)
    return
}
"""

STORE = CONSUME + """
pub fn drain(heap: mut Allocator) -> mem.Error!usize {
    let data = try buffer(u8, mut heap, 3)
    consume(move data)
    return data.len
}
"""

MAIN = """import "base:mem"
import store.{drain}

fn main() -> mem.Error!void {
    mut heap = system_allocator()
    print(try drain(mut heap))
    return
}
"""


def check(path):
    result = subprocess.run([sys.executable, "crank.py", "check", str(path), "--json"],
                            cwd=ROOT, capture_output=True, text=True)
    return result.returncode, json.loads(result.stdout)


class MoveDiagnostics(unittest.TestCase):
    def rejected(self, path, primary, moves, *, file=None):
        """The single E160 at the token primary, with one note for each token of moves.

        A token is (line, text); it is found on its line of the file the diagnostic is in.
        """
        file = Path(file or path)
        source = file.read_text()
        lines = source.splitlines(keepends=True)

        def place(token, occurrence=0):
            line, text = token
            column = -1
            for _ in range(occurrence + 1):
                column = lines[line - 1].index(text, column + 1)
            start = sum(len(before) for before in lines[:line - 1]) + column
            return {"line": line, "column": column + 1, "start": start, "end": start + len(text)}

        code, data = check(path)
        self.assertNotEqual(code, 0)
        self.assertFalse(data["ok"])
        issue, = data["issues"]
        text, = data["diagnostics"]
        self.assertEqual(issue["code"], "E160")
        located = {key: issue[key] for key in ("line", "column", "start", "end")}
        self.assertEqual(located, place(primary[:2], *primary[2:]))
        shown = text.splitlines()
        # The primary error stays first, with its own excerpt, and every note follows it.
        self.assertEqual(shown[0], f"{file.resolve()}:{issue['line']}:{issue['column']}: error[E160]: {issue['message']}")
        self.assertEqual(shown[1], "  " + lines[issue["line"] - 1].rstrip("\n"))
        notes = issue.get("notes", [])
        self.assertEqual(len(notes), len(moves))
        for index, (note, move) in enumerate(zip(notes, moves)):
            self.assertEqual(Path(note["file"]).resolve(), file.resolve())
            self.assertEqual({key: note[key] for key in ("line", "column", "start", "end")}, place(move[:2], *move[2:]))
            self.assertEqual(source[note["start"]:note["end"]], "move")
            self.assertEqual(shown[3 + 3 * index:6 + 3 * index], [
                f"{file.resolve()}:{note['line']}:{note['column']}: note: {note['message']}",
                "  " + lines[note["line"] - 1].rstrip("\n"),
                "  " + " " * (note["column"] - 1) + "^^^^"])
        self.assertEqual(len(shown), 3 + 3 * len(moves))
        return issue

    def fixture(self, stem):
        return ROOT / "tests" / "reject" / (stem + ".crk")

    def written(self, text, name="main.crk"):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name).resolve() / name
        path.write_text(text)
        return path

    def test_use_after_move(self):
        issue = self.rejected(self.fixture("use-after-move"), (9, "data"), [(8, "move")])
        self.assertEqual(issue["message"], "Use of moved or possibly moved value 'data'")
        self.assertEqual(issue["notes"][0]["message"], "'data' moved here")
        self.assertEqual(issue["hint"], "")

    def test_move_on_one_path(self):
        issue = self.rejected(self.fixture("conditional-move"), (9, "data"), [(8, "move")])
        self.assertEqual(issue["notes"][0]["message"], "'data' moved here")

    def test_second_move_names_the_first(self):
        issue = self.rejected(self.fixture("host-file-closed-twice"), (7, "move"), [(6, "move")])
        self.assertEqual(issue["message"], "Value 'file' was already moved")
        self.assertEqual(issue["notes"][0]["message"], "'file' moved here")

    def test_second_move_on_one_line(self):
        self.rejected(self.fixture("match-owner-double-move"), (3, "move", 2), [(3, "move", 1)])

    def test_move_in_a_handler(self):
        self.rejected(self.fixture("catch-binding-moved-owner"), (8, "held", 1), [(8, "move")])
        self.rejected(self.fixture("catch-fall-through-moved-owner"), (9, "held"), [(8, "move")])

    def test_both_branches_report_the_first_move(self):
        self.rejected(self.written(BOTH_BRANCHES), (12, "data"), [(8, "move")])

    def test_else_branch_move(self):
        issue = self.rejected(self.written(ELSE_ONLY), (12, "move"), [(10, "move")])
        self.assertEqual(issue["message"], "Value 'data' was already moved")

    def test_rebound_name_reports_its_own_move(self):
        self.rejected(self.written(REBOUND), (12, "move"), [(11, "move")])

    def test_deferred_call(self):
        issue = self.rejected(self.written(DEFERRED), (8, "move"), [(6, "move")])
        self.assertEqual(issue["notes"][0]["message"], "'file' moved by a deferred call here")

    def test_other_ownership_errors_have_no_move_site(self):
        for stem in ("loop-move", "partial-move", "implicit-owner-copy", "move-borrowed-argument",
                     "host-file-deferred-moved"):
            with self.subTest(stem=stem):
                code, data = check(self.fixture(stem))
                self.assertNotEqual(code, 0)
                issue, = data["issues"]
                self.assertEqual(issue["code"], "E160")
                self.assertNotIn("notes", issue)
                self.assertNotIn("note:", data["diagnostics"][0])

    def test_borrowed_forwarding_never_recommends_an_impossible_move(self):
        def forward(mode, argument):
            return CONSUME + f"fn forward(data: {mode}Buffer(u8)) {{ consume({argument}) }}\nfn main() {{}}\n"

        for mode, argument in (("mut ", "data"), ("mut ", "move data"), ("ref ", "move data")):
            with self.subTest(mode=mode, argument=argument):
                code, data = check(self.written(forward(mode, argument)))
                self.assertNotEqual(code, 0)
                issue, = data["issues"]
                self.assertEqual(issue["code"], "E160")
                self.assertIn("borrowed", issue["message"])
                self.assertNotIn("requires 'move data'", issue["message"])
                self.assertIn("by value", issue["hint"])
                self.assertNotIn("notes", issue)
                self.assertIn("help: " + issue["hint"], data["diagnostics"][0])

        # An owned parameter still gets the explicit transfer edit.
        _, data = check(self.written(forward("", "data")))
        issue, = data["issues"]
        self.assertEqual(issue["message"], "Moving 'data' requires 'move data'")
        self.assertEqual(check(self.written(forward("", "move data")))[0], 0)

    def test_one_path_transfer_pairs_the_declaration_with_its_move(self):
        for stem, code, declaration, moved, message in (
                ("drop-conditional-move", "E332", 6, 7, "'h' moved here"),
                ("must-consume-one-path-move", "E331", 17, 18, "'f' moved here"),
                ("defer-owner-one-path", "E332", 14, 15, "'a' moved by a deferred call here"),
                ("host-file-deferred-in-branch", "E331", 4, 5, "'file' moved by a deferred call here"),
                ("catch-fall-through-drop-move", "E332", 11, 12, "'h' moved here")):
            with self.subTest(stem=stem):
                path = self.fixture(stem)
                status, data = check(path)
                self.assertNotEqual(status, 0)
                issue, = data["issues"]
                self.assertEqual((issue["code"], issue["line"]), (code, declaration))
                note, = issue["notes"]
                self.assertEqual((note["line"], note["message"]), (moved, message))
                self.assertEqual(path.read_text()[note["start"]:note["end"]], "move")
                self.assertIn("note: " + message, data["diagnostics"][0])
                if code == "E331":
                    self.assertIn("other path", issue["hint"])

    def test_branch_note_ignores_a_later_move_on_a_returning_path(self):
        source = self.fixture("drop-conditional-move").read_text().replace(
            "    print(0)", "    else { if h.fd == 0 { take(move h) return } }\n    print(0)")
        _, data = check(self.written(source))
        issue, = data["issues"]
        self.assertEqual(issue["code"], "E332")
        note, = issue["notes"]
        self.assertEqual((note["line"], note["message"]), (7, "'h' moved here"))

    def test_branch_replacement_does_not_blame_a_move_before_the_fork(self):
        source = self.fixture("local-replace-cleanup-half").read_text().replace(
            "if first { swallow(move token) }", "swallow(move token)\n    if first { token = Token { id: 3 } }")
        _, data = check(self.written(source))
        issue, = data["issues"]
        self.assertEqual(issue["code"], "E332")
        self.assertIn("holds a value on only one path", issue["message"])
        self.assertNotIn("notes", issue)

    def test_imported_module(self):
        main = self.written(MAIN)
        store = main.with_name("store.crk")
        store.write_text(STORE)
        issue = self.rejected(main, (8, "data"), [(7, "move")], file=store)
        self.assertEqual(issue["notes"][0]["message"], "'data' moved here")
        # The module on its own reports the same primary error and move site.
        alone = self.rejected(store, (8, "data"), [(7, "move")])
        self.assertEqual(alone, issue)

    def test_output_is_stable(self):
        path = self.written(BOTH_BRANCHES)
        first, second = check(path)[1], check(path)[1]
        self.assertEqual(first["issues"], second["issues"])
        self.assertEqual(first["diagnostics"], second["diagnostics"])

    def test_text_output(self):
        path = self.fixture("use-after-move")
        result = subprocess.run([sys.executable, "crank.py", "check", str(path)],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        shown = (result.stdout + result.stderr).splitlines()
        self.assertEqual(shown[:6], [
            f"{path}:9:11: error[E160]: Use of moved or possibly moved value 'data'",
            "      print(data.len)",
            "            ^^^^",
            f"{path}:8:13: note: 'data' moved here",
            "      consume(move data)",
            "              ^^^^"])


class MoveLanguageServer(unittest.TestCase):
    def saved(self, files, *, related):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        for name, text in files.items():
            (root / name).write_text(text)
        entry = root / next(iter(files))
        uri = uri_from_path(entry)
        server = Server(io.BytesIO())
        publish = {"relatedInformation": True} if related else {}
        server.initialize({"capabilities": {"textDocument": {"publishDiagnostics": publish}}})
        server.handle({"method": "textDocument/didOpen",
                       "params": {"textDocument": {"uri": uri, "text": entry.read_text()}}})
        server.handle({"method": "textDocument/didSave", "params": {"textDocument": {"uri": uri}}})
        return server.published[str(entry)], root

    def test_related_information_matches_the_note(self):
        source = (ROOT / "tests/reject/use-after-move.crk").read_text()
        published, root = self.saved({"main.crk": source}, related=True)
        issue, = published[str(root / "main.crk")]
        self.assertEqual(issue["code"], "E160")
        self.assertEqual(issue["message"], "Use of moved or possibly moved value 'data'")
        self.assertEqual(issue["range"], {"start": {"line": 8, "character": 10}, "end": {"line": 8, "character": 14}})
        related, = issue["relatedInformation"]
        self.assertEqual(related["message"], "'data' moved here")
        self.assertEqual(related["location"], {"uri": uri_from_path(root / "main.crk"), "range": {
            "start": {"line": 7, "character": 12}, "end": {"line": 7, "character": 16}}})

    def test_note_in_the_message_without_related_information(self):
        source = (ROOT / "tests/reject/use-after-move.crk").read_text()
        published, root = self.saved({"main.crk": source}, related=False)
        issue, = published[str(root / "main.crk")]
        self.assertNotIn("relatedInformation", issue)
        self.assertEqual(issue["range"]["start"], {"line": 8, "character": 10})
        self.assertEqual(issue["message"], "Use of moved or possibly moved value 'data'\n"
                         f"{root / 'main.crk'}:8:13 'data' moved here")

    def test_imported_module(self):
        published, root = self.saved({"main.crk": MAIN, "store.crk": STORE}, related=True)
        self.assertEqual(published[str(root / "main.crk")], [])
        issue, = published[str(root / "store.crk")]
        self.assertEqual(issue["code"], "E160")
        self.assertEqual(issue["range"]["start"], {"line": 7, "character": 11})
        related, = issue["relatedInformation"]
        self.assertEqual(related["message"], "'data' moved here")
        self.assertEqual(related["location"]["uri"], uri_from_path(root / "store.crk"))
        self.assertEqual(related["location"]["range"]["start"], {"line": 6, "character": 12})


if __name__ == "__main__":
    unittest.main()
