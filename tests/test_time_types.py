"""time.Instant and time.Duration: the operator table, and one program on the four backends."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import TIME_CLOCK, TIME_DURATION, TIME_INSTANT, Ty, is_token, time_arithmetic, time_assignment

FIXTURE = ROOT / "tests" / "pass" / "time-types.crk"
EXPECTED = ["0", "2002999500", "2002", "2", "-1", "true true false false true true", "2002999500", "0", "true false true", "true", "true",
            "6000 6000 1500 -1", "6000 9000 1000 -6000", "7", "4", "12", "3", "true"]
REJECTS = sorted((ROOT / "tests" / "reject").glob("time-*.crk"))


def run(*command, check=True):
    return subprocess.run([str(part) for part in command], cwd=ROOT, capture_output=True, text=True, check=check)


def crank(*arguments, check=True):
    return run(sys.executable, ROOT / "crank.py", *arguments, check=check)


class OperatorTable(unittest.TestCase):
    def test_every_pair_of_operands(self):
        I, D, N = TIME_INSTANT, TIME_DURATION, Ty("i64")
        table = {("-", I, I): D, ("-", I, D): I, ("-", D, D): D, ("+", I, D): I, ("+", D, I): I, ("+", D, D): D,
                 ("*", D, N): D, ("*", N, D): D, ("/", D, N): D}
        for operator in ("+", "-", "*", "/", "%", "<", "==", "&", "<<"):
            for left in (I, D, N, TIME_CLOCK):
                for right in (I, D, N, TIME_CLOCK):
                    with self.subTest(operator=operator, left=str(left), right=str(right)):
                        self.assertEqual(time_arithmetic(operator, left, right), table.get((operator, left, right)))

    def test_compound_assignment(self):
        I, D, N = TIME_INSTANT, TIME_DURATION, Ty("i64")
        table = {("+=", I): D, ("-=", I): D, ("+=", D): D, ("-=", D): D, ("*=", D): N, ("/=", D): N}
        for operator in ("=", "+=", "-=", "*=", "/=", "%=", "&=", "<<="):
            for place in (I, D, N, TIME_CLOCK):
                with self.subTest(operator=operator, place=str(place)):
                    self.assertEqual(time_assignment(operator, place), table.get((operator, place)))

    def test_both_are_made_only_by_their_module(self):
        self.assertTrue(is_token(TIME_INSTANT) and is_token(TIME_DURATION))
        self.assertEqual((str(TIME_INSTANT), str(TIME_DURATION)), ("time.Instant", "time.Duration"))
        self.assertNotEqual(TIME_INSTANT, TIME_DURATION)
        self.assertNotEqual(TIME_INSTANT, Ty("i64"))


class Programs(unittest.TestCase):
    def test_interpreter(self):
        self.assertEqual(crank("run", FIXTURE).stdout.splitlines()[:len(EXPECTED)], EXPECTED)

    def test_native_and_both_wasm_backends(self):
        with tempfile.TemporaryDirectory() as folder:
            native = Path(folder) / "native"
            crank("build", FIXTURE, "-o", native, "--target", "native")
            self.assertEqual(run(native / host_target().program_name).stdout.splitlines(), EXPECTED)
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    out = Path(folder) / backend
                    crank("build", FIXTURE, "-o", out, "--target", "wasm", "--wasm-backend", backend)
                    self.assertEqual(run("node", ROOT / "runtime/js/wasm-call.mjs", out, "__run").stdout.splitlines()[:len(EXPECTED)], EXPECTED, backend)

    def test_rejections(self):
        self.assertGreaterEqual(len(REJECTS), 15)
        for source in REJECTS:
            with self.subTest(source=source.name):
                code = source.read_text().splitlines()[0].removeprefix("// expect: ")
                self.assertIn(f"error[{code}]", crank("check", source, check=False).stdout + crank("check", source, check=False).stderr)

    def test_a_duration_past_the_range_traps(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "overflow.crk"
            source.write_text("fn main() { print(time.as_seconds(time.from_seconds(9300000000)) > 0) }\n")
            self.assertNotEqual(crank("run", source, check=False).returncode, 0)

    def test_a_duration_divided_by_zero_traps(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "zero.crk"
            source.write_text("fn parts(span: time.Duration, count: i64) -> time.Duration { return span / count }\n"
                              "fn main() { print(time.as_nanos(parts(time.from_nanos(8), 0))) }\n")
            self.assertNotEqual(crank("run", source, check=False).returncode, 0)
            native = Path(folder) / "native"
            crank("build", source, "-o", native, "--target", "native")
            self.assertNotEqual(run(native / host_target().program_name, check=False).returncode, 0)

    def test_a_scaled_duration_past_the_range_traps(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "scale.crk"
            source.write_text("fn scale(span: time.Duration, count: i64) -> time.Duration { return span * count }\n"
                              "fn main() { print(time.as_nanos(scale(time.from_seconds(9000000000), 2))) }\n")
            self.assertNotEqual(crank("run", source, check=False).returncode, 0)

    def test_the_types_cross_a_function_and_a_record(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "record.crk"
            source.write_text("type Lap { start: time.Instant, length: time.Duration }\n"
                              "fn end(lap: Lap) -> time.Instant { return lap.start + lap.length }\n"
                              "fn main() {\n    let now = time.now(time.test_clock())\n"
                              "    let lap = Lap {start: now, length: time.from_millis(2)}\n"
                              "    print(time.as_nanos(end(lap) - now))\n}\n")
            self.assertEqual(crank("run", source).stdout.splitlines()[0], "2000000")


if __name__ == "__main__":
    unittest.main()
