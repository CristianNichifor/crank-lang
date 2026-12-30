"""Synthetic checks for paired outcome counts. No trial results are collected here."""
from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

from tests.fixtures.readability import evaluate


class PairedOutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def sheet(self, name, slot, grades, paired=None):
        where = self.root / name
        evaluate.pack(where, ("a" if slot in (1, 3) else "b") * 40, slot, "trial_lime", paired, "workflows")
        path = where / "human.csv"
        rows = evaluate.read_sheet(path)
        for row in rows:
            row.update(notes="private notes", experience="private background")
            row.update(grades.get(row["task"], {}))
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        return path

    def pairs(self, outcomes, task="lookup-edit"):
        """Create one synthetic reader per (current, library) first correct patch."""
        sheets = []
        for n, (current, library) in enumerate(outcomes):
            slot = 1 if n % 2 == 0 else 3
            first = self.sheet(f"current-{n}", slot, {task: dict(first_correct_patch=current)})
            second = self.sheet(f"library-{n}", slot + 1, {task: dict(first_correct_patch=library)}, first)
            sheets.extend((second, first))
        return sheets

    def test_opposite_outcomes_stay_visible_when_paired_rates_match(self):
        sheets = self.pairs([("1", "none"), ("none", "1"), ("2", "1"), ("none", "none")])
        ranks = evaluate.rank(sheets, paired=True)["variants"]
        self.assertEqual(ranks["current"]["rankings"]["completion"], ranks["library"]["rankings"]["completion"])
        with redirect_stdout(io.StringIO()) as out:
            evaluate.main(["paired-outcomes", "--consented", *map(str, sheets)])
        self.assertEqual(json.loads(out.getvalue()), {
            "status": "observed", "minimum_readers": 3, "contributors": 4,
            "revisions": {"current": "a" * 40, "library": "b" * 40},
            "tasks": {"lookup-edit": {
                "completion": dict(observed=4, both=1, current_only=1, library_only=1, neither=1),
                "first_patch": dict(observed=4, both=0, current_only=1, library_only=2, neither=1)}}})
        self.assertEqual(json.loads(out.getvalue()), evaluate.paired_outcomes(sheets[::-1]))
        for private in ("private", "trial_lime", str(self.root),
                        *(evaluate.read_sheet(path)[0]["anonymous_id"] for path in sheets)):
            self.assertNotIn(private, out.getvalue())

    def test_unmatched_and_skipped_readers_do_not_reach_the_threshold(self):
        sheets = self.pairs([("1", "1"), ("1", "none"), ("1", "")])
        sheets.append(self.sheet("unpaired", 1, {"lookup-edit": dict(first_correct_patch="1")}))
        evaluate.record(sheets[4], "lookup-edit", "skipped", "", [])
        self.assertEqual(evaluate.paired_outcomes(sheets), {
            "status": "insufficient", "minimum_readers": 3, "contributors": 0, "revisions": {}, "tasks": {}})
        report = evaluate.paired_outcomes(sheets, 2)
        self.assertEqual(report["contributors"], 2)
        self.assertEqual(report["tasks"]["lookup-edit"]["completion"],
                         dict(observed=2, both=1, current_only=1, library_only=0, neither=0))
        self.assertEqual(evaluate.paired_outcomes(sheets[1::2], 2)["status"], "insufficient")

    def test_consent_threshold_and_sheet_validation(self):
        first, second = self.pairs([("", "")])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(["paired-outcomes", str(first), str(second)])
        for threshold in (0, 1, 2.5):
            with self.subTest(threshold=threshold), self.assertRaisesRegex(ValueError, "at least two"):
                evaluate.paired_outcomes([first, second], threshold)
        self.assertEqual(evaluate.paired_outcomes([first, second])["status"], "insufficient")
        with self.assertRaisesRegex(ValueError, "duplicate participant"):
            evaluate.paired_outcomes([first, first])


if __name__ == "__main__":
    unittest.main()
