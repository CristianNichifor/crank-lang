"""Small untimed controls for the hosted parcel workspace trial."""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.collection_graph import collection_graph
from crank_lang.frontend.permissions import Permissions
from tools.bench import parcel_profile, parcel_workspace as parcel
from tools.bench.edit_support import canonical_ir_sha256


ROOT = Path(__file__).resolve().parents[1]


class ParcelScalingTests(unittest.TestCase):
    def test_permissions_are_part_of_the_reference_digest(self):
        permissions = Permissions("crank.toml", (("project", ("input",)),), (("rates", "/one"),))
        digest = canonical_ir_sha256(permissions)
        self.assertEqual(digest, canonical_ir_sha256(replace(permissions)))
        for change in (dict(config="other.toml"), dict(limits=()), dict(roots=(("rates", "/two"),))):
            self.assertNotEqual(digest, canonical_ir_sha256(replace(permissions, **change)))

    def test_shared_tariff_and_region_boundaries(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            entries, prices = parcel.workspace(root, 2, 3)
            graphs = [collection_graph(entry) for entry in entries]
            for graph in graphs:
                self.assertTrue(graph.ok)
                self.assertEqual(len(graph.roots), 6)
                self.assertEqual(len(graph.edges), 8)
                self.assertEqual(sum(name == "tariff" for _, name in graph.edges), 3)
            self.assertEqual(graphs[0].roots, graphs[1].roots)
            self.assertTrue(set(graphs[0].roots.values()).isdisjoint(graphs[2].roots.values()))
            phases = list(parcel.stages(root, entries, prices, 3))
            self.assertEqual([zone for _, phase, zone in phases if phase == "broken"],
                             ["zone0", "zone1", "zone0"])
            self.assertEqual(prices, {"zone0": 175, "zone1": 151})

    def test_phase_totals_split_nested_work_without_double_counting(self):
        def event(i, parent, label, inclusive, exclusive):
            return dict(id=i, parent_id=parent, phase=label, inclusive_ns=inclusive,
                        exclusive_ns=exclusive)

        events = [
            event(3, 2, "resolve roots", 4, 4),
            event(2, 1, "semantic session collection graph", 6, 2),
            event(1, 0, "semantic session manifest verification", 9, 3),
            event(4, 0, "semantic session hit return copy", 8, 8),
            event(0, None, parcel_profile.ROOT, 20, 3),
        ]
        report = parcel_profile.attribute(events)
        self.assertEqual(report["total_ns"], 20)
        self.assertEqual({k: v for k, v in report["phases_ns"].items() if v},
                         {"other": 3, "graph": 6, "verify": 3, "return_copy": 8})
        with self.assertRaisesRegex(ValueError, "reconcile"):
            parcel_profile.attribute(events[1:])

    def test_profiled_session_agrees_with_fresh_compilation(self):
        command = [sys.executable, "-I", "-S", ROOT / "crank_lang/incremental/compiler_bootstrap.py",
                   ROOT / "tools/bench/parcel_workspace.py", "--verify-only", "--scale", "tariff", "--profile"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
