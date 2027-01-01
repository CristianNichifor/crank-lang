"""Access checks and unsupported Wasm lowering for optional file operations."""
import unittest
from types import SimpleNamespace

from crank_lang.backends.direct_wasm.direct_wasm import IO_INTRINSICS
from crank_lang.backends.direct_wasm.direct_wasm_io import FILE_IMPORTS, OP, const, emit_io
from crank_lang.frontend import frontend
from crank_lang.frontend.builtin_registry import having
from crank_lang.semantics.host_uses import HOST_FUNCTIONS


class OptionalSyncTests(unittest.TestCase):
    operations = {"host_file_writeback": (3, 5, 7), "host_file_sync_data": (3,)}

    def test_reserved_file_effects(self):
        for name, args in self.operations.items():
            with self.subTest(name=name):
                self.assertIn(name, having("profile_host"))
                self.assertIn(name, having("io"))
                self.assertEqual(HOST_FUNCTIONS[name], "files")
                call = name + "(" + ", ".join(map(str, args)) + ")"
                *_, diagnostics = frontend.compile_source("fn main() { print(" + call + ") }")
                self.assertEqual([d.code for d in diagnostics], ["E204"])

    def test_direct_wasm_evaluates_arguments_without_new_imports(self):
        backend = SimpleNamespace(ir=SimpleNamespace(call_parts=lambda node: node))
        for name, args in self.operations.items():
            with self.subTest(name=name):
                self.assertIn(name, IO_INTRINSICS)
                self.assertNotIn(name, FILE_IMPORTS)
                operands = {arg: const(arg, "i32" if i == 0 else "i64") for i, arg in enumerate(args)}
                emitter = SimpleNamespace(backend=backend, expr=operands.__getitem__)
                code = emit_io(emitter, (name, args))
                self.assertEqual(code, b"".join(v + OP["drop"] for v in operands.values()) + const(-13, "i32"))
