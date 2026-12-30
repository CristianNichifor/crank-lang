"""Publishing a project with [collections] or [workspace] is rejected before anything is written.

A registry release holds one standalone collection. These tests pin the
current refusal and that it leaves the registry, the project and stdout
untouched. They use only temporary local directories.
"""
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.registry import publish


CRANK = Path(__file__).resolve().parents[1] / "crank"
REFUSAL = "publish a standalone collection without workspace or collection dependencies"
PACKAGE = '[package]\nname = "math"\n'
REJECTED = {
    "collections": PACKAGE + '[collections]\ndep = "../dep"\n',
    "workspace": PACKAGE + '[workspace]\nmembers = ["member"]\n',
    "both": PACKAGE + '[collections]\ndep = "../dep"\n[workspace]\nmembers = ["member"]\n',
    "workspace before package": '[workspace]\nmembers = ["member"]\n' + PACKAGE,
}


def tree(root):
    """Every path below root with the bytes of each file, or None when root is absent."""
    if not root.exists():
        return None
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


class PublishDependentProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.lib = self.root / "lib"
        self.config = self.lib / "crank.toml"
        # The named dependency and the workspace member exist, so only the
        # presence of the tables can be the reason for a refusal.
        for folder in (self.lib, self.root / "dep", self.lib / "member"):
            folder.mkdir()
        (self.lib / "numbers.crk").write_bytes(b"pub fn value() -> i32 { return 7 }\n")
        (self.root / "dep" / "extra.crk").write_bytes(b"pub fn extra() -> i32 { return 1 }\n")
        (self.lib / "member" / "main.crk").write_bytes(b"fn main() { }\n")

    def publish(self, version="1.0.0"):
        """(stdout, error) of an in-process publish from the library directory."""
        out = io.StringIO()
        with patch.object(Path, "cwd", return_value=self.lib), contextlib.redirect_stdout(out):
            try:
                publish(self.repo, version, "MIT")
            except ValueError as error:
                return out.getvalue(), error
        return out.getvalue(), None

    def test_rejected_without_creating_a_registry(self):
        for label, text in REJECTED.items():
            with self.subTest(label):
                self.config.write_text(text)
                project = tree(self.lib)
                out, error = self.publish()
                self.assertIsNotNone(error, "publish accepted a project with dependencies")
                self.assertEqual(str(error), REFUSAL)
                self.assertEqual(out, "")
                self.assertFalse(self.repo.exists(), "a rejected publish created the registry directory")
                self.assertEqual(tree(self.lib), project)

    def test_rejected_without_changing_an_existing_registry(self):
        self.config.write_text(PACKAGE)
        out, error = self.publish()
        self.assertIsNone(error)
        self.assertTrue(out.startswith("math 1.0.0 MIT "), out)
        self.assertTrue((self.repo / "math/1.0.0/sources/numbers.crk").is_file())
        # The workspace member is published with a standalone package, so
        # the refusals below are caused by the tables and not by the files.
        self.assertTrue((self.repo / "math/1.0.0/sources/member/main.crk").is_file())
        before = tree(self.repo)
        for label, text in REJECTED.items():
            with self.subTest(label):
                self.config.write_text(text)
                project = tree(self.lib)
                out, error = self.publish("1.1.0")
                self.assertEqual(str(error), REFUSAL)
                self.assertEqual(out, "")
                # No release, no package.json and no leftover .stage- directory.
                self.assertEqual(tree(self.repo), before)
                self.assertEqual(tree(self.lib), project)

    def test_command_line_reports_the_refusal(self):
        for label in ("collections", "workspace"):
            with self.subTest(label):
                self.config.write_text(REJECTED[label])
                project = tree(self.lib)
                p = subprocess.run([sys.executable, CRANK, "publish", "--registry", self.repo, "--version", "1.0.0",
                                    "--license", "MIT"], cwd=self.lib, text=True, capture_output=True, timeout=60)
                message = p.stdout + p.stderr
                self.assertNotEqual(p.returncode, 0, message)
                self.assertNotIn("Traceback", message)
                self.assertIn(REFUSAL, message)
                self.assertNotIn("math 1.0.0", p.stdout)
                self.assertFalse(self.repo.exists(), "a rejected publish created the registry directory")
                self.assertEqual(tree(self.lib), project)


if __name__ == "__main__":
    unittest.main()
