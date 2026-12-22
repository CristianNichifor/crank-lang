"""Structural Direct Wasm passes must preserve calls and locations across SIMD."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.backends.direct_wasm.wasm_binary import BLOCK_VOID, Module, OP, call, local_get
from crank_lang.backends.direct_wasm.wasm_code import Unsupported, decode, decode_structure
from crank_lang.frontend.modules import compile_path


SOURCE = '''import "base:simd"

error Error { Bad = "bad" }

fn require(n: i32) -> Error!i32 {
    if n < 0 { fail Error.Bad }
    return n
}

export extern "C" fn lane(number: i32) -> i32 {
    let v = simd.splat(i32, 4, number)
    return require(simd.extract(v, 2)) catch 0
}

export extern "C" fn real(fraction: f64) -> f64 {
    return simd.extract(simd.splat(f64, 2, fraction), 1)
}
'''


class SimdStructuralTests(unittest.TestCase):
    def test_typed_errors_and_debug_parameters(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'main.crk'
            source.write_text(SOURCE)
            _, checker, diagnostics, _ = compile_path(source)
            self.assertEqual(diagnostics, [])
            for debug in (False, True):
                build(checker, folder, experimental_simd=True, experimental_float_v128=True,
                      trap_reports=debug, line_table=debug, dwarf=debug)
                binary = (source.parent / 'module.wasm').read_bytes()
                self.assertIn(b'target_features', binary)
                if debug:
                    info = binary.split(b'.debug_info', 1)[1]
                    for name in (b'number', b'fraction'):
                        self.assertIn(name + b'\0', info)
                elif shutil.which('node'):
                    run = subprocess.run(['node', '-e', """
                        const assert = require('node:assert/strict');
                        const moduleBytes = require('node:fs').readFileSync(0);
                        const {lane, real} = new WebAssembly.Instance(new WebAssembly.Module(moduleBytes)).exports;
                        assert.equal(lane(17), 17);
                        assert.equal(lane(-1), 0);
                        assert.equal(real(1.25), 1.25);
                    """], input=binary, capture_output=True, timeout=20)
                    self.assertEqual(run.returncode, 0, run.stderr.decode())

    def test_renumbering_and_branch_hint_after_vector(self):
        module = Module()
        dead = module.declare_function((), None)
        status = module.declare_function(('i32',), 'i32')
        caller = module.declare_function(('i32',), None, 'caller')
        module.define_function(dead, (), b'')
        module.define_function(status, (), local_get(0))
        # i32x4.splat and extract_lane, followed by a call that must move.
        prefix = local_get(0) + b'\xfd\x11\xfd\x1b\x03'
        suffix = OP['if'] + BLOCK_VOID + OP['end']
        module.define_function(caller, (), prefix + call(status) + suffix)
        module.uses_simd128 = True
        mapping = module.remove_functions({dead})
        module.failure_status_functions = frozenset({mapping[status]})
        binary = module.encode()
        self.assertIn(prefix + call(0) + suffix, binary)
        # One byte for zero locals, seven bytes of prefix, two for call.
        self.assertIn(b'metadata.code.branch_hint\x01\x01\x01\x0a\x01\x00', binary)

    def test_instruction_boundaries_and_scalar_cache_isolation(self):
        code = b'\xfd\x00\x04\x80\x01\xfd\x8e\x01\xfd\x0b\x00\x00' + call(3)
        instructions = decode_structure(code)
        self.assertEqual([op for op, _, _ in instructions], [0xfd00, 0xfd8e, 0xfd0b, 0x10])
        self.assertEqual(b''.join(raw for _, _, raw in instructions), code)
        with self.assertRaises(Unsupported):
            decode(code)
        for malformed in (b'\xfd', b'\xfd\x00\x05\x00', b'\xfd\x0b\x04\x80',
                          b'\xfd\x91\x80\x80\x80\x80\x00', b'\xfd\x00\x04\xff\xff\xff\xff\x10',
                          b'\xfd\x1d\x02', b'\xfd\x22', b'\xfd\xff\x01'):
            with self.subTest(malformed=malformed), self.assertRaises(Unsupported):
                decode_structure(malformed)

    def test_mask_and_float_verification(self):
        from crank_lang.ir.pass_verify import verification
        for fixture in ("simd-mask.crk", "simd-float.crk"):
            with self.subTest(fixture=fixture), tempfile.TemporaryDirectory() as folder:
                _, checker, diagnostics, _ = compile_path(Path(__file__).parent / "pass" / fixture, target="wasm")
                self.assertEqual(diagnostics, [])
                output = Path(folder) / "module.wasm"
                build(checker, folder)
                ordinary = output.read_bytes()
                self.assertIn(b"simd128", ordinary)
                with verification("direct-wasm"):
                    build(checker, folder)
                self.assertEqual(output.read_bytes(), ordinary)

    def test_mask_constant_payload_and_splat_alignment(self):
        constant = b'\xfd\x0c' + call(2) * 8
        code = constant + b'\xfd\x09\x02\x00' + call(7)
        self.assertEqual([op for op, _, _ in decode_structure(code)], [0xfd0c, 0xfd09, 0x10])
        for malformed in (constant[:-1], b'\xfd\x09\x03\x00', b'\xfd\x09\x02'):
            with self.subTest(malformed=malformed), self.assertRaises(Unsupported):
                decode_structure(malformed)
