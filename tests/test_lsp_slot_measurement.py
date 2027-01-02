"""Synthetic sessions and oracle checks for the live-project comparison."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tools.bench import profile_lsp_slots as slots


def sample(entry, arm, elapsed):
    row = dict.fromkeys(slots.STAGES, 10)
    event = dict(entry=str(entry), aligned=0 if arm == "base" else 1,
                 reused=[str(slots.BUNDLED_CORE / "io.crk")])
    return dict(row, open_entry_ms=elapsed - 10, open_ms=elapsed, through_navigation_ms=elapsed + 10,
                events=[event], parity="passed")


class SlotTrial(unittest.TestCase):
    def test_paired_before_aggregating_and_no_borrow_is_valid(self):
        entry = Path.cwd() / "main.crk"
        groups = []
        for order, elapsed in zip(slots.editor_pairs.orders(3), ((100, 400, 600), (500, 500, 600), (300, 600, 600))):
            times = dict(zip(slots.editor_pairs.ARMS, elapsed))
            groups.append({arm: sample(entry, arm, times[arm]) for arm in order})
        groups[0]["candidate"]["events"] = []
        result = slots.summarize(groups, entry)
        self.assertEqual(result["open_ms"]["candidate_over_base"], 2)
        self.assertEqual(result["open_ms"]["control_range"], [1, 1.5])
        self.assertEqual(result["candidate"]["aligned"], [0, 1, 1])
        self.assertEqual(result["control"]["events"], 3)
        for key, value in (("aligned", -1), ("aligned", 1), ("entry", "wrong"), ("reused", [str(entry)])):
            with patch.dict(groups[1]["base"]["events"][0], {key: value}), self.assertRaises(ValueError):
                slots.summarize(groups, entry)
        for key, value in (("parity", "failed"), ("open_ms", 0), ("donor_ms", float("nan"))):
            with patch.dict(groups[2]["control"], {key: value}), self.assertRaises(ValueError):
                slots.summarize(groups, entry)
        for key in ("move_ms", "edit_navigation_ms", "undo_navigation_ms", "move_navigation_ms",
                    "invalidate_navigation_ms", "repair_navigation_ms"):
            self.assertEqual(result[key]["medians"]["candidate"], 10)
            with patch.dict(groups[1]["candidate"], {key: float("nan")}), self.assertRaises(ValueError):
                slots.summarize(groups, entry)
        del groups[1]["base"]
        with self.assertRaises(ValueError):
            slots.summarize(groups, entry)

    def test_same_workspace_for_each_arm_and_unique_child_stats(self):
        calls = []

        def observe(arm, roots, path):
            calls.append((arm, roots, path))
            return sample(roots[1] / "main.crk", arm, 100)

        with (patch.object(slots.shutil, "copytree"), patch.object(slots, "inputs", side_effect=lambda *a: a),
              patch.object(slots, "session", observe)):
            result = slots.compare(3)
        self.assertEqual(len(result["projects"]), 6)
        self.assertEqual(len(set(path for _, _, path in calls)), 54)
        for index, (donor, recipient) in enumerate(slots.PAIRS):
            subset = calls[9 * index:9 * index + 9]
            self.assertEqual([arm for arm, _, _ in subset], [a for order in slots.editor_pairs.orders(3) for a in order])
            self.assertEqual(len({roots for _, roots, _ in subset}), 1)
            self.assertEqual(tuple(p.name for p in subset[0][1]), (donor, recipient))
        with redirect_stdout(StringIO()) as table:
            slots.report(result)
        self.assertIn("kv → formatter | open_ms | 100.00 | 100.00 | 100.00", table.getvalue())
        self.assertIn("kv → formatter | move_navigation_ms | 10.00", table.getvalue())
        del result["projects"]["kv → formatter"]["summary"]["move_navigation_ms"]
        with redirect_stdout(StringIO()) as older:
            slots.report(result)
        self.assertNotIn("kv → formatter | move_navigation_ms", older.getvalue())

    def test_rotation_checks_every_live_project_after_every_open_and_close(self):
        rotation = slots.editor_rotation
        client = Mock()
        client.request.return_value = {"result": {}}
        apps = {name: (None, slots.bench.open_document(f"file:///{name}", ""), None, name)
                for name in rotation.PROJECTS}
        expected = {live: {name: (live, name) for name in live} for _, _, live in rotation.schedule()}
        with (patch.object(rotation, "perf_counter", return_value=0),
              patch.object(slots.bench, "_open_clean", return_value=(0, .1)),
              patch.object(slots.bench, "require_parity", return_value=.05) as parity):
            bundled = Mock()
            result = rotation.replay(client, ({}, apps, expected), bundled)
        self.assertEqual([call.args[2] for call in parity.call_args_list],
                         [(live, active) for _, _, live in rotation.schedule() for active in reversed(live)])
        self.assertEqual(bundled.call_count, parity.call_count)
        self.assertEqual([item["project"] for item in result["opens"]],
                         ["kv", "formatter", "build_tool"] * 3 + ["kv"])
        self.assertTrue(all(item["through_navigation_ms"] == 150 for item in result["opens"]))
        self.assertEqual(sum(call.args[0].endswith("didClose") for call in client.notify.call_args_list), 10)

    def test_rotation_reports_pressure_separately_from_sustained_reopens(self):
        rotation = slots.editor_rotation
        opens = [dict(open_ms=n, through_navigation_ms=n + 2) for n in range(1, 11)]
        row = dict(opens=opens, events=[], peak_rss_kib=100)
        rounds = [dict.fromkeys(order, row) for order in slots.editor_pairs.orders(3)]
        with patch.object(rotation, "validate") as validate:
            summary = rotation.summarize(rounds, Path.cwd(), slots.check_event)
        self.assertEqual(validate.call_count, 9)
        self.assertEqual(summary["initial_open_ms"][0]["base"], 2)
        self.assertEqual(summary["reopened_open_ms"][1]["control"], 6.5)
        self.assertEqual(summary["full_through_navigation_ms"][2]["candidate"], 12)
        with redirect_stdout(StringIO()) as table:
            rotation.report(summary)
        self.assertIn("peak_rss_kib | 100.00", table.getvalue())

    def test_replay_checks_every_edit_and_original_donor(self):
        client = Mock()
        client.request.return_value = {"result": {}}
        import_doc = slots.bench.open_document("file:///lib.crk", "original")
        steps = [(stage, stage + " text", stage + " answers")
                 for stage in ("edit", "undo", "move", "invalidate", "repair")]
        workload = ({}, "donor", "second", import_doc, "query", "clean", steps, "old", "donor answers")
        with (patch.object(slots, "perf_counter", return_value=0),
              patch.object(slots.bench, "_open_clean", return_value=(1, 1)),
              patch.object(slots.bench, "time_project_open", return_value={"open_ms": 40}),
              patch.object(slots.bench, "time_change", return_value=.002) as changed,
              patch.object(slots.bench, "require_parity", return_value=.003) as parity,
              patch.object(slots, "check_bundled") as bundled):
            row = slots.replay(client, workload)
        self.assertEqual(row["through_navigation_ms"], 43)
        self.assertEqual([c.args[2] for c in changed.call_args_list], [2, 3, 4, 5, 6])
        self.assertEqual([c.args[2] for c in parity.call_args_list],
                         ["clean", *(s[2] for s in steps), "donor answers"])
        self.assertEqual([c.args[1] for c in bundled.call_args_list], ["second", "second", "donor"])

    def test_fresh_oracle_requires_a_moved_definition_and_broken_navigation(self):
        apps = slots.bench.ROOT / "applications"
        donor, recipient = apps / "kv", apps / "formatter"

        def answers(main, target, line):
            definition = {"uri": target.as_uri(), "range": line}
            use = {"uri": main.as_uri()}
            return {}, dict(zip(slots.bench.NAVIGATION, ([definition], [definition, use])))

        target = recipient / "options.crk"
        clean, moved = [answers(recipient / "main.crk", target, line) for line in (1, 3)]
        old = answers(donor / "main.crk", donor / "commands.crk", 4)
        broken = ({target.as_uri(): ["error"]}, dict.fromkeys(slots.bench.NAVIGATION))
        with patch.object(slots.bench, "fresh_answers", side_effect=[clean, moved, broken, old, clean]):
            workload = slots.inputs(donor, recipient)
        self.assertEqual(len(workload[0]["workspaceFolders"]), 2)
        for incorrect, fault in ((clean, broken), (moved, clean)):
            with (patch.object(slots.bench, "fresh_answers", side_effect=[clean, incorrect, fault, old, clean]),
                  self.assertRaises(AssertionError)):
                slots.inputs(donor, recipient)

    def test_bundled_lookup_refuses_stale_location_in_each_project(self):
        client = Mock()
        client.request.return_value = {"result": [{"uri": (slots.BUNDLED_CORE / "io.crk").as_uri()}]}
        for name in slots.bench.PROJECTS:
            path = slots.bench.ROOT / "applications" / name / "main.crk"
            with self.assertRaisesRegex(AssertionError, "incorrect bundled"):
                slots.check_bundled(client, slots.bench.open_document(path.as_uri(), path.read_text()))
