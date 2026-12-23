"""for i in a..=b: accepted by the parser and proven on every --no-trap target."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.frontend import compile_source  # noqa: E402
from crank_lang.tooling.source_formatter import format_source  # noqa: E402

NO_TRAP = """module demo.inclusive

export extern "C" fn letters() -> u32 {
    mut n: u32 = 0
    for c in 'a'..='z' { n = n ^ (c as u32) }
    return n
}

export extern "C" fn through(m: u8) -> u32 {
    mut n: u32 = 0
    for i in m..=255 {
        if i == 253 { continue }
        n = n ^ (i as u32)
    }
    return n
}

export extern "C" fn through_i32(m: i32) -> u32 {
    mut n: u32 = 0
    for i in m..=2147483647 {
        if i == 2147483646 { break }
        n = n ^ 1
    }
    return n
}

export extern "C" fn square(size: usize) -> u32 {
    mut n: u32 = 0
    rows: for row in 0..=size {
        for column in 0..=size {
            if column > row { continue rows }
            n = n ^ 1
        }
    }
    return n
}
"""
REJECTED = """module demo.inclusive
export extern "C" fn sum(v: []u8) -> u32 {
    mut total: u32 = 0
    for i in 0..=v.len { total = total ^ (v[i] as u32) }
    return total
}
"""


def letters():
    n = 0
    for c in range(ord("a"), ord("z") + 1): n ^= c
    return n


def through(m):
    n = 0
    for i in range(m, 256):
        if i != 253: n ^= i
    return n


def through_i32(m):
    return (2147483646 - m if m <= 2147483646 else 2147483647 - m + 1) & 1


def square(size):
    n = 0
    for row in range(size + 1):
        for column in range(row + 1): n ^= 1
    return n


EXPECTED = [letters(), through(250), through(255), through(0), through_i32(2147483640), through_i32(2147483647),
            square(0), square(6)]
SCRIPT = ("import fs from 'fs';"
          "const m=await WebAssembly.instantiate(fs.readFileSync(process.argv[2]),{});"
          "const e=m.instance.exports;console.log(JSON.stringify([e.letters(),e.through(250),e.through(255),"
          "e.through(0),e.through_i32(2147483640),e.through_i32(2147483647),e.square(0n),e.square(6n)]"
          ".map(v=>Number(v)>>>0)))")


def build(source, output, *extra):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(output),
                           "--profile", "freestanding", "--no-trap", *extra], capture_output=True, text=True, timeout=120)


class InclusiveRangeTests(unittest.TestCase):
    def test_the_parser_marks_only_the_inclusive_loop(self):
        source = "fn main() {\n    for i in 0..=4 {}\n    for j in 0..4 {}\n}\n"
        self.assertEqual(format_source(source), source)
        self.assertEqual(format_source(source.replace("0..=4", "0 ..= 4")), source)
        compile_source(source)

    def test_the_step_is_proven_on_every_no_trap_target(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "case.crk"
            source.write_text(NO_TRAP)
            for name, extra in (("native", ("--target", "native")), ("direct", ("--target", "wasm", "--wasm-backend", "direct")),
                                ("clang", ("--target", "wasm"))):
                with self.subTest(target=name):
                    output = Path(directory) / name
                    result = build(source, output, *extra)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if name == "native":
                        evidence = json.loads((output / "module.freestanding.json").read_text())
                        self.assertEqual(evidence["trap_instructions"], 0)
                        continue
                    if shutil.which("node") is None: continue
                    (output / "run.mjs").write_text(SCRIPT)
                    node = subprocess.run(["node", str(output / "run.mjs"), str(output / "module.wasm")],
                                          capture_output=True, text=True, timeout=60)
                    self.assertEqual(node.returncode, 0, node.stderr)
                    self.assertEqual(json.loads(node.stdout), EXPECTED)

    def test_the_end_index_stays_unproven(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "case.crk"
            source.write_text(REJECTED)
            for extra in (("--target", "native"), ("--target", "wasm", "--wasm-backend", "direct")):
                with self.subTest(target=extra):
                    result = build(source, Path(directory) / "out", *extra)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("E720", result.stderr)


if __name__ == "__main__":
    unittest.main()
