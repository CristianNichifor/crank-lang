"""Only a wrapping reduction over bytes can use the native byte sum."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import Node, Ty


class ByteSumTests(unittest.TestCase):
    def setUp(self):
        self.backend = object.__new__(CBackend)
        self.backend._native_simd = True
        self.backend.env = {"sum": "u_sum_3"}
        self.byte = Node("name", None, "b", attrs={"binding": 2, "resolved": Ty("u8")})
        self.total = Node("name", None, "sum", attrs={"binding": 1, "resolved": Ty("u64")})
        cast = Node("cast", None, children=[self.byte], attrs={"resolved": Ty("u64")})
        self.call = Node("call", None, children=[Node("name", None, "int.wrapping_add"), self.total, cast])
        self.store = Node("assign", None, "=", [self.total, self.call])
        source = Node("name", None, "data", attrs={"resolved": Ty("slice", Ty("u8"))})
        self.loop = Node("for", None, "b", [source], {"binding": 2, "body": [self.store], "mutable": False})

    def test_both_orders_and_scalar_modes(self):
        self.assertEqual(self.backend.wrapping_byte_sum(self.loop), "u_sum_3")
        self.call.children[1:] = reversed(self.call.children[1:])
        self.assertEqual(self.backend.wrapping_byte_sum(self.loop), "u_sum_3")
        self.backend.debug_lines = True
        self.assertIsNone(self.backend.wrapping_byte_sum(self.loop))
        self.backend.debug_lines = False
        self.backend._native_simd = False
        self.assertIsNone(self.backend.wrapping_byte_sum(self.loop))

    def test_no_aliases_waits_or_extra_effects(self):
        for attrs, key, value in ((self.loop.attrs, "mutable", True), (self.loop.attrs, "borrow_alias", True),
                                  (self.loop.attrs, "body", [self.store, self.store]),
                                  (self.store.attrs, "task_wait", ["pending"]),
                                  (self.call.attrs, "indirect", True), (self.byte.attrs, "binding", 3),
                                  (self.byte.attrs, "resolved", Ty("i8")), (self.total.attrs, "resolved", Ty("i64"))):
            with self.subTest(key=key):
                original = attrs.copy()
                attrs[key] = value
                self.assertIsNone(self.backend.wrapping_byte_sum(self.loop))
                attrs.clear()
                attrs.update(original)
        self.backend.env["sum"] = "(*arg_sum)"
        self.assertIsNone(self.backend.wrapping_byte_sum(self.loop))

    def test_different_operations_keep_the_scalar_loop(self):
        self.store.value = "+="
        self.assertIsNone(self.backend.wrapping_byte_sum(self.loop))
        self.store.value = "="
        self.call.children[0].value = "int.wrapping_mul"
        self.assertIsNone(self.backend.wrapping_byte_sum(self.loop))

    @unittest.skipUnless(shutil.which("clang") and platform.machine().lower() in {"x86_64", "amd64"}, "x64 Clang")
    def test_unaligned_prefixes_tails_and_wrap(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "sum.crk")
            source.write_text("""
fn total(data: []u8) -> u64 {
    mut sum: u64 = 18446744073709551615
    for byte in data { sum = int.wrapping_add(sum, byte as u64) }
    return sum
}
fn smaller(data: []u8) -> u32 {
    mut sum: u32 = 4294967295
    for byte in data { sum = int.wrapping_add(byte as u32, sum) }
    return sum
}
fn main() {
    mut bytes = [70]u8 { repeat 255 }
    bytes[0] = 0
    for end in 1..bytes.len + 1 {
        assert_equal(total(bytes[1..end]), int.wrapping_sub(((end - 1) as u64) * 255, 1))
        assert_equal(smaller(bytes[1..end]), int.wrapping_sub(((end - 1) as u32) * 255, 1))
    }
    // Distinct bytes expose a shift that retains the wrong side of an overlap.
    for i in 0..bytes.len { bytes[i] = (i + 1) as u8 }
    for start in 0..8 {
        for end in start..bytes.len + 1 {
            let count = (end - start) as u64
            let expected = count * ((start + end + 1) as u64) / 2
            assert_equal(total(bytes[start..end]), int.wrapping_sub(expected, 1))
            assert_equal(smaller(bytes[start..end]), int.wrapping_sub(expected as u32, 1))
        }
    }
}
""")
            out = Path(folder, "out")
            subprocess.run([sys.executable, Path(__file__).resolve().parents[1] / "crank", "build", source,
                            "--target", "native", "--release", "--native-artifact", "exe", "-o", out],
                           check=True, timeout=90)
            self.assertEqual((out / "module.c").read_text().count("__has_builtin(__builtin_ia32_psadbw128)"), 2)
            subprocess.run([out / host_target().program_name], check=True, timeout=30)
