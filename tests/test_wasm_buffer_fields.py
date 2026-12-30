"""Loop-invariant mutable Buffer descriptors retain checked indexed writes."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory, index_audit
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import decode, LOOP as WASM_LOOP
from crank_lang.backends.shared.wasm_binary import OP
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
from tools.checks.conformance import checked


def program(body, extra=""):
    with TemporaryDirectory() as work:
        path = Path(work) / "buffer.crk"
        path.write_text(f"""import "base:mem"
{extra}
fn scatter(values: mut Buffer(u32), at: usize) -> mem.Error!void {{
    {body}
}}
export extern "C" fn entry(at: usize) -> u32 {{
    mut heap = system_allocator()
    mut values = buffer(u32, mut heap, 5) catch return 0
    scatter(mut values, at) catch return 0
    return values[0]
}}
""")
        return checked(path)


LOOP = "for i in 0..5 { values[at] = int.wrapping_add(i as u32, 1) }"


def emit(ir):
    backend = DirectWasmBackend(ir)
    backend.trap_reports = True
    return backend.generate()


class BufferFields(unittest.TestCase):
    def test_bulk_copy_uses_the_same_buffer_descriptor_as_indexing(self):
        ir = program("mut i: usize = 0 while i < values.len { values[i] = values[i] i += 1 }")
        observed = []
        copy = memory.MemoryEmitter.copy_rounds

        def record(emitter, node):
            code = copy(emitter, node)
            if code and emitter.fn.value == "scatter":
                key = emitter.params[0].attrs["binding"]
                observed.append(emitter.buffer_fields[key])
            return code

        with patch.object(memory.MemoryEmitter, "copy_rounds", record), pass_verify.verification("direct-wasm"):
            audited = emit(ir)
        self.assertTrue(observed)
        self.assertEqual(audited, emit(ir))

    def test_scatter_caches_fields_but_retains_guard(self):
        ir = program(LOOP)
        observed = []
        original = index_audit.retained

        def check(emitter, node, *args, **kwargs):
            if emitter.fn.value == "scatter":
                key = emitter.params[0].attrs["binding"]
                self.assertNotIn(key, emitter.slice_fields)
                self.assertEqual(kwargs.get("fields"), emitter.buffer_fields[key])
                observed.append(key)
            return original(emitter, node, *args, **kwargs)

        with patch.object(index_audit, "retained", check), pass_verify.verification("direct-wasm"):
            actual = emit(ir)
        self.assertTrue(observed)
        self.assertEqual(actual, emit(ir))

    def test_loads_move_before_loop_but_guard_and_write_stay_inside(self):
        ir = program("while at < values.len { values[at] = 4 break }")
        observed = []
        generate = memory.MemoryEmitter.generate

        def record(emitter):
            code = generate(emitter)
            if emitter.fn.value == "scatter":
                ops = [op for op, _, _ in decode(code)]
                loop = ops.index(WASM_LOOP)
                loads = [i for i, op in enumerate(ops) if op in (0x28, 0x29)]
                self.assertLess(loop, ops.index(OP["i64.ge_u"][0]))
                self.assertLess(loop, ops.index(0x36))  # i32.store
                observed.append((sum(i < loop for i in loads), sum(i > loop for i in loads)))
            return code

        with patch.object(memory.MemoryEmitter, "generate", record):
            emit(ir)
            with patch.object(memory, "cacheable_buffer_parameter", return_value=False):
                emit(ir)
        self.assertEqual(observed, [(2, 0), (0, 3)])

    def test_fallbacks(self):
        cases = [
            ("values[at] = 4", ""),
            (LOOP + " let why = mem.Error.OutOfMemory fail why", ""),
            (LOOP + " try buffer.push(mut values, 1)", ""),
            (LOOP + " change(mut values)", "fn change(items: mut Buffer(u32)) { items[0] = 3 }"),
            (LOOP + " let alias = view(values) assert(alias.len > 0)", ""),
        ]
        for body, extra in cases:
            with self.subTest(body=body):
                ir = program(body, extra)
                expected = emit(ir)
                with patch.object(memory, "cacheable_buffer_parameter", return_value=False):
                    self.assertEqual(expected, emit(ir))

    def test_constant_error_exit_keeps_cache_and_checked_store(self):
        ir = program("""for i in 0..5 {
            if i == at { fail mem.Error.OutOfMemory }
            values[at] = int.wrapping_add(i as u32, 1)
        }""")
        observed = []
        retained = index_audit.retained

        def check(emitter, node, *args, **kwargs):
            if emitter.fn.value == "scatter":
                observed.append(kwargs.get("fields") is not None)
            return retained(emitter, node, *args, **kwargs)

        with patch.object(index_audit, "retained", check), pass_verify.verification("direct-wasm"):
            cached = emit(ir)
            with patch.object(memory, "cacheable_buffer_parameter", return_value=False):
                uncached = emit(ir)
        self.assertEqual(observed, [True, False])
        self.assertNotEqual(cached, uncached)
        self.assertEqual(cached, emit(ir))

    def test_address_taken_blocks_hoisting(self):
        ir = program(LOOP)
        original = memory.address_taken_bindings

        def taken(fn, *args, **kwargs):
            found = original(fn, *args, **kwargs)
            if fn.value == "scatter":
                found.add(fn.attrs["params"][0].attrs["binding"])
            return found

        with patch.object(memory, "cacheable_buffer_parameter", return_value=False):
            uncached = emit(ir)
        self.assertNotEqual(emit(ir), uncached)
        with patch.object(memory, "address_taken_bindings", taken):
            self.assertEqual(emit(ir), uncached)

    def test_reject_modified_fields(self):
        original = memory.MemoryEmitter.cached_descriptor

        def swapped(emitter, source, ty):
            fields = original(emitter, source, ty)
            return fields[::-1] if ty.name == "buffer" and fields else fields

        with patch.object(memory.MemoryEmitter, "cached_descriptor", swapped), \
             pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "another descriptor"):
            emit(program(LOOP))
