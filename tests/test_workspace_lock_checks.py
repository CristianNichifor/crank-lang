"""crank workspace lock --check verifies every member's lockfile and writes nothing."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CRANK = Path(__file__).resolve().parents[1] / "crank"


class WorkspaceLockCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "crank.toml").write_text('[workspace]\nmembers = ["z/app", "a/app"]\n')
        self.first = self.root / "z/app"
        self.second = self.root / "a/app"
        for project in (self.first, self.second):
            (project / "lib").mkdir(parents=True)
            (project / "crank.toml").write_text('[package]\nname = "app"\n[collections]\nlib = "lib"\n')
            (project / "main.crk").write_text("fn main() { print(1) }\n")
            (project / "lib" / "util.crk").write_text("pub fn one() -> i32 { return 1 }\n")

    def cli(self, *args, cwd=None, status=0):
        proc = subprocess.run([sys.executable, CRANK, *args], cwd=cwd or self.root,
                              capture_output=True, text=True, timeout=120)
        output = proc.stdout + proc.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(proc.returncode, status, output)
        return proc

    def files(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in sorted(self.root.rglob("*")) if path.is_file()}

    def report(self, status):
        proc = self.cli("workspace", "lock", "--check", "--json", status=status)
        report = json.loads(proc.stdout.splitlines()[0])
        self.assertEqual([m["member"] for m in report["members"]], ["z/app", "a/app"])
        self.assertEqual(report["ok"], status == 0)
        return [m["result"]["status"] for m in report["members"]]

    def test_two_current_members_pass(self):
        for project in (self.first, self.second):
            self.cli("lock", cwd=project)
        before = self.files()
        proc = self.cli("workspace", "lock", "--check")
        self.assertLess(proc.stderr.index("lock z/app"), proc.stderr.index("lock a/app"))
        self.assertEqual(proc.stdout.count("up to date"), 2)
        self.assertEqual(self.report(0), ["current", "current"])
        self.assertEqual(self.files(), before)

    def test_stale_and_missing_members_are_all_reported_without_writing(self):
        self.cli("lock", cwd=self.first)
        (self.first / "lib" / "util.crk").write_text("pub fn one() -> i32 { return 2 }\n")
        before = self.files()
        self.assertNotIn("a/app/crank.lock", before)
        proc = self.cli("workspace", "lock", "--check", status=1)
        # The first member is stale; the second is still visited.
        self.assertIn("stale", proc.stdout)
        self.assertIn("missing", proc.stdout)
        self.assertIn("lock a/app", proc.stderr)
        self.assertEqual(self.report(1), ["stale", "missing"])
        self.assertEqual(self.files(), before)

    def test_invalid_package_reports_error_and_continues_to_missing_member(self):
        (self.first / "crank.toml").write_text("[package]\nname = 3\n")
        before = self.files()
        proc = self.cli("workspace", "lock", "--check", status=2)
        self.assertIn("error[E800]", proc.stderr)
        self.assertIn("missing", proc.stdout)
        self.assertEqual(self.report(2), ["error", "missing"])
        self.assertEqual(self.files(), before)

    def test_check_flag_is_required(self):
        before = self.files()
        proc = self.cli("workspace", "lock", status=2)
        self.assertIn("--check", proc.stderr)
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
