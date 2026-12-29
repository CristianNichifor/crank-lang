"""Opt-in entry export paths must agree with a fresh compiler across edits."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.incremental import module_c
from tools.bench.benchmark_semantic_session import compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


FIXTURE = Path(__file__).parent / "fixtures" / "session_aggregates"
SCALARS = '''export extern "C" fn adjust_value(value: i32) -> i32 { return value + 1 }
export extern "C" fn is_positive(value: i32) -> bool { return value > 0 }
'''


class _ExportParity(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "vector-ops.crk"
        self.session = ModuleEditSession(**self.options)
        self.addCleanup(self.session.close)

    def check_bundle(self, result):
        self.assertIsNone(self.session.stats["fallback"])
        self.assertEqual(result.body_hits, 0)
        self.assertIsNone(module_c.difference(result, module_c.clean(self.session.published()[0])))

    def compile(self):
        result = self.session.compile(self.entry)
        self.check_bundle(result)
        self.assertIs(self.session.verify_ir(result.ir), result.ir)
        return result

    def assert_same_generation(self, prior):
        for old, new in zip(prior, self.session.published(), strict=True):
            self.assertIs(new, old)

    def check_fallback(self, prior):
        result = self.session.emit(self.entry)
        self.assertEqual(self.session.stats, {"fallback": "C interface", "checked": 0, "reused": 0})
        self.assert_same_generation(prior)
        self.assertIsNone(module_c.difference(result, module_c.clean(prior[0])))

    def check_permissions(self, prior):
        # Only the permission table changed. The previous successful check
        # of the same entry must not exempt it from this restriction.
        manifest = self.root / "crank.toml"
        manifest.write_text('[permissions]\nproject = ["extern"]\n')
        self.check_fallback(prior)
        manifest.unlink()

    def check_failed_edit(self, source, code):
        prior = self.session.published()
        self.entry.write_text(source)
        with self.assertRaises(Fault) as actual:
            self.session.compile(self.entry)
        with self.assertRaises(Fault) as expected:
            compile_fresh_stable(self.entry)
        self.assertEqual(actual.exception.diagnostic, expected.exception.diagnostic)
        self.assertEqual(expected.exception.diagnostic.code, code)
        self.assertEqual(self.session.stats["fallback"], code)
        self.assert_same_generation(prior)


class ScalarExportParityTests(_ExportParity):
    options = {"scalar_exports": True}

    def test_aggregate_fixture_edits_and_reversal(self):
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        self.entry = self.root / "main.crk"
        original = self.entry.read_text()
        cold = self.compile()
        self.assertEqual(set(cold.ir.exports), {"scalar_adjust"})
        warm = self.compile()
        self.assertEqual(self.session.stats["checked"], 0)
        self.assertGreater(self.session.stats["reused"], 0)
        self.assertIsNone(module_c.difference(cold, warm))

        edited = original.replace("return value + 1", "return value + 2")
        self.assertNotEqual(original, edited)
        self.entry.write_text(edited)
        changed = self.compile()
        self.assertEqual(self.session.stats["checked"], 1)
        self.assertGreater(self.session.stats["reused"], 0)
        self.assertNotEqual(cold.source, changed.source)

        self.check_failed_edit(edited.replace("return value + 2", "return missing"), "E101")
        self.entry.write_text(original)
        self.assertIsNone(module_c.difference(cold, self.compile()))

    def test_nondefault_library_and_multiple_symbols_across_request_kinds(self):
        self.entry.write_text(SCALARS)
        ir = self.session.lower(self.entry)
        self.assertIsNone(self.session.stats["fallback"])
        self.assertIs(self.session.verify_ir(ir), ir)
        self.assertEqual(ir.c_library, "vector_ops")
        self.assertEqual(set(ir.exports), {"adjust_value", "is_positive"})
        emitted = self.session.emit(self.entry)
        self.check_bundle(emitted)
        self.assertIsNone(module_c.difference(emitted, self.compile()))

        ordinary = ModuleEditSession()
        self.addCleanup(ordinary.close)
        fresh = ordinary.emit(self.entry)
        self.assertEqual(ordinary.stats["fallback"], "C interface")
        self.assertIsNone(module_c.difference(emitted, fresh))
        self.assertEqual(ordinary.published(), (None, None, None))

    def test_permissions_and_unsupported_signatures_keep_prior_generation(self):
        self.entry.write_text(SCALARS)
        cold = self.compile()
        prior = self.session.published()

        self.check_permissions(prior)
        for signature in (
            'export extern "C" fn count_bytes(data: []u8) -> usize { return data.len }',
            'export extern "C" fn ignore_value(value: i32) {}',
        ):
            with self.subTest(signature=signature):
                self.entry.write_text(SCALARS + signature + "\n")
                self.check_fallback(prior)
        self.entry.write_text(SCALARS)
        self.assertIsNone(module_c.difference(cold, self.compile()))


ERROR = 'error DataError { Empty = "missing data" }\n'
SLICES = ERROR + '''
export extern "C" fn first_byte(data: []u8) -> DataError!u8 {
    if data.len == 0 { fail DataError.Empty }
    return data[0]
}

export extern "C" fn clear_bytes(data: mut []u8) {
    for mut byte in data { byte = 0 }
}

export extern "C" fn check_bytes(data: []u8) -> DataError!void {
    let _first = try first_byte(data)
}
'''

RECORDS = '''extern "C" type Point { x: i32, y: i32 }
extern "C" type PathPair { points: [2]Point, active: bool }
error PathError { Empty }

export extern "C" fn pick_path(paths: []PathPair) -> PathError!PathPair {
    if paths.len == 0 { fail PathError.Empty }
    return paths[0]
}

export extern "C" fn fill_points(points: mut []Point, value: Point) {
    for mut point in points { point = value }
}
'''

HOST = 'export extern "C" fn with_host(host: Host, n: i32) -> i32 { return n }\n'


class EntryExportParityTests(_ExportParity):
    options = {"entry_exports": True}

    def test_typed_slices_failure_repair_removal_and_reintroduction(self):
        self.entry.write_text(SLICES)
        cold = self.compile()
        self.assertEqual(set(cold.ir.exports), {"first_byte", "clear_bytes", "check_bytes"})
        self.assertEqual(cold.ir.c_library, "vector_ops")
        self.assertIsNone(module_c.difference(cold, self.compile()))
        self.assertEqual(self.session.stats["checked"], 0)

        edited = SLICES.replace("missing data", "empty input").replace("byte = 0", "byte = 1")
        self.entry.write_text(edited)
        changed = self.compile()
        self.assertNotEqual(cold.source, changed.source)
        self.check_failed_edit(edited.replace("return data[0]", "return missing"), "E101")
        self.check_failed_edit(edited + 'export extern "C" fn ignore_bits(data: []bool) {}\n', "E325")
        self.entry.write_text(edited)
        self.assertIsNone(module_c.difference(changed, self.compile()))
        self.assertEqual(self.session.stats["checked"], 0)

        self.entry.write_text(edited.replace('export extern "C" fn', 'export fn'))
        removed = self.compile()
        self.assertEqual(removed.ir.exports, {})
        self.assertEqual(removed.ir.c_library, "module")
        self.entry.write_text(SLICES)
        self.assertIsNone(module_c.difference(cold, self.compile()))

    def test_nested_record_layouts_and_host_adaptation(self):
        for source, symbols in ((RECORDS, {"pick_path", "fill_points"}), (HOST, {"with_host"})):
            with self.subTest(symbols=symbols):
                self.entry.write_text(source)
                result = self.compile()
                self.assertEqual(set(result.ir.exports), symbols)
                self.check_bundle(self.session.emit(self.entry))
                self.assertEqual(self.session.stats["checked"], 0)

    def test_layout_without_any_export_returns_to_whole_program(self):
        self.entry.write_text(RECORDS)
        cold = self.compile()
        prior = self.session.published()
        self.entry.write_text(RECORDS.replace('export extern "C" fn', 'export fn'))
        self.check_fallback(prior)
        self.entry.write_text(RECORDS)
        self.assertIsNone(module_c.difference(cold, self.compile()))

    def test_imported_error_messages_across_lower_and_emit(self):
        errors = self.root / "errors.crk"
        errors.write_text("pub " + ERROR)
        self.entry.write_text("import errors.{DataError}\n" + SLICES.removeprefix(ERROR))
        ir = self.session.lower(self.entry)
        self.assertIsNone(self.session.stats["fallback"])
        self.assertIs(self.session.verify_ir(ir), ir)
        cold = self.session.emit(self.entry)
        self.check_bundle(cold)
        errors.write_text("pub " + ERROR.replace("missing data", "empty input"))
        changed = self.compile()
        self.assertNotEqual(cold.source, changed.source)

    def test_other_c_forms_and_permissions_still_fall_back(self):
        self.entry.write_text(SLICES)
        cold = self.compile()
        prior = self.session.published()

        self.check_permissions(prior)
        for other in ('extern "C" type Handle;', 'extern "C" fn get_item() -> i32;'):
            with self.subTest(other=other):
                self.entry.write_text(SLICES + other + "\n")
                self.check_fallback(prior)
        self.entry.write_text(SLICES)
        self.assertIsNone(module_c.difference(cold, self.compile()))
