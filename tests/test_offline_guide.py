"""The offline guide and project-local skill share a runnable, revision-labelled example."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling import offline_guide as guide


class OfflineGuideTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def cli(self, *args, status=0):
        result = subprocess.run([sys.executable, guide.ROOT / "crank", *args], cwd=self.root,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_revision_and_size_in_an_installed_tree(self):
        with patch.object(guide, "ROOT", self.root):
            self.assertIn("revision `unknown`", guide.render())
            revision = "a" * 64
            (self.root / "REVISION").write_text(revision + "\n")
            text = guide.render()
            self.assertIn(revision, text)
            self.assertEqual(guide.render(skill=True), guide.FRONT_MATTER + text)
            self.assertLess(len(guide.render(skill=True).encode()), 4000)
            rows = [line for line in text.splitlines() if line.startswith("| ")]
            self.assertEqual(len(rows), 12)  # heading, divider and ten translations
            self.assertEqual([line[0] for line in text.splitlines() if line[1:3] == ". "], list("123456"))

    def test_only_install_writes_and_never_replaces(self):
        text = self.cli("guide").stdout
        skill = self.cli("guide", "skill").stdout
        self.assertEqual(text, guide.render())
        self.assertEqual(skill, guide.FRONT_MATTER + text)
        self.cli("guide", "--install", status=2)
        self.cli("guide", "other", status=2)
        self.assertFalse(list(self.root.iterdir()))
        destination = self.root / guide.SKILL_PATH
        self.cli("guide", "skill", "--install")
        self.assertEqual(destination.read_bytes(), skill.encode())
        destination.write_text("customized")
        self.assertIn("already exists", self.cli("guide", "skill", "--install", status=1).stderr)
        self.assertEqual(destination.read_text(), "customized")

    def test_linked_directory_is_refused(self):
        other = self.root / "other"
        other.mkdir()
        try:
            (self.root / ".agents").symlink_to(other, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.cli("guide", "skill", "--install", status=1)
        self.assertFalse(list(other.iterdir()))

    def test_example_as_printed(self):
        text = self.cli("guide").stdout
        source = text.split("```crk\n")[1].split("```")[0]
        path = self.root / "main.crk"
        path.write_text(source)
        self.cli("fmt", "--check", path)
        self.assertEqual(self.cli("run", path).stdout.strip(), "42")
        self.cli("test", path, "--backend", "all")
