"""Operations which a cold edit can omit while preserving source locations."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault, _TASK_FORMS_PARSED, lex
from crank_lang.tooling.lsp_index import _Sink
from crank_lang.tooling.lsp_server import SymbolIndex, name_span, spell
from crank_lang.tooling.lsp_store import EditorParseCache, Superseded


class EditSyntaxTests(unittest.TestCase):
    def setUp(self):
        self.cache = EditorParseCache(max_entries=2)
        self.path = Path("worker.crk")
        self.source = "pub fn answer() -> i32 { return 7 }\n"
        self.addCleanup(_TASK_FORMS_PARSED.__setitem__, 0, _TASK_FORMS_PARSED[0])

    def test_repeated_targets_share_one_lookup_until_the_check_ends(self):
        file = str(self.path)
        token = SimpleNamespace(file=file, start=0)
        sink = _Sink({file: self.source}, file, frozenset())
        cancelled = False
        with patch("crank_lang.tooling.lsp_server.name_span", wraps=name_span) as search:
            with self.assertRaises(Superseded), sink.checking(lambda: cancelled):
                first = sink.site(token, "answer", target=True)
                self.assertEqual(first, (file, 7, 13))
                self.assertIs(sink.site(token, "answer", target=True), first)
                self.assertEqual(search.call_count, 1)
                self.assertIsNone(sink.site(token, "missing", target=True))
                self.assertEqual(search.call_count, 2)
                cancelled = True
                sink.site(token, "answer", target=True)
        self.assertIsNone(sink._targets)
        sink.sources = {file: "  " + self.source}
        with sink.checking(None):
            self.assertEqual(sink.site(token, "answer", target=True), (file, 9, 15))
        self.assertIsNone(sink._targets)

    def test_preflight_has_no_discarded_clone_and_normal_reads_still_isolate(self):
        with patch("crank_lang.tooling.lsp_store.clone_ast", side_effect=AssertionError):
            for _ in range(2):
                self.assertIsNone(self.cache.preflight(self.path, self.source))
        self.assertEqual((self.cache.misses, self.cache.hits), (1, 1))
        tree = self.cache.parse(self.path, self.source)
        tree.children.clear()
        self.assertEqual(self.cache.parse(self.path, self.source).children[0].value, "answer")

    def test_fault_does_not_transfer_subsequent_caller_trees(self):
        with self.assertRaises(Fault):
            self.cache.preflight(self.path, "fn incomplete(")
        tree = self.cache.parse(self.path, self.source)
        tree.children.clear()
        self.assertEqual(self.cache.parse(self.path, self.source).children[0].value, "answer")

    def test_preflight_preserves_task_marker_and_drops_old_revision(self):
        task = "fn ignore(clock: time.Clock) {}\n"
        self.cache.preflight(self.path, task)
        _TASK_FORMS_PARSED[0] = False
        self.cache.preflight(self.path, task)
        self.assertTrue(_TASK_FORMS_PARSED[0])
        self.cache.preflight(self.path, self.source)
        _TASK_FORMS_PARSED[0] = False
        self.assertEqual(self.cache.parse(self.path, self.source).children[0].value, "answer")
        self.assertFalse(_TASK_FORMS_PARSED[0])


class EditSpanTests(unittest.TestCase):
    def test_identifier_and_generated_names_respect_line_and_word_boundaries(self):
        self.assertEqual(name_span("value", 0, "value"), (0, 5))
        self.assertEqual(name_span("fn value()", 0, "m42__value"), (3, 8))
        self.assertEqual(name_span("fn value()", 0, "m42__prefix__value"), (3, 8))
        self.assertEqual(name_span("value2 value", 0, "value"), (7, 12))
        self.assertIsNone(name_span("value_", 0, "value"))
        self.assertIsNone(name_span("λvalue", 1, "value"))
        self.assertIsNone(name_span("fn\nvalue", 0, "value"))
        self.assertIsNone(name_span("value", 0, ""))
        self.assertEqual(spell("m21__Shape@Rect"), "Shape.Rect")
        self.assertEqual(spell("[]u8"), "[]u8")

    def test_bounded_annotation_lookup_agrees_with_cut_source(self):
        text = "let a: Pair(m21__Shape, Shape) = value\n"
        for start in (0, 6, 8):
            for stop in range(start, len(text) + 1):
                for name in ("Pair", "Shape", "m21__Shape", "value", "Sha"):
                    self.assertEqual(name_span(text, start, name, stop), name_span(text[:stop], start, name))

    def test_resolved_paths_skip_filesystem_work_and_aliases_still_resolve(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            file = str(root / "file.crk")
            index = SymbolIndex({file: "value"})
            with patch.object(Path, "resolve", side_effect=AssertionError):
                self.assertEqual(index.site(SimpleNamespace(file=file, start=0), "value"), (file, 0, 5))
            (root / "sub").mkdir()
            alias = str(root / "sub" / ".." / "file.crk")
            self.assertEqual(index.site(SimpleNamespace(file=alias, start=0), "value"), (file, 0, 5))

    def test_plain_fields_do_not_relex_the_source(self):
        with patch("crank_lang.frontend.frontend.lex", side_effect=AssertionError):
            for text, expected in (("{ x", False), ("{ x: x", True), ("{ x:\r\n\t x", True), ("{ y,\n\n x", False)):
                self.assertEqual(SymbolIndex({})._after_field_colon("file", text, len(text) - 1), expected)

    def test_comments_use_one_lexical_pass_for_all_ambiguous_offsets(self):
        text = "{ x: // end with comma ,\n x, // end with colon :\n y }"
        index = SymbolIndex({})
        with patch("crank_lang.frontend.frontend.lex", wraps=lex) as scan:
            self.assertTrue(index._after_field_colon("file", text, text.rindex("x")))
            self.assertFalse(index._after_field_colon("file", text, text.rindex("y")))
            scan.assert_called_once_with(text)
