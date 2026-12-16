"""f64_to_bits, f32_to_bits and their from_bits inverses agree with IEEE 754 encodings on every backend."""
import struct, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = """fn main() -> void {
    print(f64_to_bits(0.1))
    print(f64_to_bits(-0.0))
    print(f64_to_bits(1.0 / 3.0))
    let small: f32 = 1.5 as f32
    print(f32_to_bits(small))
    print(f64_from_bits(f64_to_bits(0.1)))
    print(f64_from_bits(4609434218613702656))
    print(f32_from_bits(f32_to_bits(small)))
    print(f64_to_bits(f64_from_bits(9221120237041090561)))
    print(f32_to_bits(f32_from_bits(2143289345 as u32)))
    let signalling: f32 = f32_from_bits(2139095041 as u32)
    print(f32_to_bits(signalling))
    print(f32_to_bits(f32_from_bits(4286578689 as u32)))
    print(f64_to_bits(f64_from_bits(9218868437227405313)))
    return
}
"""
EXPECTED = [str(struct.unpack("<Q", struct.pack("<d", v))[0]) for v in (0.1, -0.0, 1 / 3)]
EXPECTED.append(str(struct.unpack("<I", struct.pack("<f", 1.5))[0]))
# from_bits inverts to_bits, and a NaN keeps its payload through both.
EXPECTED += ["0.1", "1.5", "1.5", "9221120237041090561", "2143289345"]
# A signalling NaN is not quieted, through a binding either.
EXPECTED += ["2139095041", "4286578689", "9218868437227405313"]


# A signalling f32 NaN stored in a record field, an array, a slice and a buffer element.
STORED = """type Pair { first: f32, second: f32 }
fn first(items: []f32) -> f32 { return items[0] }
fn main() {
    let signalling: f32 = f32_from_bits(2139095041 as u32)
    let pair = Pair { first: signalling, second: 1.5 as f32 }
    print(f32_to_bits(pair.first))
    mut cells: [2]f32 = [2]f32 { signalling, signalling }
    print(f32_to_bits(cells[1]))
    cells[0] = f32_from_bits(4286578689 as u32)
    print(f32_to_bits(cells[0]))
    print(f32_to_bits(first(cells[0..2])))
    mut heap = system_allocator()
    mut values = buffer_reserve(f32, mut heap, 2) catch { return }
    buffer_push(mut values, signalling) catch { return }
    print(f32_to_bits(values[0]))
    print(f32_to_bits(first(values[0..1])))
    let copy = pair
    print(f32_to_bits(copy.first))
}
"""
STORED_EXPECTED = ["2139095041", "2139095041", "4286578689", "4286578689", "2139095041", "2139095041", "2139095041"]


# The same NaN as an enum payload and as a capture of a borrowed and of an arena closure.
CARRIED = """import "base:mem"
enum Cell { Empty, Full(f32) }
fn bits_of(cell: Cell) -> u32 {
    match cell {
        Cell.Empty { return 0 }
        Cell.Full(value) { return f32_to_bits(value) }
    }
}
fn call(read: ref fn() -> u32) -> u32 { return read() }
fn reader(space: mut Arena, value: f32) -> mem.ArenaError!own fn(u32) -> u32 {
    let made = closure_in(mut space, fn[copy value](extra: u32) -> u32 { return f32_to_bits(value) + extra })
    return try move made
}
fn held(value: f32) -> mem.ArenaError!u32 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 64)
    let read = try reader(mut space, value)
    return read(0)
}
fn main() {
    let signalling: f32 = f32_from_bits(2139095041 as u32)
    let cell = Cell.Full(signalling)
    print(bits_of(cell))
    print(call(fn[copy signalling]() -> u32 { return f32_to_bits(signalling) }))
    print(held(signalling) catch 0)
}
"""


class FloatBitsTests(unittest.TestCase):
    def test_a_carried_signalling_nan_keeps_its_bits(self):
        # Also the arena provenance pass, which only runs where a program holds an arena.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "carried.crk"
            source.write_text(CARRIED)
            for backend in ("interpreter", "native", "wasm", "direct-wasm"):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=300)
                    self.assertEqual(result.stdout.splitlines()[:3], ["2139095041"] * 3)

    def test_a_stored_signalling_nan_keeps_its_bits(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "stored.crk"
            source.write_text(STORED)
            for backend in ("interpreter", "native", "wasm", "direct-wasm"):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=300)
                    self.assertEqual(result.stdout.splitlines()[:len(STORED_EXPECTED)], STORED_EXPECTED)

    def test_every_backend_returns_the_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "bits.crk"
            source.write_text(PROGRAM)
            for backend in ("interpreter", "native", "wasm", "direct-wasm"):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=300)
                    self.assertEqual(result.stdout.splitlines()[:len(EXPECTED)], EXPECTED)

    def test_rejects_a_non_float_operand(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "bad.crk"
            source.write_text("fn main() -> void {\n    print(f64_to_bits(1 as u64))\n    return\n}\n")
            result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", str(source)],
                                    capture_output=True, text=True, timeout=300)
            self.assertNotEqual(result.returncode, 0)

    def test_from_bits_rejects_a_float_operand(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, operand in (("f64_from_bits", "1.5"), ("f32_from_bits", "1 as u64")):
                with self.subTest(name=name):
                    source = Path(directory) / "bad.crk"
                    source.write_text(f"fn main() -> void {{\n    print({name}({operand}))\n    return\n}}\n")
                    result = subprocess.run([sys.executable, str(ROOT / "crank"), "check", str(source)],
                                            capture_output=True, text=True, timeout=300)
                    self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
