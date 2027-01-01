"""Hosted restart replay checks using synthetic timings and no application loads."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tools.bench import profile_lsp_restart as trial


WORKFLOW = ".github/workflows/editor-restart.yml"
TEXT = (trial.bench.ROOT / WORKFLOW).read_text(encoding="utf-8")


class RestartWorkflowTests(unittest.TestCase):
    def test_trial_changes_run_on_both_hosts_and_upload_only_evidence(self):
        paths = TEXT.split("    paths:\n", 1)[1].split("\npermissions:", 1)[0].splitlines()
        for name in (WORKFLOW, "tools/bench/editor_restart.py", "tools/bench/profile_lsp_restart.py",
                     "tools/bench/editor_pairs.py", "tools/bench/benchmark_lsp.py",
                     "tests/test_ci_editor_restart.py", "tests/test_editor_restart.py",
                     "tests/test_lsp_restart_profile.py"):
            self.assertIn("      - " + name, paths)
        self.assertIn("workflow_dispatch:", TEXT)
        self.assertIn("branches: [dev]", TEXT)
        self.assertIn("arch: [x64, arm64]", TEXT)
        self.assertIn("ubuntu-24.04-arm", TEXT)
        self.assertLess(TEXT.index("python -m unittest test_editor_restart test_lsp_restart_profile"),
                        TEXT.index('profile_lsp_restart.py --samples 3 --output "$RUNNER_TEMP/editor-restart.json"'))
        files = TEXT.split("          path: |\n", 1)[1].split("          if-no-files-found:", 1)[0]
        self.assertEqual(textwrap.dedent(files).splitlines(),
                         ["${{ runner.temp }}/host.txt", "${{ runner.temp }}/editor-restart.json"])

    def report(self):
        def row(status):
            timings = dict.fromkeys((*trial.editor_pairs.STAGES, "through_navigation_ms",
                                     "definition_ms", "references_ms"), 100 if status == "miss" else 10)
            timings["open_entry_ms"] = timings["open_import_ms"] = timings["open_ms"] / 2
            return dict(timings, trial=dict(status=status, rechecked=0, bytes=20, modules=2))

        rounds = []
        for order in trial.editor_pairs.orders(3):
            group = {"empty": row("saved")}
            for key in order:
                status = {"base": "ordinary", "candidate": "miss", "control": "hit"}[key]
                group[trial.ARMS[key]] = row(status)
            rounds.append(group)
        projects = {name: dict(rounds=rounds, summary=trial.summarize(rounds)) for name in trial.bench.PROJECTS}
        return dict(format="crank.editor-restart-trial.v1", samples=3, projects=projects)

    def render(self, report):
        source = textwrap.dedent(TEXT.split("<<'PY'\n", 1)[1].split("\n          PY\n", 1)[0])
        with tempfile.TemporaryDirectory() as work, redirect_stdout(io.StringIO()) as output:
            path = Path(work) / "report.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            with patch.object(sys, "argv", ["-", str(path)]):
                exec(compile(source, WORKFLOW, "exec"), {})
        return output.getvalue()

    def test_full_misses_are_visible_and_incomplete_reports_fail(self):
        summary = self.render(self.report())
        self.assertIn("| formatter | restart | 0 | 0 | 3 | 100.00 |", summary)
        self.assertIn("| build_tool | control | 0 | 3 | 0 | 10.00 |", summary)
        for alter in (lambda r: r["projects"].pop("kv"),
                      lambda r: r["projects"]["kv"]["rounds"].pop(),
                      lambda r: r["projects"]["kv"]["rounds"][0].pop("control"),
                      lambda r: r["projects"]["kv"]["summary"]["restart"].update(hits=3)):
            report = self.report()
            alter(report)
            with self.assertRaises(ValueError):
                self.render(report)
