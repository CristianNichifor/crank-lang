"""A selected value and an empty value, never the unselected sentinel."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target

ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, ROOT / "crank.py"]
SOURCE = (ROOT / "tests/fixtures/environment-child.crk").read_text()
PROBE = r"""
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
int main(int argc, char **argv) {
    if (argc != 2 || *argv[1] || getenv("CRANK_DENIED")) return 1;
    const char *allowed = getenv("CRANK_ALLOWED"), *empty = getenv("CRANK_EMPTY");
    if (!allowed && !empty) return 7;
    if (!allowed || strcmp(allowed, "x=y") || !empty || *empty) return 2;
    fputs("hello", stdout);
    return 3;
}
"""


class EnvironmentGrant(unittest.TestCase):
    def test_selected_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "main.crk").write_text(SOURCE)
            (root / "probe.c").write_text(PROBE)
            probe = "probe.exe" if os.name == "nt" else "probe"
            subprocess.run(["clang", "probe.c", "-o", probe], cwd=root, check=True, timeout=60)
            subprocess.run([*CRANK, "build", "main.crk", "--target", "native", "-o", "out"],
                           cwd=root, check=True, capture_output=True, timeout=120)
            env = {"CRANK_ALLOWED": "x=y", "CRANK_DENIED": "private", "TMPDIR": folder}
            if os.name == "nt":
                env["SystemRoot"] = os.environ["SystemRoot"]
            for cmd in ([root / "out" / host_target().program_name],
                        [*CRANK, "run", "--backend", "interpreter", "main.crk"]):
                with self.subTest(command=cmd):
                    result = subprocess.run(cmd, cwd=root, env=env, text=True, capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "7\n3 true 4\n")

    def test_permissions_are_independent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "main.crk").write_text(SOURCE)
            for missing in ("process", "env"):
                permissions = sorted({"output", "process", "env"} - {missing})
                (root / "crank.toml").write_text(f"[permissions]\nproject = {permissions!r}\n")
                result = subprocess.run([*CRANK, "check", "main.crk"], cwd=root,
                                        capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0, missing)
                self.assertIn("E410", result.stderr)
                self.assertIn(missing, result.stderr)
            (root / "main.crk").write_text(SOURCE.replace(
                'environment.copy_from(mut grant, ref host, mut heap, "CRANK_ALLOWED")',
                'environment.add(mut grant, "CRANK_ALLOWED", "literal")'))
            (root / "crank.toml").write_text('[permissions]\nproject = ["output", "process"]\n')
            subprocess.run([*CRANK, "check", "main.crk"], cwd=root, check=True, timeout=30)
