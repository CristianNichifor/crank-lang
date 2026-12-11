"""f64_to_bits and f32_to_bits agree with IEEE 754 encodings on every backend."""
import struct, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = """fn main() -> void {
    print(f64_to_bits(0.1))
    print(f64_to_bits(-0.0))
    print(f64_to_bits(1.0 / 3.0))
    let small: f32 = 1.5 as f32
    print(f32_to_bits(small))
    return
}
"""
EXPECTED = [str(struct.unpack("<Q", struct.pack("<d", v))[0]) for v in (0.1, -0.0, 1 / 3)]
EXPECTED.append(str(struct.unpack("<I", struct.pack("<f", 1.5))[0]))


class FloatBitsTests(unittest.TestCase):
    def test_every_backend_returns_the_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "bits.uni"
            source.write_text(PROGRAM)
            for backend in ("interpreter", "native", "wasm", "direct-wasm"):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", "--backend", backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=300)
                    self.assertEqual(result.stdout.splitlines()[:4], EXPECTED)

    def test_rejects_a_non_float_operand(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "bad.uni"
            source.write_text("fn main() -> void {\n    print(f64_to_bits(1 as u64))\n    return\n}\n")
            result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", str(source)],
                                    capture_output=True, text=True, timeout=300)
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
