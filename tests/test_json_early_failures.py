"""check, run and test --json print one object for a failure before evaluation, as for a semantic error."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CRANK = Path(__file__).resolve().parents[1] / "crank"
WRAP = 'pub fn width() -> i32 { return 3 }\n'
MAIN = 'import "shared:text/wrap"\nfn main() { print(wrap.width()) }\ntest "width" { assert(wrap.width() > 0) }\n'
CONFIG = '[package]\nname = "demo"\n[collections]\nshared = "../shared"\n'
COMMANDS = ("check", "run", "test")


class EarlyFailureCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name).resolve()
        self.app = self.top / "app"
        self.write("app/crank.toml", CONFIG)
        self.write("shared/text/wrap.crk", WRAP)
        self.main = self.write("app/main.crk", MAIN)

    def write(self, name, text):
        path = self.top / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def cli(self, *args, cwd=None):
        return subprocess.run([sys.executable, CRANK, *map(str, args)], cwd=cwd or self.top,
                              capture_output=True, text=True, timeout=120)

    def failure(self, *args, cwd=None):
        """The one object of a failed --json command: status 1 and nothing for a person to read."""
        proc = self.cli(*args, "--json", cwd=cwd)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stderr, "")
        result = json.loads(proc.stdout)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["output"], [])
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        return result

    def stale_lock(self):
        locked = self.cli("lock", cwd=self.app)
        self.assertEqual(locked.returncode, 0, locked.stderr)
        self.write("shared/text/wrap.crk", WRAP + "// changed\n")


class EarlyFailureTests(EarlyFailureCase):
    def semantic_keys(self, command):
        broken = self.write("semantic.crk", "fn main() { let x: i32 = true }\n")
        return sorted(self.failure(command, broken))

    def test_stale_lock_is_an_issue_in_json(self):
        self.stale_lock()
        for command in COMMANDS:
            with self.subTest(command=command):
                result = self.failure(command, self.main)
                self.assertEqual(sorted(result), self.semantic_keys(command))
                self.assertEqual(result["action"], command)
                (issue,) = result["issues"]
                self.assertEqual((issue["code"], issue["line"], issue["column"]), ("E802", 1, 1))
                self.assertIn("crank.lock", issue["message"])
                self.assertIn("crank lock", issue["hint"])
                (text,) = result["diagnostics"]
                self.assertIn("error[E802]", text)
                self.assertIn(f"{self.main}:1:1", text)

    def test_stale_lock_without_json_keeps_standard_error(self):
        self.stale_lock()
        for command in COMMANDS:
            with self.subTest(command=command):
                proc = self.cli(command, self.main)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn(f"{self.main}:1:1: error[E802]", proc.stderr)
                self.assertIn("help: Run crank lock", proc.stderr)
                rendered = self.failure(command, self.main)["diagnostics"][0]
                self.assertEqual(proc.stderr, rendered + "\n")

    def test_unlocked_and_fresh_lock_still_succeed(self):
        self.stale_lock()
        for extra in (["--unlocked"], []):
            proc = self.cli("check", self.main, "--json", *extra)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            result = json.loads(proc.stdout)
            self.assertTrue(result["ok"])
            self.assertEqual(result["issues"], [])
            self.assertEqual(result["output"], ["Type and access checks passed."])
            self.assertEqual(self.cli("lock", cwd=self.app).returncode, 0)

    def test_parse_and_import_faults_match_semantic_failures(self):
        parse = self.write("parse.crk", "fn main() { let x: i32 = \n")
        missing = self.write("missing.crk", "import nope.{a}\nfn main() {}\n")
        for command in COMMANDS:
            for path, code in ((parse, "E002"), (missing, "E202")):
                with self.subTest(command=command, code=code):
                    result = self.failure(command, path)
                    self.assertEqual(sorted(result), self.semantic_keys(command))
                    self.assertEqual([issue["code"] for issue in result["issues"]], [code])
                    self.assertIn(f"error[{code}]", result["diagnostics"][0])
                    plain = self.cli(command, path)
                    self.assertEqual((plain.returncode, plain.stdout), (1, ""))
                    self.assertEqual(plain.stderr, result["diagnostics"][0] + "\n")

    def test_a_fault_after_the_checker_is_an_issue_too(self):
        """E212 comes from lowering, R010 from the run."""
        foreign = self.write("foreign.crk", 'extern "C" fn add(a: i32) -> i32;\nfn main() { unsafe { print(add(1)) } }\n')
        trap = self.write("trap.crk", "fn main() {\n    assert(1 > 2)\n}\n")
        for command, path, code, line in (("check", foreign, "E212", 1), ("run", trap, "R010", 2)):
            with self.subTest(command=command):
                result = self.failure(command, path)
                self.assertEqual([(issue["code"], issue["line"]) for issue in result["issues"]], [(code, line)])
                self.assertIn(f"error[{code}]", result["diagnostics"][0])

    def test_project_discovery_and_missing_file_have_no_invented_code(self):
        outside = self.top / "elsewhere"
        outside.mkdir()
        for command in COMMANDS:
            with self.subTest(command=command):
                result = self.failure(command, cwd=outside)
                self.assertEqual(sorted(result), self.semantic_keys(command))
                self.assertEqual(result["issues"], [])
                self.assertIn("No crank.toml at or above", result["diagnostics"][0])
                absent = self.failure(command, self.top / "absent.crk")
                self.assertEqual(absent["issues"], [])
                self.assertIn("absent.crk", absent["diagnostics"][0])
        plain = self.cli("check", cwd=outside)
        self.assertEqual((plain.returncode, plain.stdout), (1, ""))
        self.assertIn("error: No crank.toml at or above", plain.stderr)

    def test_all_backends_report_before_any_build(self):
        self.stale_lock()
        semantic = self.write("semantic.crk", "fn main() { let x: i32 = true }\n")
        for path, code in ((self.main, "E802"), (semantic, "E103")):
            with self.subTest(code=code):
                result = self.failure("test", path, "--backend", "all")
                self.assertEqual([issue["code"] for issue in result["issues"]], [code])
                self.assertEqual(result["action"], "test")

    def test_native_coverage_keeps_its_keys_and_gains_issues(self):
        self.stale_lock()
        result = self.failure("test", self.main, "--backend", "native", "--native-coverage")
        self.assertEqual(result["failed"], [])
        self.assertEqual([issue["code"] for issue in result["issues"]], ["E802"])

    def test_compiled_run_without_a_json_result_keeps_standard_error(self):
        self.stale_lock()
        proc = self.cli("run", self.main, "--backend", "native", "--json")
        self.assertEqual((proc.returncode, proc.stdout), (1, ""))
        self.assertIn("error[E802]", proc.stderr)

    def test_documentation_tests_keep_their_shape(self):
        result = self.failure("test", self.top / "absent.md", "--docs")
        self.assertEqual((result["passed"], result["total"], result["examples"]), (0, 0, []))
        self.assertIn("absent.md", result["diagnostics"][0])


if __name__ == "__main__":
    unittest.main()
