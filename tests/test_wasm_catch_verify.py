"""Mutation tests for the two Wasm layouts of short-circuit catch."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import body_verify
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


def program():
    with TemporaryDirectory() as folder:
        path = Path(folder, "probe.crk")
        path.write_text("""error Error { Bad = "bad" }
fn read(i: i32) -> Error!i32 { if i < 0 { fail Error.Bad } return i }
fn none() -> Error!void { fail Error.Bad }
fn main() {
    let h = read(7)
    print(h catch 5)
    print((h catch 1) != (h catch 2))
    print(read(-1) catch 42)
    none() catch print(3)
}
""")
        return checked(path)


class WasmCatchTests(unittest.TestCase):
    def test_artifacts_match(self):
        ordinary = DirectWasmBackend(program()).generate()[0]
        with pass_verify.verification("direct-wasm"):
            self.assertEqual(ordinary, DirectWasmBackend(program()).generate()[0])

    def test_held_result(self):
        original = body_verify.wasm_held_catch
        for fold in (False, True):
            def corrupt(fn, node, code, held, fallback=None):
                if fold == (fallback is None):
                    # Invert the failure probe or read the flag in the success arm.
                    code = code[:-1] + b"\x46" if fold else code[:-2] + bytes([held.code, 11])
                original(fn, node, code, held, fallback)

            with self.subTest(fold=fold), pass_verify.verification("direct-wasm"), \
                    patch.object(body_verify, "wasm_held_catch", corrupt), \
                    self.assertRaisesRegex(IRInvariantError, "Wasm catch sequencing"):
                DirectWasmBackend(program()).generate()

    def test_guard_and_void_arm(self):
        original = body_verify.wasm_catch
        for empty in (False, True):
            def corrupt(fn, node, code, source, index, offset, fallback, unwind, success, clear, owns):
                if empty == (success is None):
                    code = code[:-1] + b"\x05\x0b" if empty else code[:len(source)] + b"\x20" + code[len(source)+1:]
                original(fn, node, code, source, index, offset, fallback, unwind, success, clear, owns)

            with self.subTest(empty=empty), pass_verify.verification("direct-wasm"), \
                    patch.object(body_verify, "wasm_catch", corrupt), \
                    self.assertRaisesRegex(IRInvariantError, "Wasm catch sequencing"):
                DirectWasmBackend(program()).generate()

    def test_owner_clear_must_follow_branch(self):
        original = body_verify.wasm_catch

        def corrupt(fn, node, code, source, index, offset, fallback, unwind, success, clear, owns):
            if owns:
                self.assertTrue(clear)
                code = code[:-len(clear)-1] + clear + b"\x0b"
            original(fn, node, code, source, index, offset, fallback, unwind, success, clear, owns)

        with pass_verify.verification("direct-wasm"), patch.object(body_verify, "wasm_catch", corrupt), \
                self.assertRaisesRegex(IRInvariantError, "Wasm catch sequencing"):
            DirectWasmBackend(checked(Path(__file__).parent / "pass" / "view-catch-fallback.crk")).generate()

    def test_fallback_temporary_needs_an_unwind(self):
        original = MemoryEmitter.emit_unwind

        def corrupt(emitter, *args, **kwargs):
            if kwargs.get("edge") == "catch fallback":
                return b""
            return original(emitter, *args, **kwargs)

        with TemporaryDirectory() as folder, pass_verify.verification("direct-wasm"):
            path = Path(folder, "fallback.crk")
            path.write_text("""import "base:cleanup"
error Error { Bad = "bad" }
type Item { value: i32 }
impl cleanup.Cleanup for Item { fn cleanup(self: mut Self) { print(self.value) } }
fn make() -> Item { return Item { value: 7 } }
fn read() -> Error!i32 { fail Error.Bad }
fn main() { print(read() catch make().value) }
""")
            DirectWasmBackend(checked(path)).generate()
            with patch.object(MemoryEmitter, "emit_unwind", corrupt), \
                    self.assertRaisesRegex(IRInvariantError, "missing fallback owner cleanup"):
                DirectWasmBackend(checked(path)).generate()
