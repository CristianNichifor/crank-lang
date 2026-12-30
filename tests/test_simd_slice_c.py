"""Checked C vector transfers keep the slice ABI and the typed failure path."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.simd_slice import transfer
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower


SOURCE = '''import "base:simd"
import "core:simd_slice" as vs

fn position(log: mut u32) -> usize {
    log = log * 10 + 1
    return 2
}

fn item(log: mut u32, v: simd.Vector(u32, 8)) -> simd.Vector(u32, 8) {
    log = log * 10 + 2
    return v
}

fn main() -> vs.Error!void {
    mut log: u32 = 0
    mut values = [10]u32 { 0, 1, 2, 3, 4, 5, 6, 7, 8, 9 }
    let v = try vs.load(u32, 8, values, 1)
    try vs.store(mut values[0..], position(mut log), item(mut log, v))
    assert_equal(log, 12)
    assert_equal(values[9], 8)
    mut floats = [3]f64 { 1.0, 2.0, 3.0 }
    let pair = try vs.load(f64, 2, floats, 1)
    try vs.store(mut floats[0..], 0, pair)
    assert_equal(floats[0], 2.0)
}
'''


def program(project=False):
    with tempfile.TemporaryDirectory() as work:
        entry = Path(work) / "main.crk"
        if project:
            # Even identical helper bodies, names and signatures in a project are ordinary calls.
            source = (Path(__file__).resolve().parents[1] / "core/simd_slice.crk").read_text(encoding="utf-8")
            declarations = source.split('test "', 1)[0].split("\n", 1)[1]
            (entry.parent / "simd_slice.crk").write_text(declarations, encoding="utf-8")
            text = SOURCE.replace('import "core:simd_slice" as vs', 'import simd_slice.{load, store, Error}').replace("vs.", "")
        else:
            text = SOURCE
        entry.write_text(text, encoding="utf-8")
        _, checker, diagnostics, _ = compile_path(entry)
        if diagnostics: raise AssertionError(diagnostics)
        return lower(checker)


def emit(ir, *, enabled=True, windows=False):
    backend = CBackend(ir, experimental_simd_int=enabled)
    backend._native_simd = enabled
    backend.windows_slice_abi = windows
    return backend.generate()[0]


class NativeSliceTransfers(unittest.TestCase):
    def test_native_guards_precede_both_widths_and_original_fallback_remains(self):
        ir = program()
        code = emit(ir)
        scalar = emit(ir, enabled=False)
        for width in (2, 8):
            for arg in ("arg_out", "arg_data"):
                guard = f"if (arg_offset <= {arg}.len && {width}ULL <= {arg}.len - arg_offset)"
                self.assertNotIn(guard, scalar)
                self.assertEqual(code.count(guard), 1)
                before, after = code.split(guard)
                failure = "UNI_NATIVE_FAILURE_PATH();" if arg == "arg_out" else "UNI_FAILURE_PATH();"
                self.assertIn(failure, before.rsplit("\n{", 1)[-1])
                fast, fallback = after.split("#endif", 1)
                self.assertIn(f"({arg}.data + arg_offset)", fast)
                self.assertEqual(fast.count("__builtin_memcpy("), 1)
                self.assertIn("return ", fast)
                self.assertIn("while (1)", fallback)
                if arg == "arg_out":
                    self.assertIn("&arg_value.f_lanes, sizeof arg_value.f_lanes", fast)
                    self.assertIn("return UNI_EPACK(", fast)
                else:
                    self.assertIn(".value.f_lanes", fast)

    def test_project_helpers_are_never_specialized(self):
        ir = program(project=True)
        self.assertEqual(emit(ir), emit(ir, enabled=False))

    def test_change_in_loop_disables_the_copy(self):
        ir = program()
        fn = next(fn for fn in ir.functions.values() if "__load__ct_" in fn.value)
        self.assertIsNotNone(transfer(fn, ir))
        fn.children[2].attrs["body"][0].children[0].value = 2
        self.assertIsNone(transfer(fn, ir))

    @unittest.skipUnless(shutil.which("clang"), "Clang unavailable")
    def test_c_uses_the_local_descriptor_on_windows_and_the_scalar_path_on_wasm(self):
        ir = program()
        for windows, flags in ((True, ()), (False, ("--target=wasm32", "-ffreestanding"))):
            code = emit(ir, windows=windows)
            if windows:
                self.assertIn("arg_out __attribute__((unused)) = incoming_out", code)
            proc = subprocess.run(["clang", "-fsyntax-only", "-std=c11", *flags, "-x", "c", "-"],
                                  input=code, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
