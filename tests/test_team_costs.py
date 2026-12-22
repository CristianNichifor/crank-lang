"""Release evidence for the two scoped-team benchmark arms."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts.check_team_costs import team_costs


class TeamCostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Evidence", "-c", "user.email=evidence@example.test",
                 "-c", "commit.gpgsign=false", *args], cwd=cls.root, text=True, stderr=subprocess.PIPE,
            ).strip()

        git("init")
        git("commit", "--allow-empty", "-m", "baseline")
        cls.base = git("rev-parse", "HEAD")
        (cls.root / "program").write_text("candidate")
        git("add", "program")
        git("commit", "-m", "candidate")
        cls.candidate = git("rev-parse", "HEAD")
        git("commit", "--allow-empty", "-m", "promotion")
        cls.tree = git("rev-parse", "HEAD^{tree}")

    def setUp(self):
        rows = []
        for engine in ("direct", "clang"):
            for metric, value in (("executed total", 25), ("executed op_weight", 2),
                                  ("executed copy_bytes", 1), ("executed fill_bytes", 4),
                                  ("executed cost", 27.625), ("result", "0 ")):
                rows.append(dict(suite=engine + "-wasm", key=f"worker-team {engine} {metric}",
                                 candidate=value, base=value))
        self.payload = dict(format="unified.bench-changed.v1", base=self.base, candidate=self.candidate,
                            suites=["direct-wasm", "clang-wasm"], evidence=rows,
                            tools=dict.fromkeys(("python", "clang", "node", "wasm profiler", "benchmark probes"), "v1"))

    def check(self, **changes):
        return team_costs({**self.payload, **changes}, self.tree, root=self.root)

    def test_promoted_tree_can_reuse_measurements(self):
        data = json.loads(json.dumps(self.check()))
        self.assertEqual(data["revisions"]["candidate"]["tree"], self.tree)
        self.assertEqual(data["measurements"]["direct-wasm"]["candidate"]["cost"], 27.625)
        self.assertEqual(data["measurements"]["clang-wasm"]["base"]["total"], 25)

    def test_requires_available_distinct_commits_and_exact_tree(self):
        for changes in (dict(candidate="HEAD"), dict(candidate=self.base), dict(candidate=self.tree),
                        dict(base=self.candidate), dict(base="0"*40), dict(tools={})):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.check(**changes)

    def test_both_arms_require_complete_consistent_measurements(self):
        rows = self.payload["evidence"]
        for broken in (rows[:-1], rows + rows[:1], rows[6:]):
            with self.assertRaises(ValueError):
                self.check(evidence=broken)
        for index, value in ((0, True), (1, -1), (2, 1.1), (4, float("nan")), (4, 27), (11, "1 ")):
            for arm in ("candidate", "base"):
                broken = list(rows)
                broken[index] = {**rows[index], arm: value}
                with self.subTest(index=index, arm=arm), self.assertRaises(ValueError):
                    self.check(evidence=broken)
