"""Creation from a working directory outside the compiler checkout."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.project_init import create_project

CRANK = Path(__file__).resolve().parents[1] / "crank"


class ProjectInitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def cli(self, *args, cwd=None, ok=True):
        result = subprocess.run([sys.executable, str(CRANK), *args], cwd=cwd or self.root,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_new_runs_outside_checkout(self):
        self.cli("new", "hello-world")
        project = self.root / "hello-world"
        self.assertIn('name = "hello-world"', (project / "crank.toml").read_text())
        self.cli("fmt", "--check", "main.crk", cwd=project)
        self.cli("check", "main.crk", cwd=project)
        self.assertEqual(self.cli("run", "main.crk", cwd=project).stdout.strip(), "42")
        self.cli("test", "main.crk", cwd=project)

    def test_init_preserves_neighbors(self):
        project = self.root / "my folder"
        project.mkdir()
        (project / "notes").write_bytes(b"first")
        self.cli("new", project.name, "--name", "demo", ok=False)
        self.cli("init", "--name", "demo", cwd=project)
        self.assertIn('name = "demo"', (project / "crank.toml").read_text())
        self.cli("init", project.name, "--name", "second", ok=False)
        self.assertEqual((project / "notes").read_bytes(), b"first")
        self.assertIn('name = "demo"', (project / "crank.toml").read_text())

    def test_invalid_inputs_leave_no_directory(self):
        self.cli("new", "bad name", ok=False)
        self.cli("new", "demo", "--name", 'a"\nother', ok=False)
        self.cli("init", "missing", ok=False)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_collisions_leave_no_new_files(self):
        for name in ("crank.toml", "crank.lock", "main.crk"):
            entry = self.root / name
            entry.write_bytes(b"keep")
            with self.assertRaisesRegex(ValueError, "refusing"):
                create_project(self.root, "demo", new=False)
            self.assertEqual(list(self.root.iterdir()), [entry])
            self.assertEqual(entry.read_bytes(), b"keep")
            entry.unlink()

    def test_linked_path_and_dangling_entry(self):
        project = self.root / "demo"
        project.mkdir()
        link = self.root / "alias"
        try:
            link.symlink_to(project, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        for destination, new in ((link, False), (link / "nested", True)):
            with self.assertRaises((ValueError, OSError)):
                create_project(destination, new=new)
        self.assertEqual(list(project.iterdir()), [])
        (project / "main.crk").symlink_to(self.root / "other")
        with self.assertRaisesRegex(ValueError, "refusing"):
            create_project(project, new=False)
        self.assertFalse((project / "crank.toml").exists())
        self.assertFalse((self.root / "other").exists())

    def test_late_collision_rolls_back_only_our_file(self):
        original = os.open

        def collide(path, flags, *args, **kwargs):
            if Path(path).name == "crank.toml" and flags & os.O_CREAT:
                (self.root / "crank.toml").write_bytes(b"other")
            return original(path, flags, *args, **kwargs)

        with patch("os.open", side_effect=collide), self.assertRaises(FileExistsError):
            create_project(self.root, "demo", new=False)
        self.assertFalse((self.root / "main.crk").exists())
        self.assertEqual((self.root / "crank.toml").read_bytes(), b"other")
