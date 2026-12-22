"""Run the VS Code process task template with a saved file in a nested project."""
from hashlib import sha256
import json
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

    def invoke(self, label):
        task = self.tasks[label]
        self.assertEqual(task["type"], "process")
        self.assertEqual(task["command"], "crank")
        self.assertNotIn("runOn", task.get("runOptions", {}))
        variables = {"${file}": str(self.active), "${fileDirname}": str(self.active.parent)}
        args = [variables.get(arg, arg) for arg in task["args"]]
        result = subprocess.run([sys.executable, ROOT / "crank", *args],
                                cwd=variables[task["options"]["cwd"]],
                                text=True, capture_output=True, timeout=100)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_selected_tests_on_all_engines(self):
        for label, name in (("Crank test current file", "helper"),
                            ("Crank test project entry", "entry")):
            with self.subTest(label=label):
                output = self.invoke(label)
                for prefix in ("", "[native] ", "[wasm] ", "[direct-wasm] "):
                    self.assertIn(f"PASS {prefix}{name}", output.splitlines())

    def test_selected_benchmarks(self):
        for label, value in (("Crank benchmark current program", b"42"),
                             ("Crank benchmark project entry", b"73")):
            with self.subTest(label=label):
                report = json.loads(self.invoke(label))
                self.assertTrue(report["ok"])
                self.assertEqual(len(report["samples_ns"]), 5)
                self.assertIn(report["stdout_sha256"],
                              [sha256(value + eol).hexdigest() for eol in (b"\n", b"\r\n")])
