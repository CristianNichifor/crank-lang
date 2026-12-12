"""Direct Wasm erases the minted Host, for mut steps its cursor in place and
code point loops reuse the checked lead byte load."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.direct_wasm.direct_wasm_memory import erased_host_bindings
from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get, local_set, local_tee, memory_op
from crank_lang.backends.direct_wasm.wasm_code import decode, reuse_checked_byte_loads, LOCAL_GET
from tests.test_iteration import compile_file, kinds

ROOT = Path(__file__).resolve().parent
VOID = b"\x40"


def checked_byte(cursor, index, descriptor, value):
    return (local_get(cursor) + local_tee(index) + local_get(descriptor) + memory_op("i64.load", offset=8)
            + OP["i64.ge_u"] + OP["if"] + VOID + OP["unreachable"] + OP["end"]
            + local_get(descriptor) + memory_op("i32.load", offset=0) + local_get(index)
            + OP["i32.wrap_i64"] + OP["i32.add"] + memory_op("i32.load8_u", offset=0) + local_tee(value))


def two_blocks(between=b""):
    first = OP["block"] + b"\x7f" + checked_byte(0, 2, 1, 3) + OP["br"] + b"\x00" + OP["end"] + local_set(4)
    second = OP["block"] + b"\x7f" + checked_byte(0, 5, 1, 6) + OP["br"] + b"\x00" + OP["end"] + local_set(7)
    return first + between + second + OP["end"]


def byte_loads(code):
    return sum(1 for op, _, _ in decode(code) if op == 0x2d)


class ReuseCheckedByteLoadTests(unittest.TestCase):
    def test_second_block_reads_the_kept_byte(self):
        code = reuse_checked_byte_loads(two_blocks())
        self.assertEqual(byte_loads(code), 1)
        self.assertIn(local_get(3) + local_tee(6), code)

    def test_store_between_blocks_keeps_both_loads(self):
        store = local_get(1) + const(0, "i32") + memory_op("i32.store8", offset=0)
        self.assertEqual(byte_loads(reuse_checked_byte_loads(two_blocks(store))), 2)

    def test_cursor_write_between_blocks_keeps_both_loads(self):
        write = const(1, "i64") + local_set(0)
        self.assertEqual(byte_loads(reuse_checked_byte_loads(two_blocks(write))), 2)

    def test_loop_header_drops_the_fact(self):
        loop = OP["loop"] + VOID
        code = two_blocks(loop)[:-1] + OP["end"] + OP["end"]
        self.assertEqual(byte_loads(reuse_checked_byte_loads(code)), 2)


class LoweringTests(unittest.TestCase):
    def test_for_mut_advances_the_cursor_without_a_next_local(self):
        ir = compile_file(ROOT / "pass" / "iteration-for-mut.crk")
        names = set()
        def walk(node):
            if node.kind == "bind": names.add(node.value)
            for child in node.children: walk(child)
            for key in ("body", "else"):
                for child in node.attrs.get(key, []): walk(child)
        walk(ir.functions["scale"])
        self.assertFalse(any(name.endswith("_next") for name in names), names)
        self.assertNotIn("for", kinds(ir.functions["scale"], set()))

    def test_host_read_only_by_stdio_is_erased(self):
        ir = compile_file(ROOT / "pass" / "io-order.crk")
        self.assertEqual(len(erased_host_bindings(ir, ir.functions["main"])), 1)


if __name__ == "__main__":
    unittest.main()
