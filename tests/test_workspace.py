"""The explicit workspace command preserves each project boundary."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CRANK = Path(__file__).resolve().parents[1] / "crank"


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "crank.toml"
        self.config.write_text('[workspace]\nmembers = ["z/app", "a/app"]\n')
        self.nested = self.root / "invocation"
        self.nested.mkdir()
        self.first = self.root / "z/app"
        self.second = self.root / "a/app"
        for index, project in enumerate([self.first, self.second]):
            project.mkdir(parents=True)
            (project / "crank.toml").write_text('[package]\nname = "app"\n')
            (project / "main.crk").write_text(
                f'fn main() {{ print({index}) }}\n\ntest "member" {{ assert(true) }}\n')

    def cli(self, *args, cwd=None, status=0):
        proc = subprocess.run([sys.executable, CRANK, *args], cwd=cwd or self.nested,
                              capture_output=True, text=True, timeout=120)
        output = proc.stdout + proc.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(proc.returncode, status, output)
        return output

    def test_explicit_and_ordered(self):
        self.assertIn("main.crk", self.cli("check", status=1))
        output = self.cli("workspace", "check")
        self.assertLess(output.index("check z/app"), output.index("check a/app"))
        self.assertIn("no [workspace]", self.cli("workspace", "check", cwd=self.first, status=1))
        self.cli("workspace", "test", "--backend", "all")

    def test_build_paths(self):
        self.cli("workspace", "build", "--target", "native", "-o", "out")
        for name in ["z/app", "a/app"]:
            target = self.nested / "out" / name
            self.assertTrue((target / "program").exists() or (target / "program.exe").exists())

    def test_member_permissions(self):
        (self.first / "crank.toml").write_text('[permissions]\nproject = []\n')
        output = self.cli("workspace", "check", status=1)
        self.assertIn("output", output)
        self.assertNotIn("check a/app", output)

    def test_member_lock(self):
        lib = self.root / "lib"
        lib.mkdir()
        module = lib / "values.crk"
        module.write_text("pub fn value() -> i32 { return 1 }\n")
        (self.second / "crank.toml").write_text('[collections]\nshared = "../../lib"\n')
        (self.second / "main.crk").write_text('import "shared:values"\nfn main() { print(values.value()) }\n')
        self.cli("lock", cwd=self.second)
        self.cli("workspace", "check")
        module.write_text("pub fn value() -> i32 { return 2 }\n")
        self.assertIn("E802", self.cli("workspace", "check", status=1))

    def test_shapes_and_paths(self):
        for value in ('[]', '1', '["z/app", "z/app"]', '[1]', '["/x"]', '["C:/x"]',
                      '["z/../app"]', '["."]', '["a//app"]', '["a/app/"]'):
            with self.subTest(value=value):
                self.config.write_text(f'[workspace]\nmembers = {value}\n')
                self.assertIn("E414", self.cli("workspace", "check", status=1))
        self.config.write_text('[workspace]\nmembers = ["z/app"]\nother = 1\n')
        self.assertIn("E414", self.cli("workspace", "check", status=1))

    def test_every_member_needs_a_manifest(self):
        (self.second / "crank.toml").unlink()
        output = self.cli("workspace", "check", status=1)
        self.assertIn("regular manifest", output)
        self.assertNotIn("check z/app", output)

    def test_linked_member(self):
        try:
            (self.root / "linked").symlink_to(self.first, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.config.write_text('[workspace]\nmembers = ["linked"]\n')
        self.assertIn("local workspace directory", self.cli("workspace", "check", status=1))

    def test_default_output_stays_in_workspace(self):
        try:
            (self.root / "outputs").symlink_to(self.nested, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        self.assertIn("linked workspace output", self.cli("workspace", "build", status=1))
        self.assertFalse((self.nested / "workspace").exists())
