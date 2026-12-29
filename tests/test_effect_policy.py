"""Check the opt-in policy independently of the compiler and against its CLI."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.checks import effect_policy as policy


def report():
    row = {"version": 1, "origins": {}, "uses": {}, "may_unknown": False,
           **{"may_" + name: False for name in policy.EFFECTS}}
    return {"schema": "uni.function_effects", "version": 3, "functions": {"main": row}}


class PolicyTests(unittest.TestCase):
    def invoke(self, data, expected, code=0):
        response = subprocess.CompletedProcess([], code, json.dumps(data).encode())
        output = io.StringIO()
        with patch.object(policy.subprocess, "run", return_value=response) as run, \
                redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(policy.main(["input.crk", "--function", "main",
                                          "--deny", "io", "trap", "--deny", "io"]), expected)
            self.assertEqual(run.call_args.args[0][2], "effects")
        if expected != 2 or output.getvalue():
            return json.loads(output.getvalue())

    def test_report_and_unknown_precedence(self):
        data = report()
        row = data["functions"]["main"]
        first = self.invoke(data, 0)
        self.assertEqual(first["status"], "no_match")
        self.assertEqual(first["deny"], ["io", "trap"])
        row["may_io"] = True
        origin = {"call_chain": ["main", "show"], "operation": "print"}
        row["origins"]["may_io"] = origin
        self.assertEqual(self.invoke(data, 1)["matches"], {"io": origin})
        row["may_unknown"] = True
        self.assertEqual(self.invoke(data, 2)["status"], "unknown")
        row["may_io"] = row["may_unknown"] = False
        row["uses"]["unknown"] = ["main", "operation"]
        self.assertEqual(self.invoke(data, 2)["status"], "unknown")

    def test_missing_or_unusable_data_never_pass(self):
        for key in ("may_unknown", "may_io", "may_release", "uses", "origins"):
            data = report()
            del data["functions"]["main"][key]
            self.assertIsNone(self.invoke(data, 2))
        data = report()
        data["functions"]["main"]["may_io"] = 0
        self.assertIsNone(self.invoke(data, 2))
        self.assertIsNone(self.invoke(dict(report(), functions={}), 2))
        self.assertIsNone(self.invoke(dict(report(), version=4), 2))
        self.assertIsNone(self.invoke(report(), 2, code=1))


class PolicyIntegrationTests(unittest.TestCase):
    def test_cli_inspects_reachable_effects_without_running_source(self):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text('fn show() { print(42) } fn main() { show() }\n')
            result = subprocess.run([sys.executable, "-m", "tools.checks.effect_policy", entry,
                                     "--function", "main", "--deny", "io"],
                                    cwd=policy.CRANK.parent, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stderr)
            finding = json.loads(result.stdout)
            self.assertEqual(finding["matches"]["io"]["call_chain"], ["main", "show"])
