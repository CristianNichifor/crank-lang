import json, math, random, struct, subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "examples" / "format-float.crk"


def sample_values():
    values = [0.0, -0.0, math.inf, -math.inf, math.nan, 5e-324, -5e-324,
              2.2250738585072014e-308, 2.225073858507201e-308, 1.7976931348623157e308,
              0.1, 0.3, 1 / 3, 1e15, 1e16, 1e-4, 1e-5, 1e22, 1e23, 2.0 ** 53, 9007199254740993.0]
    values += [float("1e%d" % p) for p in range(-323, 309, 17)]
    rng = random.Random(7)
    values += [struct.unpack("<d", struct.pack("<Q", rng.getrandbits(64)))[0] for _ in range(60)]
    values += [struct.unpack("<d", struct.pack("<Q", rng.getrandbits(52)))[0] for _ in range(20)]
    return values


class Pow5TableTests(unittest.TestCase):
    def test_generated_tables_are_current(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools" / "gen_pow5_tables.py"), "--check"], timeout=60)
        self.assertEqual(result.returncode, 0, "run tools/gen_pow5_tables.py")


class FormatFloatTests(unittest.TestCase):
    def test_direct_wasm_matches_python_repr(self):
        values = sample_values()
        data = b"".join(struct.pack("<d", v) for v in values)
        result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", "direct-wasm", str(PROGRAM)],
                                input=data, capture_output=True, check=True, timeout=300)
        self.assertEqual(result.stdout.decode().splitlines(), [repr(v) for v in values])


def shortest_f32(bits):
    value = struct.unpack("<f", struct.pack("<I", bits))[0]
    if math.isnan(value): return "nan"
    if math.isinf(value) or value == 0: return repr(value)
    for digits in range(1, 10):
        text = "%.*e" % (digits - 1, value)
        try: packed = struct.pack("<f", float(text))
        except OverflowError: continue
        # A string of at most nine digits is also the shortest f64 text of
        # its own value, so repr lays it out the way the formatter does.
        if packed == struct.pack("<I", bits): return repr(float(text))
    raise AssertionError(bits)


class FloatTextMirrorTests(unittest.TestCase):
    """float_text mirrors core/format_float for the interpreter (and its tables' generator)."""

    def test_f64_mirror_matches_python_repr(self):
        sys.path.insert(0, str(ROOT))
        from crank_lang.interpreter.float_text import float_text
        for value in sample_values():
            self.assertEqual(float_text(value, 64), repr(value))

    def test_f32_mirror_matches_shortest_f32(self):
        sys.path.insert(0, str(ROOT))
        from crank_lang.interpreter.float_text import float_text
        rng = random.Random(13)
        for bits in [rng.getrandbits(32) for _ in range(500)] + [0x7f7fffff, 0x00000001, 0x80000000]:
            value = struct.unpack("<f", struct.pack("<I", bits))[0]
            self.assertEqual(float_text(value, 32), shortest_f32(bits))


    def test_js_host_mirror_matches_python_mirror(self):
        sys.path.insert(0, str(ROOT))
        from crank_lang.interpreter.float_text import float_text
        rng = random.Random(17)
        cases = [(64, rng.getrandbits(64)) for _ in range(400)] + [(32, rng.getrandbits(32)) for _ in range(400)]
        cases += [(64, struct.unpack("<Q", struct.pack("<d", v))[0]) for v in sample_values()]
        script = ("const {formatFloat} = await import(process.argv[1]);"
                  "const v = new DataView(new ArrayBuffer(8)); const out = [];"
                  "for (const [w, h] of JSON.parse(process.argv[2])) {"
                  " if (w === 32) { v.setUint32(0, Number(h)); out.push(formatFloat(v.getFloat32(0), 32)); }"
                  " else { v.setBigUint64(0, BigInt(h)); out.push(formatFloat(v.getFloat64(0), 64)); } }"
                  "console.log(out.join('\\n'));")
        result = subprocess.run(["node", "--input-type=module", "-e", script, (ROOT / "runtime/js/wasm-runtime.mjs").as_uri(),
                                 json.dumps([[w, str(b)] for w, b in cases])],
                                capture_output=True, text=True, check=True, timeout=120)
        expected = [float_text(struct.unpack("<f" if w == 32 else "<d",
                                             struct.pack("<I" if w == 32 else "<Q", b))[0], w) for w, b in cases]
        self.assertEqual(result.stdout.splitlines(), expected)


class FormatFloat32Tests(unittest.TestCase):
    def test_native_and_direct_wasm_print_shortest_f32(self):
        rng = random.Random(11)
        words = [struct.unpack("<I", struct.pack("<f", v))[0] for v in (0.1, 1.5, 16777216.0, 1e-45, 3.4028234663852886e38)]
        words += [0x80000000, 0x7f800000, 0xff800000, 0x7fc00000, 0x00800000, 0x7f7fffff]
        words += [rng.getrandbits(32) for _ in range(300)] + [rng.getrandbits(23) for _ in range(50)]
        data = b"".join(struct.pack("<I", w) for w in words)
        for backend in ("native", "direct-wasm"):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend,
                                         str(ROOT / "examples" / "format-float32.crk")],
                                        input=data, capture_output=True, check=True, timeout=300)
                self.assertEqual(result.stdout.decode().splitlines(), [shortest_f32(w) for w in words])


if __name__ == "__main__":
    unittest.main()
