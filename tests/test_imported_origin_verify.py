"""Audit separately checked function interfaces and their borrowers."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_unit
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.ir.ir import _lower_owned_fresh
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.origin_verify import OriginEvidence
from crank_lang.ir.pass_verify import concrete_calls, verification


class ImportedOriginTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / "lib.crk").write_text("""
pub error Error { Short }
pub type Writer { out: mut []u8 }
pub fn writer(out: mut []u8) -> Error!Writer {
    if out.len == 0 { fail Error.Short }
    return Writer { out }
}
pub fn pick(a: []u8, b: []u8, first: bool) -> []u8 {
    if first { return a }
    return b
}
pub fn fixed() -> []u8 { return view("hi") }
pub fn size(a: []u8) -> usize { return a.len }
""", encoding="utf-8")
        source = root / "main.crk"
        source.write_text("""
import lib.{pick, fixed, size, writer}

fn relay(a: []u8, b: []u8) -> []u8 { return pick(a, b, true) }
fn main() {
    let x = [1]u8 { 1 }
    let y = [1]u8 { 2 }
    let hold = pick(view(x), view(y), false)
    print(hold[0], size(fixed()))
    mut data = [1]u8 { 0 }
    mut w = writer(mut data[0..]) catch return
    w.out[0] = 4
}
""", encoding="utf-8")

        def capture(checker, **options):
            ir = _lower_owned_fresh(checker, **options)
            if ir.imported:
                self.ir = ir
            return ir

        with verification("native"), patch.object(module_unit, "_lower_owned_fresh", capture):
            ModuleStore(source).check_modules()
        self.pick = next(name for name in self.ir.imported if name.endswith("__pick"))

    def test_imports_propagate_origins_but_static_is_not_an_index(self):
        replay = OriginEvidence(self.ir, "import test")
        fixed = next(name for name in self.ir.imported if name.endswith("__fixed"))
        self.assertEqual(replay.returned[fixed], set())
        self.assertEqual(replay.returned["relay"], {0, 1})

    def test_fallible_writer_requires_a_writable_success_field(self):
        name = next(name for name in self.ir.imported if name.endswith("__writer"))
        self.assertEqual(OriginEvidence(self.ir, "import test").returned[name], {0})
        record = self.ir.functions[name].attrs["return"].elem
        self.ir.records[record.name].children[0].attrs["mutable"] = False
        with self.assertRaisesRegex(IRInvariantError, "cannot borrow this mutable operand"):
            concrete_calls(self.ir, "import test")

    def test_bad_interface_indices_rejected_before_origin_analysis(self):
        facts = self.ir.imported[self.pick]
        for origins, reason in [(None, "lacks an origin"), ((-1,), "invalid imported"),
                                ((3,), "invalid imported"), ((True,), "invalid imported"),
                                ((2,), "by-value operand"), ((0, 0), "noncanonical")]:
            with self.subTest(origins=origins):
                self.ir.imported[self.pick] = replace(facts, origins=origins)
                with self.assertRaisesRegex(IRInvariantError, "concrete specialization.*" + reason):
                    concrete_calls(self.ir, "concrete specialization")

    def test_import_cannot_redirect_a_shared_result_to_a_mutable_parameter(self):
        self.ir.functions[self.pick].attrs["params"][0].attrs["mutable"] = True
        with self.assertRaisesRegex(IRInvariantError, "cannot borrow this mutable operand"):
            concrete_calls(self.ir, "import test")

    def test_missing_import_declaration_is_not_a_primitive(self):
        del self.ir.functions[self.pick]
        with self.assertRaisesRegex(IRInvariantError, "import has no concrete declaration"):
            concrete_calls(self.ir, "import test")

    def test_scalar_import_has_no_view_contract(self):
        name = next(name for name in self.ir.imported if name.endswith("__size"))
        self.ir.imported[name] = replace(self.ir.imported[name], origins=(0,))
        with self.assertRaisesRegex(IRInvariantError, "non-view import"):
            concrete_calls(self.ir, "import test")

    def test_stub_and_interface_must_agree(self):
        self.ir.functions[self.pick].attrs["return_origins"] = [0]
        with self.assertRaisesRegex(IRInvariantError, "disagree with the interface"):
            OriginEvidence(self.ir, "import test")

    def test_forwarder_cannot_discard_a_possible_imported_lender(self):
        self.ir.functions["relay"].attrs["return_origins"] = [0]
        with self.assertRaisesRegex(IRInvariantError, "result omits a backing parameter"):
            OriginEvidence(self.ir, "import test")

    def test_local_result_must_retain_imported_storage(self):
        held = next(info for info in self.ir.binding_info.values() if info["name"] == "hold")
        held["origins"].clear()
        with self.assertRaisesRegex(IRInvariantError, "omits backing storage"):
            OriginEvidence(self.ir, "import test")
