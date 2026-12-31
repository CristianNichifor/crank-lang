"""Direct Wasm emission fast paths: less repeated compiler work, the same module bytes."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm, direct_wasm_memory, wasm_code
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasm_binary import OP, const, local_get, local_set, local_tee, memory_op
from crank_lang.backends.direct_wasm.wasm_code import Unsupported, _leb, reuse_checked_byte_loads
from crank_lang.semantics.place_addresses import address_taken_bindings
from crank_lang.frontend.frontend import Fault, Ty
from tools.checks.conformance import checked

SOURCE = """import "base:mem"

type Point { x: i32, y: i32 }
type Row { id: u8, at: Point, values: [4]i32 }

fn bump(total: mut i32, by: i32) { total += by }

fn sum(items: []i32) -> i32 {
    mut total = 0
    for x in items { total += x }
    return total
}

fn weigh(row: ref Row) -> i32 { return row.at.x + row.at.y + sum(row.values) }

fn digits(bytes: []u8) -> i32 {
    mut count = 0
    mut i: usize = 0
    while i < bytes.len {
        if bytes[i] >= '0' and bytes[i] <= '9' { count += 1 }
        i += 1
    }
    return count
}

fn unused(row: Row) -> i32 { return row.id as i32 + row.values[1] }

fn main() -> mem.Error!i32 {
    mut heap = system_allocator()
    mut grown = try buffer.reserve(i32, mut heap, 2)
    try buffer.push(mut grown, 3)
    try buffer.push(mut grown, 4)
    let row = Row { id: 7, at: Point { x: 1, y: 2 }, values: [4]i32 { 1, 2, 3, 4 } }
    mut total = weigh(ref row) + sum(grown) + digits(view("a1b22c"))
    bump(mut total, 5)
    print(total)
    return total - 28
}
"""

VOID = b"\x40"


def reference_decode(code, structural=False):
    """The decoder before the one-byte fast paths: every immediate through _leb()."""
    if structural:
        raise AssertionError("the scalar reference has no structural mode")
    result, position, size = [], 0, len(code)
    try:
        while position < size:
            start = position
            op = code[position]
            position += 1
            immediate = None
            if 0x45 <= op <= 0xc4 or op in wasm_code._BARE:
                pass
            elif op in wasm_code._INDEXED:
                immediate, position = _leb(code, position)
            elif 0x28 <= op <= 0x3e:
                flags, position = _leb(code, position)
                if flags & 0x40:
                    _, position = _leb(code, position)
                _, position = _leb(code, position)
            elif op == 0x41 or op == 0x42:
                _, position = _leb(code, position)
            elif op in (wasm_code.BLOCK, wasm_code.LOOP, wasm_code.IF):
                if code[position] in wasm_code._BLOCKTYPES:
                    immediate = code[position]
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == 0x43:
                position += 4
            elif op == 0x44:
                position += 8
            elif op == 0x3f or op == 0x40:
                position += 1
            elif op == wasm_code.BR_TABLE:
                count, position = _leb(code, position)
                for _ in range(count + 1):
                    _, position = _leb(code, position)
            elif op == 0x11:
                _, position = _leb(code, position)
                _, position = _leb(code, position)
            elif op == 0x1c:
                count, position = _leb(code, position)
                position += count
            elif op == 0xfc:
                sub, position = _leb(code, position)
                op = 0xfc00 | sub
                if sub == 8:
                    _, position = _leb(code, position)
                    position += 1
                elif sub == 10:
                    position += 2
                elif sub == 11:
                    position += 1
                elif sub > 7:
                    raise Unsupported(f'Unsupported 0xfc instruction {sub}')
            else:
                raise Unsupported(f'Unsupported Wasm opcode 0x{op:02x}')
            result.append([op, immediate, code[start:position]])
    except IndexError:
        raise Unsupported('Truncated Wasm code') from None
    if position != size:
        raise Unsupported('Truncated Wasm code')
    return result


def outcome(decoder, code):
    try:
        return decoder(code)
    except Unsupported as error:
        return str(error)


def program(folder, source=SOURCE):
    path = Path(folder) / "main.crk"
    path.write_text(source)
    return checked(path)


def emit(ir, **options):
    wasm_code._DECODED.clear()
    backend = DirectWasmBackend(ir)
    for name, value in options.items():
        setattr(backend, name, value)
    return backend, backend.generate()


def checked_byte(cursor, index, descriptor, value, keep=local_tee):
    return (local_get(cursor) + local_tee(index) + local_get(descriptor) + memory_op("i64.load", offset=8)
            + OP["i64.ge_u"] + OP["if"] + VOID + OP["unreachable"] + OP["end"]
            + local_get(descriptor) + memory_op("i32.load", offset=0) + local_get(index)
            + OP["i32.wrap_i64"] + OP["i32.add"] + memory_op("i32.load8_u", offset=0) + keep(value))


class DecoderTests(unittest.TestCase):
    CASES = (
        local_get(0) + local_get(127) + local_get(128) + local_set(16384) + local_tee(300),
        const(0, "i32") + const(63, "i32") + const(64, "i32") + const(-1, "i32") + const(-65, "i32")
        + const(1 << 40, "i64") + const(-(1 << 62), "i64"),
        local_get(1) + memory_op("i64.load", offset=8) + local_get(1) + memory_op("i32.load", offset=4096)
        + local_get(1) + const(1, "i32") + memory_op("i32.store8", offset=127)
        + local_get(1) + const(1, "i32") + memory_op("i32.store", offset=128),
        # A memarg with a memory index (flag 0x40) and one with an overlong flags byte.
        local_get(0) + b"\x28\x42\x00\x08" + local_get(0) + b"\x28\x82\x00\x08",
        OP["block"] + VOID + local_get(0) + OP["br_if"] + b"\x00" + OP["call"] + b"\x80\x01" + OP["end"],
        OP["global.get"] + b"\x00" + OP["global.set"] + b"\xff\x01" + OP["br"] + b"\x85\x01",
        checked_byte(0, 2, 1, 3) + checked_byte(200, 201, 202, 203),
        b"\x20" + b"\x80" * 10 + b"\x00",  # overlong LEB128
        b"\xfd\x0c" + bytes(16),  # SIMD stays unsupported for the scalar decoder
    )

    def test_every_instruction_matches_the_plain_decoder(self):
        for code in self.CASES:
            self.assertEqual(outcome(wasm_code._decode, code), outcome(reference_decode, code), code.hex())

    def test_truncated_code_fails_the_same_way_at_every_cut(self):
        for code in self.CASES[:7]:
            for cut in range(len(code)):
                self.assertEqual(outcome(wasm_code._decode, code[:cut]), outcome(reference_decode, code[:cut]),
                                 (code.hex(), cut))

    def test_one_byte_immediates_make_no_leb_call(self):
        code = (local_get(1) + local_tee(2) + memory_op("i64.load", offset=8) + const(5, "i32")
                + OP["i32.add"] + local_set(3))
        with mock.patch.object(wasm_code, "_leb", side_effect=AssertionError("one byte needs no call")):
            decoded = wasm_code._decode(code)
        self.assertEqual(decoded, reference_decode(code))
        wide = local_get(128) + const(64, "i32") + memory_op("i32.load", offset=128)
        with mock.patch.object(wasm_code, "_leb", wraps=_leb) as leb:
            self.assertEqual(wasm_code._decode(wide), reference_decode(wide))
        self.assertEqual(leb.call_count, 3)


class CheckedByteLoadTests(unittest.TestCase):
    def test_code_without_the_trap_guard_is_returned_undecoded(self):
        code = local_get(0) + local_tee(2) + local_get(1) + memory_op("i64.load", offset=8) + OP["drop"] + OP["drop"]
        with mock.patch.object(wasm_code, "decode", side_effect=AssertionError("nothing to look for")):
            self.assertIs(reuse_checked_byte_loads(code), code)

    def test_only_a_local_get_is_matched_against_the_load(self):
        first = OP["block"] + b"\x7f" + checked_byte(0, 2, 1, 3) + OP["br"] + b"\x00" + OP["end"] + local_set(4)
        code = first + checked_byte(0, 5, 1, 6, keep=local_set) + OP["end"]
        gets = sum(1 for op, _, _ in wasm_code.decode(code) if op == wasm_code.LOCAL_GET)
        with mock.patch.object(wasm_code, "_checked_byte", wraps=wasm_code._checked_byte) as match:
            rewritten = reuse_checked_byte_loads(code)
        # The reused load is replaced by a read of the first byte; nothing else changes.
        self.assertEqual(rewritten, first + local_get(3) + local_set(6) + OP["end"])
        self.assertLessEqual(match.call_count, gets)

    def test_a_guard_without_a_checked_load_changes_nothing(self):
        code = (local_get(0) + local_get(1) + OP["i64.ge_u"] + OP["if"] + VOID + OP["unreachable"] + OP["end"]
                + checked_byte(0, 2, 1, 3)[:-2] + OP["drop"])
        self.assertIs(reuse_checked_byte_loads(code), code)


class CheckedTypeTests(unittest.TestCase):
    def backend(self, folder):
        backend = DirectWasmBackend(program(folder))
        backend.validate()
        return backend

    def test_a_repeated_request_walks_no_record_again(self):
        with tempfile.TemporaryDirectory() as folder:
            backend = self.backend(folder)
            node = backend.ir.functions["main"]
            row, grown = Ty("Row"), Ty("buffer", Ty("i32"))
            self.assertIn(row, backend._checked_types)
            with mock.patch.object(backend.layouts, "layout", side_effect=AssertionError("already accepted")):
                self.assertEqual(backend.type(row, node), "i32")
                backend.check_type(grown, node)
            # A type first seen now is checked in full and reuses the accepted record inside it.
            nested = Ty("array", Ty("array", row, 2), 2)
            self.assertNotIn(nested, backend._checked_types)
            with mock.patch.object(backend, "check_type", wraps=backend.check_type) as check:
                backend.check_type(nested, node)
            self.assertIn(nested, backend._checked_types)
            self.assertTrue(backend.memory and backend.needs_allocator)
            # The request, the inner array and Row: no field of the accepted record is visited.
            self.assertEqual([call.args[0] for call in check.call_args_list], [nested, nested.elem, row])

    def test_flags_rise_on_the_first_request_only(self):
        with tempfile.TemporaryDirectory() as folder:
            backend = self.backend(folder)
            node = backend.ir.functions["main"]
            backend._checked_types = set()
            backend.memory = backend.needs_allocator = False
            backend.check_type(Ty("Point"), node)
            self.assertTrue(backend.memory)
            self.assertFalse(backend.needs_allocator)
            backend.check_type(Ty("buffer", Ty("Point")), node)
            self.assertTrue(backend.needs_allocator)

    def test_a_rejected_type_is_rejected_again_with_the_same_message(self):
        with tempfile.TemporaryDirectory() as folder:
            backend = self.backend(folder)
            node = backend.ir.functions["main"]
            for bad in (Ty("Missing"), Ty("array", Ty("Missing"), 2), Ty("array", Ty("u8"), 1 << 32)):
                before = set(backend._checked_types)
                messages = []
                for _ in range(2):
                    with self.assertRaises(Fault) as raised:
                        backend.check_type(bad, node)
                    self.assertEqual(raised.exception.diagnostic.code, "W001")
                    messages.append(str(raised.exception))
                self.assertEqual(messages[0], messages[1])
                self.assertNotIn(bad, backend._checked_types)
                self.assertEqual(backend._checked_types - before, set() if bad.name != "array" or bad.elem.name != "u8" else set())

    def test_every_module_starts_with_no_accepted_type(self):
        with tempfile.TemporaryDirectory() as folder:
            backend = self.backend(folder)
            accepted = backend._checked_types
            self.assertTrue(accepted)
            backend._start(False)
            self.assertIsNot(backend._checked_types, accepted)
            self.assertEqual(backend._checked_types, set())
            self.assertFalse(backend.memory)
            other = DirectWasmBackend(program(folder))
            self.assertIsNot(other._checked_types, backend._checked_types)

    def test_a_backend_made_without_a_module_checks_in_full(self):
        bare = object.__new__(DirectWasmBackend)
        self.assertIsNone(bare._checked_types)


class FactBlockerTests(unittest.TestCase):
    def test_blockers_equal_the_persistent_query_and_skip_it_when_nothing_is_taken(self):
        seen, persistent = [], []
        real_generate = direct_wasm_memory.MemoryEmitter.generate

        def generate(emitter):
            seen.append((emitter.fn, emitter.backend.ir, emitter.address_taken, emitter.fact_blockers))
            return real_generate(emitter)

        def counted(fn, ir, persistent_query=False, **named):
            lasting = persistent_query or named.get("persistent", False)
            if lasting: persistent.append(fn.value)
            return address_taken_bindings(fn, ir, persistent=lasting)

        with tempfile.TemporaryDirectory() as folder:
            ir = program(folder)
            with mock.patch.object(direct_wasm_memory.MemoryEmitter, "generate", generate), \
                    mock.patch.object(direct_wasm_memory, "address_taken_bindings", counted):
                emit(ir)
        self.assertTrue(seen)
        taken_somewhere = [fn.value for fn, _, taken, _ in seen if taken]
        self.assertTrue(taken_somewhere)
        self.assertLess(len(taken_somewhere), len(seen))
        self.assertEqual(sorted(persistent), sorted(taken_somewhere))
        narrowed = 0
        for fn, fn_ir, taken, blockers in seen:
            self.assertEqual(taken, address_taken_bindings(fn, fn_ir))
            self.assertEqual(blockers, address_taken_bindings(fn, fn_ir, persistent=True), fn.value)
            narrowed += blockers != taken
        self.assertTrue(narrowed)  # a place lent with mut to a call is taken yet blocks no fact


class EmittedModuleTests(unittest.TestCase):
    def reference(self, ir, **options):
        """The module with every fast path of this file turned off."""
        real_start = DirectWasmBackend._start

        def start(backend, whole):
            real_start(backend, whole)
            backend._checked_types = None

        def decode_in_full(code, structural=False):
            return wasm_code._decode_fast(code, structural) if structural else reference_decode(code)

        with mock.patch.object(DirectWasmBackend, "_start", start), \
                mock.patch.object(wasm_code, "_decode_fast", wasm_code._decode, create=True), \
                mock.patch.object(wasm_code, "_decode", decode_in_full), \
                mock.patch.object(wasm_code, "_CHECKED_BYTE_GUARD", b""), \
                mock.patch.object(wasm_code, "_CHECKED_BYTE_ACCESS", b""):
            return emit(ir, **options)[1]

    def test_release_and_debug_modules_are_byte_identical(self):
        with tempfile.TemporaryDirectory() as folder:
            for options in ({}, {"trap_reports": True}, {"trap_reports": True, "line_table": True}):
                backend, (binary, manifest) = emit(program(folder), **options)
                expected, expected_manifest = self.reference(program(folder), **options)
                self.assertEqual(binary, expected, options)
                self.assertEqual(manifest, expected_manifest)
                self.assertTrue(backend._checked_types)
                # The module leaves the function out, and the diagnostic copy still emitted it.
                self.assertNotIn("unused", backend.ir.functions)
                self.assertIn("unused", backend.checked)

    def test_a_left_out_function_still_reports_its_unsupported_type(self):
        with tempfile.TemporaryDirectory() as folder:
            backend = DirectWasmBackend(program(folder))
            self.assertNotIn("unused", backend.ir.functions)
            backend.program.functions["unused"].attrs["params"][0].attrs["type"] = Ty("Missing")
            with self.assertRaises(Fault) as raised:
                backend.generate()
            self.assertEqual(raised.exception.diagnostic.code, "W001")
            self.assertIn("unsupported type Missing", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
