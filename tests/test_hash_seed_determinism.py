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
    env = dict(os.environ, PYTHONHASHSEED=seed)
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


if __name__ == "__main__":
    unittest.main()
