"""A function with hundreds of locals, all read by one expression, builds; a filled array keeps one value node."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
            run = subprocess.run([Path(temporary) / "native" / "program"], capture_output=True, timeout=60)
            self.assertEqual((run.returncode, run.stdout), (0, f"{3 * LOCALS}\n".encode()))

    def test_filled_array_shares_its_literal(self):
        ast = compile_source("fn main() {\n    let a = [4096]u8 { repeat 7 }\n    print(a[1])\n}\n")[0]
        arrays, pending = [], [ast]
        while pending:
            node = pending.pop()
            if node.kind == "array": arrays.append(node)
            pending += node.children
        self.assertEqual([len(array.children) for array in arrays], [4096])
        self.assertEqual({id(child) for child in arrays[0].children}, {id(arrays[0].children[0])})


if __name__ == "__main__":
    unittest.main()
