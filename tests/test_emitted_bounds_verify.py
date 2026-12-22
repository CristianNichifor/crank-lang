"""Reconcile native check declarations with the reporter before merging generic sites."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import verification
from crank_lang.tooling import bounds_report
from tools.checks.conformance import checked


SOURCE = """fn lookup(comptime N: usize, items: [N]u8, index: usize) -> u8 {
    return items[index]
}

export extern "C" fn probe(index: usize) -> u8 {
    let a = lookup([1]u8 { 7 }, index)
    return a + lookup([2]u8 { 1, 2 }, index)
}
"""


class EmittedBoundsTests(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            self.ir = checked(path)

    def verify(self):
        with verification("native"):
            return CBackend(self.ir).generate()

    def test_generic_declarations_share_a_single_report_site(self):
        self.assertEqual(self.verify(), CBackend(self.ir).generate())
        with verification("native"):
            kept, _, emitted = bounds_report._sites(CBackend(self.ir))
        self.assertEqual((len(kept), emitted), (1, 2))

    def test_omitting_only_second_specialization_fails(self):
        record = CBackend.note_kept_check

        def omit(backend, node, base, index):
            if backend.ty(base).size == 1:
                record(backend, node, base, index)

        with patch.object(CBackend, "note_kept_check", omit):
            with self.assertRaisesRegex(IRInvariantError, "one explanation per emitted"):
                self.verify()

    def test_missing_reason_or_description_fails(self):
        for reason, missing in (("invented", "check"), ("array_guard", " ")):
            with self.subTest(reason=reason), patch.object(CBackend, "missing_fact", return_value=(reason, missing)):
                with self.assertRaisesRegex(IRInvariantError, "element check lacks"):
                    self.verify()

    def test_lost_group_fails_even_when_each_check_was_recorded(self):
        with patch.object(bounds_report, "_retained_sites", return_value={}):
            with self.assertRaisesRegex(IRInvariantError, "retained sites differ"):
                self.verify()

    def test_missing_json_fields_fail(self):
        original = bounds_report._rows
        for key in ("span", "reason_id", "missing", "suggestion"):
            def omit(*args):
                for row in original(*args):
                    del row[key]
                    yield row
            with self.subTest(field=key), patch.object(bounds_report, "_rows", omit):
                with self.assertRaisesRegex(IRInvariantError, "lost its reason"):
                    self.verify()

    def test_removed_emitted_check_fails_even_with_intact_report(self):
        temporary = CBackend.temporary

        def broken(backend, ty, expression, *args, **kwargs):
            if expression.startswith("uni_index("):
                expression = "0"
            return temporary(backend, ty, expression, *args, **kwargs)

        with patch.object(CBackend, "temporary", broken):
            with self.assertRaisesRegex(IRInvariantError, "mapped index sites"):
                self.verify()

    def test_unused_index_result_still_checks_empty_elements(self):
        self.ir = checked(Path(__file__).parent / "pass" / "constant-tables.crk")
        self.assertEqual(self.verify(), CBackend(self.ir).generate())
