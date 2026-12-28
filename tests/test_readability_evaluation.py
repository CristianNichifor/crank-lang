"""Contract checks for anonymous packets and scoring. No trial results are collected here."""
from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

from tests.fixtures.readability import evaluate


class HumanEvaluationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def packet(self, name="first", slot=1, **options):
        where = self.root / name
        evaluate.pack(where, "a" * 40, slot, **options)
        return where / "human.csv"

    def test_packet_contains_only_starters_and_reference(self):
        path = self.packet(rename="trial_cedar")
        rows = evaluate.read_sheet(path)
        self.assertEqual(len(rows), 12)
        reader = path.parent / "reader"
        self.assertEqual((reader / "quick-reference.md").read_bytes(), evaluate.REFERENCE.read_bytes())
        self.assertEqual({p.name for p in reader.iterdir()}, {"quick-reference.md", *(f"{n:02}" for n in range(1, 13))})
        for row in rows:
            folder = reader / f"{int(row['order']):02}"
            pair = evaluate.PAIRS[row["task"].rsplit("-", 1)[0]]
            self.assertEqual({p.name for p in folder.iterdir()}, {"prompt.txt", "main.crk", *pair.get("support", [])})
            self.assertIn("trial_cedar", (folder / "main.crk").read_text())
            self.assertEqual(row["first_check_ok"], "")
        with self.assertRaises(FileExistsError):
            self.packet()

    def test_workflows_have_their_own_numbers_and_score_denominators(self):
        original = self.packet()
        self.assertEqual([r["task"] for r in evaluate.read_sheet(original)],
                         [topic + "-" + mode for topic in
                          ("parsing", "borrowing", "output", "cleanup", "paired", "ownership")
                          for mode in ("edit", "repair")])
        sheet = self.packet("workflows", 4, suite="workflows", rename="trial_lime")
        tasks = ["offset-edit", "offset-repair", "lookup-edit", "lookup-repair", "field-edit", "field-repair"]
        rows = evaluate.read_sheet(sheet)
        self.assertEqual([r["task"] for r in rows], tasks[::-1])
        for number in range(1, 7):
            folder = sheet.parent / "reader" / f"{number:02}"
            self.assertEqual({f.name for f in folder.iterdir()}, {"main.crk", "prompt.txt"})
            self.assertIn("trial_lime", (folder / "main.crk").read_text())
        other = self.packet("comparison", 3, paired=sheet, suite="workflows", rename="trial_lime")
        self.assertEqual(evaluate.score([sheet, other]), {"status": "unknown", "variants": {}})
        rows[0]["first_check_ok"] = "yes"
        with sheet.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        group = evaluate.score([sheet, other])["variants"]["library"]
        self.assertEqual(list(group["tasks"]), tasks)
        self.assertEqual(group["overall"]["first_check"], evaluate.ratio(1, 1))
        self.assertEqual(group["overall"]["explanations"]["owner"]["unknown"], 6)
        with self.assertRaisesRegex(ValueError, "other variant"):
            self.packet("wrong", 3, paired=sheet)
        for sheets in ([original, sheet], [sheet, original]):
            with self.assertRaisesRegex(ValueError, "separately"):
                evaluate.score(sheets)

    def test_counterbalance_and_pairing(self):
        packets = [self.packet(str(slot), slot) for slot in range(1, 5)]
        sheets = [evaluate.read_sheet(path) for path in packets]
        self.assertEqual([rows[0]["variant"] for rows in sheets], ["current", "library"] * 2)
        self.assertEqual([rows[0]["task"] for rows in sheets],
                         [evaluate.TASKS[0]] * 2 + [evaluate.TASKS[-1]] * 2)
        self.assertEqual(len({rows[0]["anonymous_id"] for rows in sheets}), 4)
        other = self.packet("second", 3, paired=packets[-1])
        self.assertEqual(evaluate.read_sheet(other)[0]["anonymous_id"], sheets[-1][0]["anonymous_id"])
        with self.assertRaisesRegex(ValueError, "other variant"):
            self.packet("wrong", 1, paired=packets[-1])
        with self.assertRaisesRegex(ValueError, "same held-out"):
            self.packet("wrong", 3, paired=packets[-1], rename="trial_test")

    def test_unfilled_packets_are_unknown_and_consent_is_explicit(self):
        sheet = self.packet()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(["score", str(sheet)])
        with redirect_stdout(io.StringIO()) as out:
            evaluate.main(["score", "--consented", str(sheet)])
        self.assertEqual(json.loads(out.getvalue()), {"status": "unknown", "variants": {}})
        with self.assertRaisesRegex(ValueError, "duplicate participant"):
            evaluate.score([sheet, sheet])
        with self.assertRaisesRegex(ValueError, "human.csv"):
            evaluate.score([evaluate.ROOT / "agent.csv"])

    def test_malformed_tasks_and_late_grades_fail_closed(self):
        sheet = self.packet()
        rows = evaluate.read_sheet(sheet)
        for changes in ({"owner": "correct"}, {"error": "unknown", "explanation_before_feedback": "no"},
                        {"first_correct_patch": "0"}, {"tokens_before": "1"}, {"behavior_changes": "-1"},
                        {"first_check_ok": "no", "first_correct_patch": "1"}, {"first_check_ok": "maybe"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                evaluate.validate({**rows[0], **changes})
        with sheet.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
            writer.writeheader()
            writer.writerows([rows[0], *rows[:-1]])
        with self.assertRaisesRegex(ValueError, "all tasks"):
            evaluate.score([sheet])

    def test_grade_arithmetic_excludes_unknowns_and_unobserved_pairs(self):
        # Exercise only the arithmetic with isolated field values.
        blank = dict.fromkeys(evaluate.FIELDS, "")
        result = evaluate.summarize([
            dict(blank, first_check_ok="yes", first_correct_patch="2", owner="correct",
                 tokens_before="8", tokens_after="5", corrections="1"),
            dict(blank, first_check_ok="no", first_correct_patch="none", owner="incorrect", corrections="0"),
            dict(blank, first_correct_patch="1", owner="na"),
            dict(blank, owner="unknown"),
            blank,
        ])
        self.assertEqual(result["completion"], evaluate.ratio(2, 3))
        self.assertEqual(result["first_check"], evaluate.ratio(1, 2))
        self.assertEqual(result["first_patch"], evaluate.ratio(1, 3))
        self.assertEqual(result["explanations"]["owner"], {**evaluate.ratio(1, 2), "na": 1, "unknown": 2})
        self.assertIsNone(result["explanations"]["mutation"]["rate"])
        self.assertEqual(result["measures"]["corrections"], {"observed": 2, "total": 1})
        self.assertEqual(result["measures"]["tokens"], {"observed": 1, "before": 8, "after": 5})

    def test_aggregation_redacts_fields_and_separates_variants(self):
        sheets = [self.packet("a"), self.packet("b", 2)]
        for sheet in sheets:
            rows = evaluate.read_sheet(sheet)
            rows[0].update(first_check_ok="yes", experience="private", notes="private")
            with sheet.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
                writer.writeheader()
                writer.writerows(rows)
        report = evaluate.score(sheets)
        self.assertEqual(set(report["variants"]), {"current", "library"})
        for sheet in sheets:
            self.assertNotIn(evaluate.read_sheet(sheet)[0]["anonymous_id"], json.dumps(report))
        self.assertNotIn("private", json.dumps(report))
        for group in report["variants"].values():
            self.assertEqual(group["participants"], 1)
            self.assertEqual(len(group["tasks"]), 12)
            self.assertEqual(group["overall"]["first_check"], evaluate.ratio(1, 1))
            self.assertIsNone(group["overall"]["completion"]["rate"])
        third = self.root / "c"
        evaluate.pack(third, "b" * 40, 1)
        for paths in ([*sheets, third / "human.csv"], [third / "human.csv", *sheets]):
            with self.assertRaisesRegex(ValueError, "mixed revisions"):
                evaluate.score(paths)
