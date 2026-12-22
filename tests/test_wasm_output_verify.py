"""The serialized Direct Wasm module must retain lowering's storage and line evidence."""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.backends.direct_wasm.wasm_binary import Module
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import verification


def emit():
    _, _, checker, diagnostics = compile_source("""fn main() -> i32 {
    mut xs = [3]i32 { 3, 5, 6 }
    xs[0] = 4
    return xs[0]
}
""")
    assert not diagnostics
    backend = DirectWasmBackend(checker)
    backend.trap_reports = backend.line_table = True
    return backend.generate()


class WasmOutputTests(unittest.TestCase):
    def test_artifacts_match(self):
        ordinary = emit()
        with verification("direct-wasm"):
            self.assertEqual(ordinary, emit())

    def test_worker_entry_and_atomic_body_match(self):
        from crank_lang.backends.direct_wasm.wasm_worker_pool import build
        from crank_lang.frontend.modules import compile_path
        source = Path(__file__).resolve().parents[1] / "tools/checks/wasm_thread_probe/spawn_atomic.crk"
        _, checker, diagnostics, _ = compile_path(source, target="wasm")
        self.assertEqual(diagnostics, [])
        ordinary = build(checker, workers=8)
        with verification("direct-wasm"):
            self.assertEqual(ordinary, build(checker, workers=8))

    def reject(self, cls, method, replacement, reason):
        with patch.object(cls, method, replacement), verification("direct-wasm"):
            with self.assertRaises(IRInvariantError) as caught:
                emit()
        self.assertIn(reason, caught.exception.diagnostic.message)

    def test_same_width_wrong_local_type(self):
        original = Module.define_function

        def corrupt(module, index, slots, code, lines=()):
            if lines and slots:
                slots = ("f32", *slots[1:])
            original(module, index, slots, code, lines)

        self.reject(Module, "define_function", corrupt, "local carrier")

    def test_signature_carrier_changed_in_binary(self):
        original = Module.encode

        def corrupt(module):
            data = original(module)
            return data.replace(b"\x60\x00\x01\x7f", b"\x60\x00\x01\x7e", 1)

        self.reject(Module, "encode", corrupt, "encoded signature")

    def test_missing_frame_space(self):
        original = MemoryEmitter.generate

        def corrupt(emitter):
            code = original(emitter)
            emitter.frame_size -= 1
            return code

        self.reject(MemoryEmitter, "generate", corrupt, "stack slots")

    def test_unrelated_source_line(self):
        original = DirectWasmBackend.source_lines

        def corrupt(backend, marked, name):
            code, lines = original(backend, marked, name)
            return code, [(pc, file, line + 500) for pc, file, line in lines]

        self.reject(DirectWasmBackend, "source_lines", corrupt, "source line")

    def test_wrong_absolute_pc(self):
        original = Module._debug_sections

        def corrupt(module, starts):
            return original(module, {index: start + 1 for index, start in starts.items()})

        self.reject(Module, "_debug_sections", corrupt, "encoded source mappings")

    def test_lost_code_at_serialization(self):
        original = Module.encode

        def corrupt(module):
            data = original(module)
            body = next(iter(module._bodies.values()))
            return data.replace(body, body[:-1] + b"\x00", 1)

        self.reject(Module, "encode", corrupt, "encoded code")
