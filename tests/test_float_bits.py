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
    return
}
"""
EXPECTED = [str(struct.unpack("<Q", struct.pack("<d", v))[0]) for v in (0.1, -0.0, 1 / 3)]
EXPECTED.append(str(struct.unpack("<I", struct.pack("<f", 1.5))[0]))
# from_bits inverts to_bits, and a NaN keeps its payload through both.
EXPECTED += ["0.1", "1.5", "1.5", "9221120237041090561", "2143289345"]


class FloatBitsTests(unittest.TestCase):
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
