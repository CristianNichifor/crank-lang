"""Check the filtered test task of the VS Code template without running the compiler."""
import json
import re
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from crank_lang.tooling.run_tests import Case, select  # noqa: E402

FILTERED = "Crank test current file (filtered)"
EARLIER = {
    "Crank test current file": ["test", "${file}", "--backend", "all"],
    "Crank benchmark current program": ["bench", "${file}", "--repeat", "5", "--json"],
    "Crank test project entry": ["test", "--backend", "all"],
    "Crank benchmark project entry": ["bench", "--repeat", "5", "--json"],
}


class FilteredTaskTemplateTests(unittest.TestCase):
    def setUp(self):
        self.template = json.loads((ROOT / "tools/editor/tasks.json").read_text())
        self.tasks = {task["label"]: task for task in self.template["tasks"]}

    def test_filtered_task_argument_order(self):
        task = self.tasks[FILTERED]
        self.assertEqual(task["args"],
                         ["test", "${file}", "--filter", "${input:crankTestFilter}", "--backend", "all"])
        # The option and its value are separate arguments of a process task: no shell splits the answer.
        self.assertEqual((task["type"], task["command"]), ("process", "crank"))
        self.assertEqual(task["options"], {"cwd": "${fileDirname}"})
        self.assertEqual(task["group"], "test")
        self.assertNotIn("runOn", task.get("runOptions", {}))
        self.assertEqual(task["problemMatcher"], self.tasks["Crank test current file"]["problemMatcher"])

    def test_filter_prompt_is_defined_once_and_optional(self):
        entries = [entry for entry in self.template["inputs"] if entry["id"] == "crankTestFilter"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["type"], "promptString")
        self.assertEqual(entries[0]["default"], "")
        self.assertTrue(entries[0]["description"])
        self.assertNotIn("password", entries[0])

    def test_every_input_reference_has_a_definition(self):
        defined = {entry["id"] for entry in self.template.get("inputs", [])}
        used = {name for task in self.template["tasks"] for arg in task["args"]
                for name in re.findall(r"\$\{input:([^}]+)\}", arg)}
        self.assertEqual(used, {"crankTestFilter"})
        self.assertLessEqual(used, defined)

    def test_earlier_tasks_are_unchanged_and_first(self):
        labels = [task["label"] for task in self.template["tasks"]]
        self.assertEqual(labels, [*EARLIER, FILTERED])
        self.assertEqual(self.template["version"], "2.0.0")
        for label, args in EARLIER.items():
            with self.subTest(label=label):
                self.assertEqual(self.tasks[label]["args"], args)
                self.assertFalse([arg for arg in args if "${input:" in arg])

    def test_filter_text_selects_by_substring(self):
        found = [Case(0, "helper adds", None, "a.crk:1:1"), Case(1, "unrelated", None, "a.crk:3:1")]
        selected, line = select(found, "helper adds", "a.crk")
        self.assertEqual([case.name for case in selected], ["helper adds"])
        self.assertEqual(line, "selected 1 of 2 tests matching 'helper adds'")
        # The prompt's empty default keeps every test.
        self.assertEqual(select(found, "", "a.crk")[0], found)
        with self.assertRaisesRegex(ValueError, "--filter 'Helper' matches none of the 2 tests in a.crk"):
            select(found, "Helper", "a.crk")

    def test_guide_names_the_task_and_command(self):
        guide = " ".join((ROOT / "docs/guides/editor-projects.md").read_text().split())
        self.assertIn(f"**{FILTERED}**", guide)
        self.assertIn("`crank test FILE --filter TEXT --backend all`", guide)
        self.assertIn("`inputs`", guide)


if __name__ == "__main__":
    unittest.main()
