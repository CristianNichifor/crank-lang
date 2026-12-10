import subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")

PROGRAM = """
const SQUARES: [5]u64 = [5]u64 { 0, 1, 4, 9, 16 }
const FLAGS: [3]bool = [3]bool { true, false, true }
const BASE: i32 = 7
const OFFSETS: [3]i32 = [3]i32 { BASE, BASE * 2, -BASE }
type Word = u32
const COUNT: usize = 3
const SIZED: [COUNT]Word = [COUNT]Word { 1, 2, COUNT * 100 }

fn lookup(i: usize) -> u64 { return SQUARES[i] }

fn sum(values: []u64) -> u64 {
    mut total: u64 = 0
    for v in values { total = total + v }
    return total
}

fn main() -> i32 {
    mut total: u64 = 0
    mut i: usize = 0
    while i < LIMIT {
        total = total + lookup(i)
        i = i + 1
    }
    for v in SQUARES { total = total + v }
    let copy = SQUARES
    if FLAGS[1] { return 1 }
    if total != 60 { return 2 }
    if copy[4] != 16 { return 3 }
    if OFFSETS[2] != -7 { return 4 }
    if sum(SQUARES) != 30 { return 5 }
    mut changed = SQUARES
    changed[0] = 9
    if SQUARES[0] != 0 or changed[0] != 9 { return 6 }
    if SIZED[2] != 300 { return 7 }
    return 0
}
"""


def run(source, backend):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.uni"
        path.write_text(source)
        return subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", "--backend", backend, str(path)],
                              capture_output=True, text=True, timeout=300)


def check(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.uni"
        path.write_text(source)
        return subprocess.run([sys.executable, str(ROOT / "uni.py"), "check", str(path)],
                              capture_output=True, text=True, timeout=60)


class StaticTableTests(unittest.TestCase):
    def test_tables_read_on_every_backend(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = run(PROGRAM.replace("LIMIT", "5"), backend)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_out_of_range_index_traps(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                result = run(PROGRAM.replace("LIMIT", "6"), backend)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_imported_table_reads_on_every_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "table.uni").write_text("module table\nexport const PRIMES: [4]u32 = [4]u32 { 2, 3, 5, 7 }\n")
            main = Path(directory, "main.uni")
            main.write_text("import table.{PRIMES}\nfn main() -> i32 {\n    if PRIMES[3] != 7 { return 1 }\n    return 0\n}\n")
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", "--backend", backend, str(main)],
                                            capture_output=True, text=True, timeout=300)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_write_through_table_is_rejected(self):
        result = check("const T: [2]u8 = [2]u8 { 1, 2 }\nfn main() -> i32 {\n    T[0] = 3\n    return 0\n}\n")
        self.assertIn("E110", result.stdout + result.stderr)

    def test_table_is_not_an_integer_constant(self):
        result = check("const T: [2]u8 = [2]u8 { 1, 2 }\nconst N: u8 = T\nfn main() -> i32 { return 0 }\n")
        self.assertIn("E705", result.stdout + result.stderr)

    def test_element_overflow_is_rejected(self):
        result = check("const T: [2]u8 = [2]u8 { 1, 256 }\nfn main() -> i32 { return 0 }\n")
        self.assertIn("E706", result.stdout + result.stderr)

    def test_float_tables_are_rejected(self):
        result = check("const T: [1]f64 = [1]f64 { 1.0 }\nfn main() -> i32 { return 0 }\n")
        self.assertIn("E705", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
