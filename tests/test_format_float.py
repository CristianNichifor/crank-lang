import math, random, struct, subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "examples" / "format-float.uni"


def sample_values():
    values = [0.0, -0.0, math.inf, -math.inf, math.nan, 5e-324, -5e-324,
              2.2250738585072014e-308, 2.225073858507201e-308, 1.7976931348623157e308,
              0.1, 0.3, 1 / 3, 1e15, 1e16, 1e-4, 1e-5, 1e22, 1e23, 2.0 ** 53, 9007199254740993.0]
    values += [float("1e%d" % p) for p in range(-323, 309, 17)]
    rng = random.Random(7)
    values += [struct.unpack("<d", struct.pack("<Q", rng.getrandbits(64)))[0] for _ in range(60)]
    values += [struct.unpack("<d", struct.pack("<Q", rng.getrandbits(52)))[0] for _ in range(20)]
    return values


class FormatFloatTests(unittest.TestCase):
    def test_direct_wasm_matches_python_repr(self):
        values = sample_values()
        data = b"".join(struct.pack("<d", v) for v in values)
        result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", "--backend", "direct-wasm", str(PROGRAM)],
                                input=data, capture_output=True, check=True, timeout=300)
        self.assertEqual(result.stdout.decode().splitlines(), [repr(v) for v in values])


if __name__ == "__main__":
    unittest.main()
