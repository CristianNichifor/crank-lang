"""What printing a float costs: the formatter only when needed, once per build."""
import os, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.frontend.modules import _compile_path_owned  # noqa: E402
from crank_lang.backends.c.backend import include_float_formatter  # noqa: E402

RECORD = "type P { x: f64, n: i32 }\nfn main() -> i32 {\n    print(P { x: 2.5, n: 3 })\n    return 0\n}\n"
INTEGER = "fn main() -> i32 {\n    print(15)\n    return 0\n}\n"
FLOATS = "fn main() -> i32 {\n    let x: f32 = 0.1\n    print(x)\n    print(1e21, 5e-324, 0.3)\n    return 0\n}\n"


def build(source, output, *args):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", *args, "-o", str(output), str(source)],
                          capture_output=True, text=True)


class FloatPrintCostTests(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "p.crk"
            path.write_text(text)
            checker, diagnostics, _ = _compile_path_owned(str(path))
            self.assertEqual(diagnostics, [])
            return checker

    def test_checker_records_float_widths_through_records(self):
        self.assertEqual(self.check(RECORD).printed_float_widths, {64})
        self.assertEqual(self.check(INTEGER).printed_float_widths, set())
        self.assertEqual(self.check(FLOATS).printed_float_widths, {32, 64})

    def test_native_runtime_carries_ryu_only_for_float_output(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            for name, text, expected in (("i", INTEGER, False), ("f", FLOATS, True)):
                (scratch / f"{name}.crk").write_text(text)
                result = build(scratch / f"{name}.crk", scratch / name, "--target", "native")
                self.assertEqual(result.returncode, 0, result.stderr)
                c = (scratch / name / "module.c").read_text()
                self.assertEqual("UNI_POW5_INVERSE" in c, expected)
                self.assertEqual("uni_ryu_f64_finite" in c, expected)
            run = subprocess.run([str(scratch / "f" / host_target().program_name)], capture_output=True, text=True)
            self.assertEqual(run.stdout, "0.1\n1e+21 5e-324 0.3\n")

    def test_formatter_marker_is_removed_without_float_output(self):
        header = (ROOT / "runtime/c/c_runtime.h").read_text()
        self.assertNotIn("UNI_FLOAT_FORMATTER", include_float_formatter(header, False))
        self.assertIn("UNI_POW5_SPLIT", include_float_formatter(header, True))

    def test_direct_f64_output_leaves_the_f32_path_out(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            (scratch / "r.crk").write_text(RECORD)
            result = build(scratch / "r.crk", scratch / "out", "--target", "wasm", "--wasm-backend", "direct")
            self.assertEqual(result.returncode, 0, result.stderr)
            ir = (scratch / "out" / "module.ir.json").read_text()
            self.assertIn("append_f64_bits", ir)
            self.assertIn("digits_f64", ir)
            self.assertNotIn("append_f32_bits", ir)
            self.assertNotIn("decimal_f32_bits", ir)
            self.assertNotIn("digits_f32", ir)

    def test_native_ryu_matches_the_python_mirror_on_random_doubles(self):
        import random, struct
        from crank_lang.interpreter.float_text import float_text
        rng = random.Random(20261210)
        values = []
        while len(values) < 300:
            value = struct.unpack("<d", struct.pack("<Q", rng.getrandbits(64)))[0]
            if value == value and abs(value) != float("inf"):
                values.append(value)
        body = "".join(f"    print({value!r})\n" for value in values)
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            (scratch / "r.crk").write_text("fn main() -> i32 {\n" + body + "    return 0\n}\n")
            result = build(scratch / "r.crk", scratch / "out", "--target", "native")
            self.assertEqual(result.returncode, 0, result.stderr)
            run = subprocess.run([str(scratch / "out" / host_target().program_name)], capture_output=True, text=True)
        self.assertEqual(run.stdout.splitlines(), [float_text(value, 64) for value in values])

    def test_c_tables_match_their_generator(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools" / "gen_pow5_tables.py"), "--check"])
        self.assertEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
