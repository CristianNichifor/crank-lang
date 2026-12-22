"""Entry-free commands use the same project boundary as an explicit source path."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.tooling.project_entry import project_entry


CRANK = Path(__file__).resolve().parents[1] / "crank"
MAIN = '''/// Read the project value.
fn value() -> i32 { return 73 }

fn main() { print(value()) }

test "entry" { assert_equal(value(), 73) }
'''


class ProjectEntryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.nested = self.root / "src" / "tools"
        self.nested.mkdir(parents=True)
        (self.root / "crank.toml").write_text('[package]\nname = "app"\n')
        (self.root / "main.crk").write_text(MAIN)
        (self.nested / "main.crk").write_text('fn main() { print(99) }\n')

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable, CRANK, *args], cwd=self.nested,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return proc.stdout

    def test_project_root_alias_preserves_entry_checks(self):
        # Exercise a noncanonical root even on hosts without Windows short names.
        alias = self.root / "src" / ".."
        self.assertEqual(project_entry(alias), self.root / "main.crk")
        (self.root / "crank.toml").write_text('[build]\nentry = "src/tools/main.crk"\n')
        self.assertEqual(project_entry(alias), self.nested / "main.crk")
        (self.nested / "crank.toml").write_text("")
        with self.assertRaisesRegex(ValueError, "regular file"):
            project_entry(alias)

    def test_commands_from_below_root(self):
        self.assertEqual(project_entry(self.root), self.root / "main.crk")
        self.assertIn("73", self.cli("run", "--", "--json"))
        self.assertIn("99", self.cli("run", "main.crk"))
        for command in ("check", "test", "doc"):
            with self.subTest(command=command):
                result = json.loads(self.cli(command, "--json"))
                self.assertTrue(result["ok"], result)
        self.cli("build", "--target", "wasm", "--wasm-backend", "direct", "-o", "artifacts")
        self.assertTrue(list((self.nested / "artifacts").glob("*.wasm")))

    def test_nested_config_shadows_parent_even_without_an_entry(self):
        inner = self.nested.parent
        (inner / "crank.toml").write_text("")
        result = json.loads(self.cli("check", "--json", status=1))
        self.assertFalse(result["ok"])
        self.assertIn(str(inner / "main.crk"), result["diagnostics"][0])
        (inner / "main.crk").write_text('fn main() { print(51) }\n')
        self.assertEqual(self.cli("run").strip(), "51")

    def test_no_manifest_requires_an_explicit_file(self):
        (self.root / "crank.toml").unlink()
        with self.assertRaisesRegex(ValueError, "Pass a source file"):
            project_entry(self.nested)
        self.assertEqual(self.cli("run", "main.crk").strip(), "99")

    def test_malformed_manifest_does_not_run_parent(self):
        (self.nested / "crank.toml").write_text("[broken\n")
        proc = subprocess.run([sys.executable, CRANK, "run"], cwd=self.nested,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("E414", proc.stderr)
        self.assertFalse(proc.stdout)

    def test_default_cannot_redirect_ownership_to_another_project(self):
        entry = self.root / "main.crk"
        entry.unlink()
        try:
            entry.symlink_to(self.nested / "main.crk")
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaisesRegex(ValueError, "regular file"):
            project_entry(self.nested)
