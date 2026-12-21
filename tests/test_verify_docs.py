"""The opt-in checked documentation phase and its evidence."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class VerifyDocsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.source = self.folder / "api.crk"
        self.output = self.folder / "receipt"

    def verify(self, *paths):
        command = [sys.executable, ROOT / "crank", "verify", "--phase", "docs", "--output-dir", self.output]
        for path in paths or (self.source,):
            command.extend(["--checked-docs", path])
        completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertTrue((self.output / "checked-docs.json").is_file(), completed.stdout + completed.stderr)
        report = json.loads((self.output / "checked-docs.json").read_text(encoding="utf-8"))
        return completed, report

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "requires compiled doc engines")
    def test_runs_checked_ids_once_and_preserves_no_run(self):
        self.source.write_text(
            '/// ```crk test\n'
            '/// fn main() { print(42) } // output: 42\n'
            '/// ```\n'
            '/// ```crk test no-run\n'
            '/// test "would trap" { assert(false) }\n'
            '/// ```\n'
            '/// ```crk test\n'
            '/// test "addition" { assert_equal(39 + 3, 42) }\n'
            '/// ```\n'
            '/// ```crk\n'
            '/// an ordinary fragment is never compiled\n'
            '/// ```\n'
            'fn api() {}\n',
            encoding="utf-8",
        )
        completed, report = self.verify(self.folder, self.source, self.source)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual((report["passed"], report["total"]), (3, 3))
        first, second, third = report["examples"]
        common = {"file": self.source.resolve().as_posix(), "kind": "fn", "name": "api", "occurrence": 1}
        self.assertEqual(first["id"], {**common, "ordinal": 1})
        self.assertEqual(second["id"], {**common, "ordinal": 2})
        self.assertEqual(third["id"], {**common, "ordinal": 3})
        self.assertEqual((first["actions"], second["actions"], third["actions"]), (["run"], ["check"], ["test"]))

    def test_checked_tests_cannot_use_ungranted_clock_and_bad_output_fails(self):
        (self.folder / "crank.toml").write_text('[permissions]\nproject = ["clock", "output"]\n')
        self.source.write_text(
            '/// ```crk test\n'
            '/// test "clock" (host: Host) {\n'
            '///     let clock = time.monotonic(host)\n'
            '///     print(time.as_nanos(time.since_epoch(clock)))\n'
            '/// }\n'
            '/// ```\n'
            '/// ```crk test\n'
            '/// fn main() { print(42) } // output: 17\n'
            '/// ```\n'
            'fn api() {}\n',
            encoding="utf-8",
        )
        completed, report = self.verify()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertFalse(report["ok"])
        self.assertEqual((report["passed"], report["total"]), (0, 2))
        first, second = report["examples"]
        self.assertIn("error[E410]", first["reason"])
        self.assertIn("uses clock", first["reason"])
        self.assertIn("output differs", second["reason"])

    def test_source_manifest_can_refuse_stdio(self):
        (self.folder / "crank.toml").write_text("[permissions]\nproject = []\n")
        self.source.write_text(
            '/// ```crk test\n'
            '/// fn main() { print(42) }\n'
            '/// ```\n'
            'fn api() {}\n',
            encoding="utf-8",
        )
        completed, report = self.verify()
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        example, = report["examples"]
        self.assertIn("error[E410]", example["reason"])
        self.assertIn("uses output", example["reason"])
