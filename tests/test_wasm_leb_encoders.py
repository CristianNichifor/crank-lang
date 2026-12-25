"""Direct Wasm integer encoders: one-byte fast paths, the same bytes and the same errors."""
import contextlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.direct_wasm import wasm_code
from crank_lang.backends.shared import wasm_binary
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasm_binary import OP, Module
from tools.checks.conformance import checked

SOURCE = """import "base:mem"

type Point { x: i32, y: i32 }
type Row { id: u8, at: Point, values: [4]i32, wide: [3]u64 }

error Parse { Empty = "empty input", Digit = "not a digit" }

fn bump(total: mut i32, by: i32) { total += by }

fn sum(items: []i32) -> i32 {
    mut total = 0
    for x in items { total += x }
    return total
}

fn weigh(row: ref Row) -> i32 { return row.at.x + row.at.y + sum(row.values) + (row.wide[2] as i32) }

fn parse(bytes: []u8) -> Parse!u32 {
    if bytes.len == 0 { fail Parse.Empty }
    mut total: u32 = 0
    for byte in bytes {
        if byte < '0' or byte > '9' { fail Parse.Digit }
        total = total * 10 + (byte - '0') as u32
    }
    return total
}

fn mix(seed: u64) -> u64 {
    mut x = seed ^ 0x9E3779B97F4A7C15
    x = (x >> 30) ^ (x & 0xFFFFFFFF)
    x = x + 64 + 127 + 128 + 8191 + 8192 + 16383 + 16384 + 2147483647
    return x
}

fn low(value: i64) -> i64 { return value - 64 - 65 - 8192 - 8193 - 2147483648 }

fn main() -> mem.Error!i32 {
    mut heap = system_allocator()
    mut grown = try buffer.reserve(i32, mut heap, 2)
    try buffer.push(mut grown, 3)
    try buffer.push(mut grown, 4)
    mut row = Row { id: 7, at: Point { x: 1, y: 2 }, values: [4]i32 { 1, 2, 3, 4 }, wide: [3]u64 { 0, 0, 0 } }
    row.wide[2] = mix(3) & 1
    mut total = weigh(ref row) + sum(grown) + (parse(view("12")) catch 0) as i32
    bump(mut total, (low(9) & 1) as i32)
    print(total)
    return 0
}
"""


def plain_uleb(value):
    if type(value) is not int or value < 0:
        raise ValueError('Unsigned LEB128 requires a nonnegative integer')
    encoded = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        encoded.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(encoded)


def plain_sleb(value, bits=32):
    if type(bits) is not int or bits < 1:
        raise ValueError('Signed LEB128 requires a positive bit width')
    if type(value) is not int or not -(1 << (bits - 1)) <= value < (1 << (bits - 1)):
        raise ValueError(f'Value is outside signed {bits}-bit range')
    encoded = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        done = (value == 0 and not byte & 0x40) or (value == -1 and byte & 0x40)
        encoded.append(byte | (0 if done else 0x80))
        if done:
            return bytes(encoded)


# The encoders before the fast paths. Their globals are those of wasm_binary
# when their code runs in place of the current functions (plain_encoders).
def plain_u32(value):
    if type(value) is not int or not 0 <= value < 1 << 32:
        raise ValueError('Index or length must be an unsigned 32-bit integer')
    return uleb(value)  # noqa: F821


def plain_memory_op(name, alignment=0, offset=0):
    if name not in _MEMORY_ALIGNMENTS:  # noqa: F821
        raise ValueError(f'Not a load/store instruction: {name}')
    if type(alignment) is not int or not 0 <= alignment <= _MEMORY_ALIGNMENTS[name]:  # noqa: F821
        raise ValueError(f'Invalid alignment exponent for {name}: {alignment}')
    return OP[name] + _u32(alignment) + _u32(offset)  # noqa: F821


def plain_global_get(index): return OP['global.get'] + _u32(index)  # noqa: F821
def plain_global_set(index): return OP['global.set'] + _u32(index)  # noqa: F821
def plain_local_get(index): return OP['local.get'] + _u32(index)  # noqa: F821
def plain_local_set(index): return OP['local.set'] + _u32(index)  # noqa: F821
def plain_local_tee(index): return OP['local.tee'] + _u32(index)  # noqa: F821
def plain_call(index): return OP['call'] + _u32(index)  # noqa: F821


def plain_const(value, wasm_type):
    _type(wasm_type)  # noqa: F821
    if wasm_type in {'i32', 'i64'}:
        bits = 32 if wasm_type == 'i32' else 64
        if type(value) is not int or not -(1 << (bits - 1)) <= value < 1 << bits:
            raise ValueError(f'Constant is outside {wasm_type} signed/unsigned range')
        if value >= 1 << (bits - 1):
            value -= 1 << bits
        payload = sleb(value, bits)  # noqa: F821
    else:
        if type(value) not in (int, float):
            raise ValueError('Floating constant requires a number')
        try:
            payload = struct.pack('<f' if wasm_type == 'f32' else '<d', value)
        except (OverflowError, struct.error) as error:
            raise ValueError(f'Constant cannot be represented as {wasm_type}') from error
    return OP[wasm_type + '.const'] + payload


PLAIN = {"uleb": plain_uleb, "sleb": plain_sleb, "_u32": plain_u32, "memory_op": plain_memory_op,
         "global_get": plain_global_get, "global_set": plain_global_set, "local_get": plain_local_get,
         "local_set": plain_local_set, "local_tee": plain_local_tee, "call": plain_call, "const": plain_const}
CURRENT = {name: getattr(wasm_binary, name) for name in PLAIN}


@contextlib.contextmanager
def plain_encoders():
    """Run the plain code inside the current functions, wherever they were imported."""
    saved = {name: function.__code__ for name, function in CURRENT.items()}
    try:
        for name, function in CURRENT.items():
            function.__code__ = PLAIN[name].__code__
        yield
    finally:
        for name, function in CURRENT.items():
            function.__code__ = saved[name]


def outcome(function, *arguments):
    try:
        return function(*arguments)
    except (ValueError, TypeError) as error:
        return type(error).__name__, str(error)


class Text(str):
    pass


EDGES = sorted({edge + delta for bits in (0, 6, 7, 13, 14, 20, 21, 28, 31, 32, 35, 56, 63, 64, 70)
                for edge in (1 << bits, -(1 << bits)) for delta in (-2, -1, 0, 1)} | set(range(-200, 300)))
ODD = (True, False, None, 1.0, 0.5, "1", b"\x01", float("nan"), float("inf"), -0.0, 1e39)


class EncoderParityTests(unittest.TestCase):
    def same(self, name, *arguments):
        with plain_encoders():
            expected = outcome(CURRENT[name], *arguments)
        self.assertEqual(outcome(CURRENT[name], *arguments), expected, (name, arguments))
        return expected

    def test_unsigned_and_index_encodings(self):
        for value in (*EDGES, *ODD):
            for name in ("uleb", "_u32", "local_get", "local_set", "local_tee", "call", "global_get", "global_set"):
                self.same(name, value)
        for value in range(0, 1 << 16, 7):
            self.same("uleb", value)
        self.assertEqual(wasm_binary.uleb(624485), b"\xe5\x8e\x26")
        self.assertEqual(wasm_binary.uleb(1 << 70), b"\x80" * 10 + b"\x01")

    def test_signed_encodings_at_every_width(self):
        for bits in (1, 2, 6, 7, 8, 14, 15, 32, 33, 64, 0, -1, True, 32.0, None):
            for value in (*EDGES, *ODD):
                self.same("sleb", value, bits)
        for value in range(-(1 << 15), 1 << 15, 5):
            self.same("sleb", value)
        self.assertEqual(wasm_binary.sleb(-123456), b"\xc0\xbb\x78")
        self.assertEqual(wasm_binary.sleb(-(1 << 63), 64), b"\x80" * 9 + b"\x7f")

    def test_constants_of_every_type(self):
        for wasm_type in ("i32", "i64", "f32", "f64", "v128", "", None, 7, Text("i32"), Text("f64")):
            for value in (*EDGES, *ODD):
                self.same("const", value, wasm_type)
        # An unsigned bit pattern is the constant with the same bits.
        self.assertEqual(wasm_binary.const(0xffffffff, "i32"), wasm_binary.const(-1, "i32"))
        self.assertEqual(wasm_binary.const(0xffffffffffffffc0, "i64"), b"\x42\x40")
        self.assertEqual(wasm_binary.const(0, "f64"), b"\x44" + bytes(8))
        self.assertEqual(wasm_binary.const(-0.0, "f32"), b"\x43" + struct.pack("<f", -0.0))

    def test_memory_arguments(self):
        names = (*wasm_binary._MEMORY_ALIGNMENTS, "i32.add", "memory.copy", None, 7)
        for name in names:
            for alignment in (0, 1, 2, 3, 4, -1, True, 1.0, None):
                for offset in (0, 1, 8, 127, 128, 4096, 16383, 16384, (1 << 32) - 1, 1 << 32, -1, True, 2.0, None):
                    self.same("memory_op", name, alignment, offset)
        self.assertEqual(self.same("memory_op", "i64.load"), b"\x29\x00\x00")
        self.assertEqual(wasm_binary.memory_op("i64.store", 3, 200), b"\x37\x03\xc8\x01")

    def test_tables_hold_the_plain_one_byte_forms(self):
        self.assertEqual(wasm_binary._ONE_BYTE, tuple(plain_uleb(value) for value in range(128)))
        self.assertEqual([wasm_binary._ONE_BYTE[value & 0x7f] for value in range(-64, 64)],
                         [plain_sleb(value, 7) for value in range(-64, 64)])
        for name, limit in wasm_binary._MEMORY_ALIGNMENTS.items():
            self.assertEqual(wasm_binary._MEMORY_PREFIXES[name],
                             tuple(OP[name] + bytes((exponent,)) for exponent in range(limit + 1)))


class EncoderWorkTests(unittest.TestCase):
    def test_one_byte_operands_make_no_nested_encoder_call(self):
        """Deterministic work: a one-byte operand is a table read."""
        refuse = AssertionError("a one-byte operand needs no nested call")
        with mock.patch.object(wasm_binary, "uleb", side_effect=refuse), \
                mock.patch.object(wasm_binary, "_u32", side_effect=refuse), \
                mock.patch.object(wasm_binary, "sleb", side_effect=refuse), \
                mock.patch.object(wasm_binary, "_signed", side_effect=refuse), \
                mock.patch.object(wasm_binary, "_type", side_effect=refuse):
            code = (CURRENT["local_get"](0) + CURRENT["local_set"](127) + CURRENT["local_tee"](5)
                    + CURRENT["call"](100) + CURRENT["global_get"](0) + CURRENT["global_set"](1)
                    + CURRENT["memory_op"]("i64.load", 3, 8) + CURRENT["memory_op"]("i32.store8", offset=127)
                    + CURRENT["const"](-64, "i32") + CURRENT["const"](63, "i64"))
        self.assertEqual(code.hex(), "2000217f220510642300240129030" "83a007f4140423f")

    def test_wider_operands_take_the_checked_path_once(self):
        with mock.patch.object(wasm_binary, "uleb", wraps=CURRENT["uleb"]) as uleb, \
                mock.patch.object(wasm_binary, "_signed", wraps=wasm_binary._signed) as signed:
            code = (CURRENT["local_get"](128) + CURRENT["memory_op"]("i32.load", 2, 4096)
                    + CURRENT["const"](64, "i32") + CURRENT["const"](-65, "i64") + CURRENT["sleb"](1 << 20))
        self.assertEqual(code.hex(), "208001" "28028020" "41c000" "42bf7f" "8080c000")
        self.assertEqual((uleb.call_count, signed.call_count), (2, 3))


class ModuleParityTests(unittest.TestCase):
    def emit(self, ir, debug):
        wasm_code._DECODED.clear()
        backend = DirectWasmBackend(ir)
        if debug:
            backend.trap_reports = backend.line_table = True
        return backend.generate()

    def test_program_modules_match_the_plain_encoders(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(SOURCE)
            ir = checked(path)
            for debug in (False, True):
                with plain_encoders():
                    expected = self.emit(ir, debug)
                found = self.emit(ir, debug)
                self.assertEqual(found, expected, "debug" if debug else "release")
                self.assertEqual(found[0][:8], b"\x00asm\x01\x00\x00\x00")

    def test_section_layout_with_wide_indices_and_lengths(self):
        """Locals, calls, bodies and data on both sides of the one- and two-byte limits."""
        def build():
            module = Module()
            host = module.import_function("env", "host", ("i32",), None)
            module.declare_memory(2, export="memory")
            module.declare_global("i32", 65536)
            functions = [module.declare_function(("i32", "i64"), "i32", export=f"f{index}" if index % 50 == 0 else None)
                         for index in range(140)]
            for at, index in enumerate(functions):
                locals_ = ("i32",) * (at % 3 * 70) + ("i64",) * (at % 2) + ("f64", "i32")
                code = b"".join(wasm_binary.local_get(local) + OP["drop"] for local in range(0, len(locals_) + 2, 9))
                code += wasm_binary.const(at * 997 - 60000, "i32") + wasm_binary.call(host)
                code += wasm_binary.const(-(at << 40) + at, "i64") + OP["drop"]
                code += wasm_binary.local_get(0) + wasm_binary.memory_op("i32.load", 2, at * 131)
                code += wasm_binary.call(functions[-1 - at]) if at > 70 else wasm_binary.const(at - 64, "i32")
                code += OP["drop"] * (at > 70) + wasm_binary.global_get(0) + OP["i32.add"]
                module.define_function(index, locals_, code * (1 + at % 40), lines=[(0, "main.crk", at + 1)])
            module.add_data(65536, bytes(range(200)))
            module.add_data(65536 + 16384, b"x" * 127)
            module.set_debug_data({index: f"f{index}" for index in functions}, {functions[3]: {0: "a", 130: "b"}},
                                  {index: f"main.crk:{index}:1" for index in functions})
            return module.encode()
        with plain_encoders():
            expected = build()
        self.assertEqual(build(), expected)


if __name__ == "__main__":
    unittest.main()
