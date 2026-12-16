import random, struct, subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "examples" / "core-float.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")


def f32(value):
    try: return struct.unpack("<f", struct.pack("<f", value))[0]
    except OverflowError: return float("inf") if value > 0 else float("-inf")


def exact(value): return value


def tree(terms, rounded):
    """The order of core/float.crk: a balanced tree over runs of at most 128."""
    if len(terms) > 128:
        half = len(terms) // 16 * 8
        return rounded(tree(terms[:half], rounded) + tree(terms[half:], rounded))
    lanes = [0.0] * 8
    full = len(terms) - len(terms) % 8
    for start in range(0, full, 8):
        for lane in range(8): lanes[lane] = rounded(lanes[lane] + terms[start + lane])
    pairs = [rounded(lanes[k] + lanes[k + 1]) for k in range(0, 8, 2)]
    total = rounded(rounded(pairs[0] + pairs[1]) + rounded(pairs[2] + pairs[3]))
    for term in terms[full:]: total = rounded(total + term)
    return total


def model_sum(values, rounded): return tree(values, rounded)


def model_dot(left, right, rounded): return tree([rounded(a * b) for a, b in zip(left, right)], rounded)


def bits64(value): return struct.unpack("<Q", struct.pack("<d", value))[0]


def bits32(value): return struct.unpack("<I", struct.pack("<f", value))[0]


def records():
    rng = random.Random(11)
    lengths = list(range(0, 41)) + [63, 64, 65, 127, 128, 129, 136, 255, 256, 257, 1000, 4097]
    return [[(rng.getrandbits(32), rng.getrandbits(32)) for _ in range(n)] for n in lengths]


def encode(all_records):
    return b"".join(struct.pack("<I", len(r)) + b"".join(struct.pack("<II", h, l) for h, l in r) for r in all_records)


def expected(all_records):
    lines = []
    for record in all_records:
        wide = [(high - 2147483648.0) / ((low & 65535) + 1.0) for high, low in record]
        narrow = [f32(v) for v in wide]
        half = len(record) // 2
        lines.append(str(bits64(model_sum(wide, exact))))
        lines.append(str(bits64(model_dot(wide[:half], wide[half:half * 2], exact))))
        lines.append(str(bits32(model_sum(narrow, f32))))
        lines.append(str(bits32(model_dot(narrow[:half], narrow[half:half * 2], f32))))
    return lines


def run(backend, data):
    result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--steps", "5000000", "--backend", backend, str(PROGRAM)],
                            input=data, capture_output=True, check=True, timeout=600)
    return result.stdout.decode().splitlines()


class FloatSumModelTests(unittest.TestCase):
    def test_tree_order_is_not_left_to_right(self):
        # 2^53 absorbs each lone 1.0; the lane tree adds two of them first.
        values = [9007199254740992.0, 1.0, 1.0, 1.0] + [0.0] * 4
        running = 0.0
        for value in values: running += value
        self.assertEqual(running, 9007199254740992.0)
        self.assertEqual(model_sum(values, exact), 9007199254740994.0)

    def test_empty_and_negative_zero(self):
        self.assertEqual(bits64(model_sum([], exact)), 0)
        self.assertEqual(bits64(model_sum([-0.0], exact)), 0)


class FloatSumBackendTests(unittest.TestCase):
    def test_every_backend_matches_the_model(self):
        all_records = records()
        data, want = encode(all_records), expected(all_records)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.assertEqual(run(backend, data), want)


if __name__ == "__main__":
    unittest.main()
