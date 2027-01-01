"""Private editor analyses can share source positions during generic expansion."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.generic_data import GenericData
from crank_lang.tooling.lsp_server import Server


SOURCE = """type Box(comptime T: Type) { value: T }
fn read(b: Box(i32)) -> i32 { return b.value }
fn main() {
    mut n = 0
""" + "    n += read(Box(i32) { value: n })\n" * 24 + "    print(n)\n}\n"


class GenericEditorSnapshots(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name).resolve() / "main.crk")
        Path(self.path).write_text(SOURCE)

    def opened(self, server, source, *, full_copy=False):
        server.documents[self.path] = source
        run = GenericData.run
        make = frontend.Token.__init__
        made = []

        def count(token, *args, **kwargs):
            make(token, *args, **kwargs)
            made.append(token.start)

        def expand(data, *args, **options):
            if full_copy:
                options["_share_source_tokens"] = False
            with patch.object(frontend.Token, "__init__", count):
                return run(data, *args, **options)

        with patch.object(GenericData, "run", expand):
            analysis = server.analyse(self.path, opening=True)
        return analysis, len(made)

    def test_expansion_work_and_output_match_fresh_full_copy(self):
        before, old = self.opened(Server(io.BytesIO()), SOURCE, full_copy=True)
        after, new = self.opened(Server(io.BytesIO()), SOURCE)
        self.assertFalse(any(after.grouped.values()), after.grouped)
        self.assertEqual(before.program.dump(), after.program.dump())
        self.assertEqual(before._checker.program.dump(), after._checker.program.dump())
        self.assertEqual(before.index.occurrences, after.index.occurrences)
        self.assertEqual(before._lowered().dump(), after._lowered().dump())
        if frontend._PRIVATE_REFERENCES and frontend._COPY_ATOMICS_IGNORE_MEMO:
            self.assertGreater(old, 100)
            self.assertLess(new * 5, old)
        else:
            self.assertEqual(new, old)

    def test_mutations_stay_out_of_cached_parses_and_other_analyses(self):
        server = Server(io.BytesIO())
        first, _ = self.opened(server, SOURCE)
        checked = first._checker.functions["read"]
        original = next(n for n in first.program.children if n.value == "read")
        self.assertIsNot(checked.children[0], original.children[0])
        checked.children[0].attrs["mutated"] = True
        self.assertNotIn("mutated", original.children[0].attrs)
        checked.token.line = 900
        for source in (SOURCE, "\n" + SOURCE, SOURCE.replace("b.value", "b.missing"), SOURCE):
            with self.subTest(first_line=source.splitlines()[0]):
                current, _ = self.opened(server, source)
                fresh, _ = self.opened(Server(io.BytesIO()), source, full_copy=True)
                self.assertEqual(current.program.dump(), fresh.program.dump())
                self.assertEqual(current.index.occurrences, fresh.index.occurrences)
                self.assertEqual(current.grouped, fresh.grouped)
                self.assertEqual(bool(any(current.grouped.values())), "b.missing" in source)
