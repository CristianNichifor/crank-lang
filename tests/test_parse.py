"""core/parse agrees with an exact oracle, and costs nothing it does not use."""
import random, struct, subprocess, sys, tempfile, unittest
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLOATS = ROOT / "tests" / "fixtures" / "parse-floats.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")
# Significand bits, smallest exponent, infinity.
F64 = (53, -1074, 2047 << 52)
F32 = (24, -149, 255 << 23)


def nearest_bits(text, form, above="Error.NumberOutOfRange"):
    """The IEEE bits text rounds to, by exact rational arithmetic, or above where no finite value is near enough."""
    width, lowest, infinity = form
    sign = 1 << (63 if width == 53 else 31) if text[0] == "-" else 0
    # An exact power this large would never finish.
    if "e-999999" in text or text.startswith("0e"): return sign
    value = abs(Fraction(text))
    if value == 0: return sign
    exponent = value.numerator.bit_length() - value.denominator.bit_length()
    if value < Fraction(2) ** exponent: exponent -= 1
    unit = max(exponent - width + 1, lowest)
    bits = round(value / Fraction(2) ** unit) + ((unit - lowest) << (width - 1))
    return above if bits >= infinity else sign + bits


def expected(texts):
    lines = []
    for text in texts:
        for form in (F64, F32):
            lines.append(str(nearest_bits(text, form)))
            if lines[-1].startswith("Error"): break
    return lines


def midpoint_texts(bits, form):
    """The exact decimal between two neighbouring floats, and one just either side."""
    width, lowest, _ = form
    field = bits >> (width - 1)
    unit = lowest + max(field, 1) - 1
    digits = bits & ((1 << (width - 1)) - 1) | (1 << (width - 1) if field else 0)
    middle = (2 * digits + 1) * Fraction(2) ** (unit - 1)
    if middle.denominator == 1:
        text = str(middle.numerator) + ".0"
    else:
        places = middle.denominator.bit_length() - 1
        text = str(middle.numerator * 5 ** places).rjust(places + 1, "0")
        text = text[:-places] + "." + text[-places:]
    below = text.rstrip("0") if "." in text else text
    if below.endswith("."): below = str(int(below[:-1]) - 1) + ".9"
    else: below = below[:-1] + str(int(below[-1]) - 1) + "9"
    return [text, text + "0" * 800 + "1", below + "9" * 30]


def cases(count, seed):
    rng = random.Random(seed)
    texts = ["0e999999999999999999999", "1e-999999999999999999999", "0", "-0", "0.0", "-0.0e5", "5e-324", "2.4703282292062327e-324",
             "2.4703282292062328e-324", "1.7976931348623157e308", "1.7976931348623158e308", "1.7976931348623159e308", "1e309",
             "3.4028235e38", "3.4028236e38", "1e-45", "7e-46", "9007199254740993", "9007199254740993.00000000000000000000001",
             "0." + "0" * 400 + "1e401", "1" + "0" * 400 + "e-400", "123456789012345678901234567890", "8.5e-342", "9999999999999999999e-342",
             "2.2250738585072011e-308", "2.2250738585072014e-308", "6250000000000000000000000000000000e-33", "+1.5E+3", "007.50"]
    for _ in range(count):
        kind = rng.randrange(6)
        if kind == 0: text = repr(struct.unpack("<d", struct.pack("<Q", rng.randrange(F64[2])))[0])
        elif kind == 1: text = f"{rng.randrange(10 ** rng.randrange(1, 20))}e{rng.randrange(-345, 310)}"
        elif kind == 2: text = f"{rng.randrange(10 ** 6)}.{rng.randrange(10 ** rng.randrange(1, 40))}"
        elif kind == 3: text = f"{rng.randrange(10 ** rng.randrange(19, 60))}e{rng.randrange(-390, 260)}"
        elif kind == 4: text = rng.choice(midpoint_texts(rng.randrange(F64[2]), F64))
        else: text = rng.choice(midpoint_texts(rng.randrange(F32[2]), F32))
        texts.append(("-" if rng.random() < 0.3 else "") + text)
    return texts


def run(backend, source, text=""):
    budget = ["--steps", "100000000"] if backend == "interpreter" else []
    # The fixture splits bytes at LF. Text mode inserts CR on Windows.
    result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend, *budget, str(source)],
                            input=text.encode("ascii"), capture_output=True, timeout=300, check=True)
    return result.stdout.decode("ascii").splitlines()


class ParseTests(unittest.TestCase):
    def check_floats(self, backend, count, seed):
        texts = cases(count, seed)
        want = expected(texts)
        got = run(backend, FLOATS, "".join(text + "\n" for text in texts))
        self.assertEqual(got[:len(want)], want)

    def test_floats_round_exactly_when_compiled(self):
        for backend in BACKENDS[1:]:
            with self.subTest(backend=backend): self.check_floats(backend, 4000, 5)

    def test_floats_round_exactly_in_the_interpreter(self):
        self.check_floats("interpreter", 60, 6)

    def module(self, program, *options):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "main.crk"
            source.write_text('import "core:parse"\n' + program)
            subprocess.run([sys.executable, str(ROOT / "crank"), "build", "--target", "wasm", *options, "-o", directory, str(source)],
                           check=True, capture_output=True, timeout=300)
            return (Path(directory) / "module.wasm").read_bytes()

    def test_only_float_programs_carry_the_tables(self):
        # Clang drops unused functions by itself; Direct Wasm is told to.
        sys.path.insert(0, str(ROOT))
        from crank_lang.interpreter.float_text import POW5_INVERSE
        entry = struct.pack("<Q", POW5_INVERSE[1] & (1 << 64) - 1)
        for ty, present in (("i64", False), ("bool", False), ("f32", True)):
            with self.subTest(type=ty):
                program = f'fn main() {{\n    parse.value({ty}, view("1")) catch |e| {{\n        print(error_name(e))\n        return\n    }}\n}}\n'
                self.assertEqual(entry in self.module(program, "--wasm-backend", "direct"), present)

    def test_decimal_detail_needs_no_allocator_or_message_table(self):
        program = """
export extern "C" fn parse_unsigned(text: []u8, limit: u64) -> u64 {
    mut detail = parse.DecimalDetail { offset: 0, found: 0, at_end: false }
    return parse.unsigned_decimal(text, limit, mut detail) catch |why| {
        return detail.offset as u64
    }
}

export extern "C" fn parse_signed(text: []u8, lower: i64, upper: i64) -> i64 {
    mut detail = parse.DecimalDetail { offset: 0, found: 0, at_end: false }
    return parse.signed_decimal(text, lower, upper, mut detail) catch |why| {
        return detail.offset as i64
    }
}
"""
        for backend in ("clang", "direct"):
            with self.subTest(backend=backend):
                module = self.module(program, "--profile", "freestanding", "--wasm-backend", backend)
                self.assertIn(b"parse_signed", module)
                self.assertIn(b"parse_unsigned", module)
                self.assertNotIn(b"bad character", module)
                self.assertNotIn(b"value out of range", module)

    def test_parsing_never_allocates(self):
        # The freestanding profile rejects every allocation.
        program = ('export fn read() -> i32 {\n'
                   '    let whole = parse.value(i32, view("12")) catch 0\n'
                   '    return whole + ((parse.value(f64, view("9007199254740993.0")) catch 0.0) / 1e15) as i32\n}\n')
        self.assertTrue(self.module(program, "--profile", "freestanding"))


if __name__ == "__main__":
    unittest.main()
