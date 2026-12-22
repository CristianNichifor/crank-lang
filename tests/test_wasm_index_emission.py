"""Reject changed instruction fragments after bounds reasoning has completed."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_binary import const, OP
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


def program(body):
    with TemporaryDirectory() as work:
        path = Path(work) / "index.crk"
        path.write_text(f"""fn read(s: []u8, i: usize) -> u8 {{ while i > s.len {{ return 0 }} {body} }}
export extern "C" fn entry(i: usize) -> u8 {{ return read("abc", i) }}
""")
        return checked(path)


def emit(ir):
    backend = DirectWasmBackend(ir)
    backend.trap_reports = True
    return backend.generate()


ARRAY = "let a = [3]u8 { 1, 2, 3 } return a[i]"


class IndexEmissionTests(unittest.TestCase):
    def test_artifacts_match(self):
        for body in ("return s[i]", "if i < s.len { return s[i] } return 0", ARRAY,
                     "let a = [3]u8 { 1, 2, 3 } return a[1]"):
            with self.subTest(body=body):
                ir = program(body)
                expected = emit(ir)
                with pass_verify.verification("direct-wasm"):
                    self.assertEqual(expected, emit(ir))

    def test_omitted_guard(self):
        original = memory.trap_if

        def missing(condition, *args):
            if condition.endswith(OP["i64.ge_u"]):
                return b""
            return original(condition, *args)

        for body in ("return s[i]", ARRAY):
            with self.subTest(body=body), patch.object(memory, "trap_if", missing), \
                 pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "retained index guard"):
                emit(program(body))

    def test_changed_trap_report(self):
        with patch.object(memory.MemoryEmitter, "index_trap", return_value=OP["unreachable"]), \
             pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "missing index trap"):
            emit(program("return s[i]"))

    def test_forged_proof_and_replaced_bytes(self):
        original = memory.MemoryEmitter.proven_index

        def swapped(emitter, source, index):
            original(emitter, source, index)
            return const(99, "i64")

        for body in ("return s[i]", "if i < s.len { return s[i] } return 0"):
            with self.subTest(body=body), patch.object(memory.MemoryEmitter, "proven_index", swapped), \
                 pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "matching proof bytes"):
                emit(program(body))

    def test_unjustified_array_access(self):
        with patch.object(memory.MemoryEmitter, "proven_array_index", return_value=const(0, "i64")), \
             pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "matching proof bytes"):
            emit(program(ARRAY))

    def test_wrong_address_stride(self):
        original = memory.indexed_offset
        for body in ("return s[i]", "if i < s.len { return s[i] } return 0", ARRAY):
            with self.subTest(body=body), patch.object(memory, "indexed_offset", lambda idx, size: original(idx, size + 1)), \
                 pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "element address"):
                emit(program(body))

    def test_cache_origin(self):
        original = memory.MemoryEmitter.cached_slice

        def swapped(emitter, source):
            fields = original(emitter, source)
            return fields[::-1] if fields else None

        with patch.object(memory.MemoryEmitter, "cached_slice", swapped), \
             pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "another descriptor"):
            emit(program("return s[i]"))

    def test_mutable_parameter_cache_loads_from_incoming_descriptor(self):
        # The local descriptor is a copy. Setup reads data and length directly
        # from the incoming parameter before the function body can mutate it.
        path = Path(__file__).parent / "pass" / "closure-short.crk"
        expected = emit(checked(path))
        with pass_verify.verification("direct-wasm"):
            self.assertEqual(expected, emit(checked(path)))
