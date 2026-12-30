"""Run the VS Code process task template with a saved file in a nested project."""
from hashlib import sha256
import json
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EditorTaskTests(unittest.TestCase):
    def setUp(self):
        template = json.loads((ROOT / "tools/editor/tasks.json").read_text())
        self.tasks = {task["label"]: task for task in template["tasks"]}
        self.inputs = {entry["id"] for entry in template.get("inputs", [])}
        folder = tempfile.TemporaryDirectory(prefix="editor workspace ")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        (root / "crank.toml").write_text("")
        member = root / "member"
        self.active = member / "src" / "helper.crk"
        self.active.parent.mkdir(parents=True)
        (member / "crank.toml").write_text('[build]\nentry = "app.crk"\n')
        (member / "app.crk").write_text(
            'fn main() { print(73) }\n\ntest "entry" { assert(true) }\n')
        self.active.write_text(
            'fn main() { print(42) }\n\ntest "helper" { assert(true) }\n')

    def run_task(self, label, answers=None):
        """Run a task as VS Code would, with answers standing in for its input prompts."""
        task = self.tasks[label]
        self.assertEqual(task["type"], "process")
        self.assertEqual(task["command"], "crank")
        self.assertNotIn("runOn", task.get("runOptions", {}))
        variables = {"${file}": str(self.active), "${fileDirname}": str(self.active.parent)}
        for name, answer in (answers or {}).items():
            self.assertIn(name, self.inputs)
            variables[f"${{input:{name}}}"] = answer
        args = [variables.get(arg, arg) for arg in task["args"]]
        self.assertFalse([arg for arg in args if "${" in arg], "unresolved task variable")
        return subprocess.run([sys.executable, ROOT / "crank", *args],
                              cwd=variables[task["options"]["cwd"]],
                              text=True, capture_output=True, timeout=100)

    def invoke(self, label, answers=None):
        result = self.run_task(label, answers)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_filtered_task_runs_matching_tests_only(self):
        label = "Crank test current file (filtered)"
        self.active.write_text('fn main() { print(42) }\n\ntest "helper adds" { assert(true) }\n\n'
                               'test "unrelated" { assert(true) }\n')
        # A process task passes the answer as one argument: the space needs no quoting.
        lines = self.invoke(label, {"crankTestFilter": "helper adds"}).splitlines()
        for prefix in ("", "[native] ", "[wasm] ", "[direct-wasm] "):
            self.assertIn(f"PASS {prefix}helper adds", lines)
        self.assertFalse([line for line in lines if line.endswith("unrelated")], lines)
        # An empty answer selects every test.
        lines = self.invoke(label, {"crankTestFilter": ""}).splitlines()
        self.assertIn("PASS helper adds", lines)
        self.assertIn("PASS unrelated", lines)
        missing = self.run_task(label, {"crankTestFilter": "absent"})
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--filter 'absent' matches none of the 2 tests in", missing.stdout + missing.stderr)

    def test_selected_tests_on_all_engines(self):
        for label, name in (("Crank test current file", "helper"),
                            ("Crank test project entry", "entry")):
            with self.subTest(label=label):
                output = self.invoke(label)
                for prefix in ("", "[native] ", "[wasm] ", "[direct-wasm] "):
                    self.assertIn(f"PASS {prefix}{name}", output.splitlines())

    def test_test_tasks_report_source_locations(self):
        for label, path in (("Crank test current file", self.active),
                            ("Crank test project entry", self.active.parent.parent / "app.crk")):
            with self.subTest(label=label):
                path.write_text('fn main() { print(missing) }\n')
                task = self.tasks[label]
                matcher = task["problemMatcher"]
                self.assertEqual(matcher["fileLocation"], "absolute")
                pattern = matcher["pattern"]
                args = [str(self.active) if arg == "${file}" else arg for arg in task["args"]]
                result = subprocess.run([sys.executable, ROOT / "crank", *args],
                                        cwd=self.active.parent, text=True, capture_output=True, timeout=100)
                self.assertNotEqual(result.returncode, 0)
                matches = [m for line in (result.stdout + result.stderr).splitlines()
                           if (m := re.match(pattern["regexp"], line))]
                self.assertEqual(len(matches), 1, result.stdout + result.stderr)
                match = matches[0]
                self.assertEqual(Path(match[pattern["file"]]), path)
                self.assertEqual((match[pattern["line"]], match[pattern["column"]]), ("1", "19"))
                self.assertEqual(match[pattern["severity"]], "error")
                self.assertEqual(match[pattern["code"]], "E101")
                self.assertIn("missing", match[pattern["message"]])

    def test_selected_benchmarks(self):
        for label, value in (("Crank benchmark current program", b"42"),
                             ("Crank benchmark project entry", b"73")):
            with self.subTest(label=label):
                report = json.loads(self.invoke(label))
                self.assertTrue(report["ok"])
                self.assertEqual(len(report["samples_ns"]), 5)
                self.assertIn(report["stdout_sha256"],
                              [sha256(value + eol).hexdigest() for eol in (b"\n", b"\r\n")])
