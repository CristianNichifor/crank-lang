"""Diagnostics, emitted C and Wasm do not depend on Python's string hash seed."""
from pathlib import Path
import os
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SEEDS = ("0", "1", "4242")
# Prints every diagnostic of each rejection case, then the Direct Wasm artifacts and emitted C of passing programs.
SCRIPT = r'''
import sys
from pathlib import Path
from tools.checks.conformance import compile_path, checked
from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.backends.c import backend
import tempfile
root = Path(sys.argv[1])
for path in sorted((root / "tests" / "reject").glob("*.crk")):
    try:
        diagnostics = compile_path(path)[2]
    except Exception as error:
        diagnostics = [error]
    for d in diagnostics:
        token = getattr(d, "token", None)
        print(path.name, getattr(d, "code", type(d).__name__), getattr(d, "message", str(d)),
              getattr(token, "line", None), getattr(token, "col", None))
for name in sys.argv[2:]:
    with tempfile.TemporaryDirectory() as temp:
        out = Path(temp) / "out"
        build(checked(root / "tests" / "pass" / name), out)
        for item in sorted(p for p in out.rglob("*") if p.is_file()):
            print(name, item.name, item.read_bytes().hex())
        native = Path(temp) / "native"
        backend.build(checked(root / "tests" / "pass" / name), native, target="native")
        for item in sorted(native.glob("*.[ch]")):
            print(name, item.name, item.read_text())
'''


def run(seed, programs):
    env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONIOENCODING="utf-8")
    result = subprocess.run([sys.executable, "-c", SCRIPT, str(ROOT), *programs], cwd=ROOT, env=env,
                            capture_output=True, timeout=600, check=True)
    return result.stdout


class HashSeedDeterminismTests(unittest.TestCase):
    def test_diagnostics_c_and_wasm_are_identical_across_hash_seeds(self):
        programs = ("map.crk", "enums.crk", "generic-data-values.crk", "numeric-boundaries.crk")
        outputs = {seed: run(seed, programs) for seed in SEEDS}
        first = outputs[SEEDS[0]]
        self.assertGreater(first.count(b"\n"), 100)
        self.assertIn(b"module.c", first)
        for seed in SEEDS[1:]:
            with self.subTest(seed=seed):
                self.assertEqual(outputs[seed], first)


E112_SOURCE = """import "core:views"

type Copy { out: mut []i64, text: []i64 }
fn mk(out: mut []i64, text: []i64) -> Copy { return Copy { out, text } }

fn main() {
    mut values = [8]i64 { repeat 0 }
    mut halves = views.split_mut(i64, mut values[0..], 4)
    mut q = views.split_mut(i64, mut halves.left, 2)
    mut cp = mk(mut q.left, halves.left)
}
"""


class OverlapRootNameTests(unittest.TestCase):
    def test_e112_names_the_written_root_under_every_hash_seed(self):
        # The roots of an argument form a set; the message must not depend on its iteration order
        # or name the type argument of split_mut.
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "overlap.crk"
            path.write_text(E112_SOURCE)
            for seed in ("0", "2"):
                with self.subTest(seed=seed):
                    result = subprocess.run([sys.executable, str(ROOT / "crank.py"), "check", str(path)], cwd=ROOT,
                                            env=dict(os.environ, PYTHONHASHSEED=seed), capture_output=True, text=True,
                                            timeout=120)
                    self.assertIn("error[E112]: Overlapping access to 'halves' in call to mk", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
