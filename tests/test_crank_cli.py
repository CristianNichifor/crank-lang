import filecmp
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


def run(*command):
    return subprocess.run([*command], cwd=ROOT, capture_output=True, text=True, timeout=300)


class CrankCommandTests(unittest.TestCase):
    def test_crank_and_uni_print_the_same(self):
        for command in (["tokens"], ["check"], ["ir"]):
            crank = run(sys.executable, "crank", *command, "examples/semantics.uni")
            uni = run(sys.executable, "uni.py", *command, "examples/semantics.uni")
            self.assertEqual((crank.returncode, crank.stdout), (uni.returncode, uni.stdout))
        dev = run(sys.executable, "crank", "dev", "tokens", "examples/semantics.uni")
        self.assertEqual(dev.stdout, run(sys.executable, "uni.py", "tokens", "examples/semantics.uni").stdout)
        self.assertEqual(run(sys.executable, "crank", "dev", "run").returncode, 2)

    def test_backend_all_runs_four_backends(self):
        result = run(sys.executable, "crank", "test", "--backend", "all", "examples/direct-scalar.uni")
        self.assertEqual(result.returncode, 0, result.stderr)
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            self.assertEqual(result.stdout.count(f"PASS [{backend}] "), 2, result.stdout)

    def test_artifacts_do_not_depend_on_output_path(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            folders = [Path(first) / "a", Path(second) / "deeper" / "b"]
            for folder in folders:
                built = run(sys.executable, "uni.py", "build", "examples/semantics.uni", "--release",
                            "-o", str(folder))
                self.assertEqual(built.returncode, 0, built.stderr)
            for name in ("module.c", "module.so", "program", "module.wasm"):
                self.assertTrue(filecmp.cmp(folders[0] / name, folders[1] / name, shallow=False), name)


if __name__ == "__main__":
    unittest.main()
