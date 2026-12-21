"""A function with hundreds of locals, all read by one expression, builds; a filled array keeps one value node."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.frontend import compile_source

ROOT = Path(__file__).resolve().parent.parent
LOCALS = 300  # the C backend alone needs about five Python frames for each term of the sum


def program(count, length):
    lines = ["fn down(n: i32) -> i32 {", "    if n == 0 { return 0 }"]
    for index in range(count):
        lines += [f"    mut a{index} = [{length}]u8 {{ repeat 0 }}", f"    a{index}[n as usize % {length}] = 1"]
    terms = " + ".join(f"a{index}[n as usize % {length}] as i32" for index in range(count))
    lines += [f"    return down(n - 1) + {terms}", "}", "", "fn main() {", "    print(down(3))", "}", ""]
    return "\n".join(lines)


# Each shape of a filled array: an enum payload, a nested fill, a record, a wider number, a float, a str, a constant.
FILLED = '''type Point { x: i32, y: i64 }
enum Cell { Empty, Full(i32) }
const ZEROS: [100]u8 = [100]u8 { repeat 7 }

fn weight(cell: Cell) -> i32 {
    match cell {
        Cell.Empty { return 1 }
        Cell.Full(value) { return value }
    }
}

fn make(seed: i32) -> [100]Cell { return [100]Cell { repeat Cell.Full(seed) } }

fn main() {
    let cells = make(5)
    let empty = [70]Cell { repeat Cell.Empty }
    let nested = [3][100]u16 { repeat [100]u16 { repeat 9 } }
    let points = [80]Point { repeat Point { x: 1, y: 2 } }
    let wide = [100]i64 { repeat -3 }
    let floats = [100]f64 { repeat 1.5 }
    let words = [100]str { repeat "ab" }
    mut bytes = [200]u8 { repeat 0 }
    bytes[199] = 4
    mut total: i64 = 0
    for point in points { total += point.x as i64 + point.y }
    print(weight(cells[99]), weight(empty[69]), nested[2][99], total, wide[99], floats[99], words[99], bytes[199], bytes[0], ZEROS[99])
}
'''


def crank(*arguments, timeout=120):
    return subprocess.run([sys.executable, ROOT / "crank", *arguments], cwd=ROOT, capture_output=True, timeout=timeout)


class ManyLocalsTests(unittest.TestCase):
    def test_sum_of_every_local_builds_and_runs(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "locals.crk"
            source.write_text(program(LOCALS, 64))
            for name, options in (("native", ("--target", "native")),
                                  ("direct", ("--target", "wasm", "--wasm-backend", "direct"))):
                with self.subTest(backend=name):
                    built = crank("build", source, "-o", Path(temporary) / name, *options)
                    self.assertEqual((built.returncode, built.stderr), (0, b""))
            run = subprocess.run([Path(temporary) / "native" / host_target().program_name], capture_output=True, timeout=60)
            self.assertEqual((run.returncode, run.stdout), (0, f"{3 * LOCALS}\n".encode()))

    def test_filled_arrays_agree_on_four_backends(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "filled.crk"
            source.write_text(FILLED)
            for backend in ("interpreter", "native", "wasm", "direct-wasm"):
                with self.subTest(backend=backend):
                    run = crank("run", "--backend", backend, source)
                    self.assertEqual((run.returncode, run.stdout), (0, b"5 1 9 240 -3 1.5 ab 4 0 7\n"), run.stderr)

    def test_filled_array_keeps_one_value(self):
        ast = compile_source("fn main() {\n    let a = [4096]u8 { repeat 7 }\n    print(a[1])\n}\n")[0]
        arrays, pending = [], [ast]
        while pending:
            node = pending.pop()
            if node.kind == "array": arrays.append(node)
            pending += node.children
        self.assertEqual([(len(array.children), array.attrs.get("filled")) for array in arrays], [(1, True)])


if __name__ == "__main__":
    unittest.main()
