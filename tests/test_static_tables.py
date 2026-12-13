import subprocess, sys, tempfile, unittest
from pathlib import Path

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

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
        path = Path(directory) / "main.crk"
        path.write_text(source)
        return subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend, str(path)],
                              capture_output=True, text=True, timeout=300)


def check(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.crk"
        path.write_text(source)
        return subprocess.run([sys.executable, str(ROOT / "crank"), "check", str(path)],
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
            Path(directory, "table.crk").write_text("module table\nexport const PRIMES: [4]u32 = [4]u32 { 2, 3, 5, 7 }\n")
            main = Path(directory, "main.crk")
            main.write_text("import table.{PRIMES}\nfn main() -> i32 {\n    if PRIMES[3] != 7 { return 1 }\n    return 0\n}\n")
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", backend, str(main)],
                                            capture_output=True, text=True, timeout=300)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_write_through_table_is_rejected(self):
        result = check("const T: [2]u8 = [2]u8 { 1, 2 }\nfn main() -> i32 {\n    T[0] = 3\n    return 0\n}\n")
        self.assertIn("E110", result.stdout + result.stderr)

    def test_table_is_not_an_integer_constant(self):
        result = check("const T: [2]u8 = [2]u8 { 1, 2 }\nconst N: u8 = T\nfn main() -> i32 { return 0 }\n")
        self.assertIn("E705", result.stdout + result.stderr)

    def test_reading_a_row_builds_nothing(self):
        # One load per read, whatever the number of rows: the rows are data, not code.
        source = ("enum Kind { A(u64), B }\ntype Field { name: str, text: []u8, high: u64, kind: Kind }\n"
                  "const FIELDS: [ROWS]Field = [ROWS]Field { VALUES }\n"
                  "export fn high(i: usize) -> u64 { return FIELDS[i].high }\nfn main() { print(high(1)) }\n")
        row, code = 'Field { name: "port", text: "bytes", high: 7, kind: Kind.A(3) }', {}
        for rows in (2, 60):
            _, checker, diagnostics, _ = self.compiled(
                source.replace("ROWS", str(rows)).replace("VALUES", ", ".join([row] * rows)))
            self.assertEqual(diagnostics, [])
            emitted = CBackend(lower(checker)).generate()[0]
            self.assertEqual(emitted.count("static const uni_type_" ), emitted.count(" uni_table_FIELDS_") )
            body = emitted[emitted.index("uni_table_FIELDS_"):].split("\n", 1)[1]
            self.assertIn("uni_table_FIELDS_", body)
            self.assertNotIn('"bytes"', body)
            with tempfile.TemporaryDirectory() as folder:
                build_direct(lower(checker), folder)
                wasm = next(Path(folder).glob("*.wasm")).read_bytes()
            code[rows] = self.sections(wasm)[10]
        # Only the bound of the index differs.
        self.assertEqual(len(code[2]), len(code[60]))

    @staticmethod
    def compiled(source):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "main.crk")
            path.write_text(source)
            return compile_path(path)

    @staticmethod
    def sections(wasm):
        found, at = {}, 8
        while at < len(wasm):
            kind, at, size, shift = wasm[at], at + 1, 0, 0
            while True:
                byte, at = wasm[at], at + 1
                size |= (byte & 127) << shift
                shift += 7
                if byte < 128: break
            found[kind], at = wasm[at:at + size], at + size
        return found

    def test_element_overflow_is_rejected(self):
        result = check("const T: [2]u8 = [2]u8 { 1, 256 }\nfn main() -> i32 { return 0 }\n")
        self.assertIn("E706", result.stdout + result.stderr)

    def test_float_tables_are_rejected(self):
        result = check("const T: [1]f64 = [1]f64 { 1.0 }\nfn main() -> i32 { return 0 }\n")
        self.assertIn("E705", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
