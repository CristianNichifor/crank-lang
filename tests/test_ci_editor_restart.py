"""Hosted restart replay checks using synthetic timings and no application loads."""
from contextlib import redirect_stdout
import io
from itertools import count
from types import SimpleNamespace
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
                     "tests/test_lsp_restart_profile.py", "tests/test_lsp_restart_stdio.py"):
            self.assertIn("      - " + name, paths)
        self.assertIn("workflow_dispatch:", TEXT)
        self.assertIn("branches: [dev]", TEXT)
        self.assertIn("arch: [x64, arm64]", TEXT)
        self.assertIn("ubuntu-24.04-arm", TEXT)
        self.assertLess(TEXT.index("python -m unittest test_editor_restart test_lsp_restart_profile test_lsp_restart_stdio"),
                        TEXT.index('profile_lsp_restart.py --samples 6 --profile-navigation --output "$RUNNER_TEMP/editor-restart.json"'))
        files = TEXT.split("          path: |\n", 1)[1].split("          if-no-files-found:", 1)[0]
        self.assertEqual(textwrap.dedent(files).splitlines(),
                         ["${{ runner.temp }}/host.txt", "${{ runner.temp }}/editor-restart.json"])

    def report(self):
        def row(status, order):
            timings = dict.fromkeys((*trial.editor_pairs.STAGES, "through_navigation_ms",
                                     "definition_ms", "references_ms"), 100 if status == "miss" else 10)
            timings["open_entry_ms"] = timings["open_import_ms"] = timings["open_ms"] / 2
            timings["definition_ms"] = timings["references_ms"] = timings["navigation_ms"] / 2
            return dict(timings, navigation_order=list(order), samples=1, server_exit=0, parity="passed",
                        trial=dict(status=status, rechecked=5 if status == "miss" else 0, bytes=20, modules=5))

        rounds = []
        methods = trial.bench.NAVIGATION
        for i, order in enumerate(trial.editor_pairs.orders(6)):
            nav = methods[::-1] if i % 2 else methods
            group = {"empty": row("saved", nav)}
            for key in order:
                status = {"base": "ordinary", "candidate": "miss", "control": "hit"}[key]
                group[trial.ARMS[key]] = row(status, nav)
            rounds.append(group)
        profiles = {}
        for order in (methods, methods[::-1]):
            traces = profiles[order[0]] = {}
            for arm, status in (("ordinary", "ordinary"), ("restart", "hit")):
                traces[arm] = row(status, order)
                traces[arm]["trial"]["lookups"] = [
                    dict(method=m, handler_ms=4, rechecks=[dict(module="main.crk", ms=2)],
                         store_hits=0, store_misses=1) for m in order]
        projects = {name: dict(rounds=rounds, summary=trial.summarize(rounds), profiles=profiles,
                               by_first_request=trial.split_navigation(rounds)) for name in trial.bench.PROJECTS}
        for name, project in projects.items():
            private = []
            for n in range(len(trial.PRIVATE_ARMS)):
                group = {}
                for arm in trial.PRIVATE_ARMS[n:] + trial.PRIVATE_ARMS[:n]:
                    group[arm] = row("miss" if arm == "restart" else arm, methods)
                    if arm in ("partial", "selective"):
                        files = [trial.bench.PROJECTS[name][0]]
                        if arm == "partial": files.append("main.crk")
                        group[arm]["trial"].update(status="partial", rechecked=len(files), checked_files=files,
                                                   module_check_ms=dict.fromkeys(files, 2),
                                                   validate_ms=5, read_ms=6)
                private.append(group)
            seed = project["rounds"][-1]["empty"]["trial"]
            project["private_edit"] = dict(rounds=private, summary=trial.private_summary(name, private, seed))
        return dict(format="crank.editor-restart-trial.v1", samples=6, projects=projects)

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
        self.assertIn("| formatter | restart | 0 | 0 | 6 | 100.00 |", summary)
        self.assertIn("| build_tool | control | 0 | 6 | 0 | 10.00 |", summary)
        self.assertIn("definition | restart | 0 | 100.00 | 100.00 | hit | 4.00/4.00 | 1/1 | 2.00/2.00 | 1/1", summary)
        first = trial.bench.NAVIGATION[0]
        for alter in (lambda r: r["projects"]["kv"]["profiles"][first]["restart"]["trial"]["lookups"].reverse(),
                      lambda r: r["projects"]["kv"]["profiles"][first].pop("ordinary"),
                      lambda r: r["projects"]["kv"]["rounds"][0]["ordinary"]["navigation_order"].reverse(),
                      lambda r: r["projects"]["kv"]["by_first_request"][first]["restart"].update(hits=1),
                      lambda r: r["projects"].pop("kv"),
                      lambda r: r["projects"]["kv"]["rounds"].pop(),
                      lambda r: r["projects"]["kv"]["rounds"][0].pop("control"),
                      lambda r: r["projects"]["kv"]["summary"]["restart"].update(hits=3)):
            report = self.report()
            alter(report)
            with self.assertRaises(ValueError):
                self.render(report)

    def test_private_replay_rejects_stale_hits_and_wrong_rechecks(self):
        report = self.report()
        self.assertIn("| kv | partial | 4 | 0 | 0 |", self.render(report))
        self.assertIn("| kv | selective | 4 | 0 | 4 |", self.render(report))
        seed = report["projects"]["kv"]["rounds"][-1]["empty"]["trial"]
        rounds = report["projects"]["kv"]["private_edit"]["rounds"]
        with patch.dict(rounds[0]["selective"]["trial"], checked_files=["main.crk"]):
            with self.assertRaises(ValueError): trial.private_summary("kv", rounds, seed)
        with patch.dict(rounds[0]["partial"]["trial"]):
            del rounds[0]["partial"]["trial"]["module_check_ms"]
            with self.assertRaises(ValueError): self.render(report)
        for key, bad in (("bytes", 12), ("modules", 3), ("validate_ms", 3)):
            with self.subTest(key=key), patch.dict(rounds[0]["partial"]["trial"], {key: bad}):
                with self.assertRaises(ValueError): trial.private_summary("kv", rounds, seed)
        with patch.dict(rounds[1]["restart"]["trial"], rechecked=2):
            with self.assertRaises(ValueError): trial.private_summary("kv", rounds, seed)
        rounds[0]["restart"]["trial"]["status"] = "hit"
        with self.assertRaises(ValueError): trial.private_summary("kv", rounds, seed)
        rounds[0]["restart"]["trial"]["status"] = "miss"
        rounds[2]["partial"]["trial"]["checked_files"][0] = "other.crk"
        with self.assertRaises(ValueError): trial.private_summary("kv", rounds, seed)

    def test_trace_counts_only_first_pair_and_restores_hooks(self):
        from crank_lang.tooling.lsp_index import IndexStore
        cache = SimpleNamespace(store_hits=0, store_misses=0)
        server = SimpleNamespace(parse_cache=cache)

        def handle(server, message):
            IndexStore._recheck(None, None, "main.crk")
            cache.store_hits += 1
            cache.store_misses += 2

        stats = {}
        with (patch.object(trial.lsp_server.Server, "handle", handle),
              patch.object(IndexStore, "_recheck") as recheck,
              patch.object(trial, "perf_counter_ns", side_effect=count(0, 1000000))):
            with trial.trace_navigation(stats):
                for method in ("textDocument/didOpen", *trial.bench.NAVIGATION, *trial.bench.NAVIGATION):
                    trial.lsp_server.Server.handle(server, {"method": method})
            self.assertIs(IndexStore._recheck, recheck)
            self.assertIs(trial.lsp_server.Server.handle, handle)
            self.assertEqual(recheck.call_count, 5)
        self.assertEqual(stats["lookups"], [
            dict(method=m, handler_ms=3, store_hits=1, store_misses=2, rechecks=[dict(module="main.crk", ms=1)])
            for m in trial.bench.NAVIGATION])
