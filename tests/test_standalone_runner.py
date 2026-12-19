"""Normal program execution needs only the shipped compiler and runtime."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class StandaloneRunnerTests(unittest.TestCase):
    def test_run_and_test_without_development_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("crank", "crank.py"):
                shutil.copy2(ROOT / name, root / name)
            for name in ("base", "core", "crank_lang", "runtime"):
                shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(ROOT / "tests/pass/typed-errors.crk", root / "example.crk")
            for action, backend in (("run", "native"), ("test", "all")):
                with self.subTest(action=action):
                    result = subprocess.run(
                        [sys.executable, "-I", "crank", action, "example.crk", "--backend", backend],
                        cwd=root, capture_output=True, text=True, timeout=90)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                    if action == "run":
                        self.assertEqual(result.stdout.splitlines(), ["42", "-1", "-3", "0"])
                    else:
                        self.assertIn("1/1 tests passed", result.stdout)
