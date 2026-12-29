"""Contract checks for anonymous packets and scoring. No trial results are collected here."""
from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch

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

    def test_export_only_verified_starters_outside_session(self):
        sheet = self.packet()
        folder = sheet.parent
        target = self.root / "trial.zip"
        (folder / "notes").write_text("private")
        with self.assertRaisesRegex(ValueError, "outside"):
            evaluate.verify(folder, "a" * 40, 1, reader_zip=folder / "reader" / "trial.zip")
        evaluate.verify(folder, "a" * 40, 1, reader_zip=target)
        with zipfile.ZipFile(target) as archive:
            files = {f.relative_to(folder).as_posix(): f.read_bytes()
                     for f in (folder / "reader").rglob("*") if f.is_file()}
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, files)
        with self.assertRaises(FileExistsError):
            evaluate.verify(folder, "a" * 40, 1, reader_zip=target)
        (folder / "reader" / "notes").write_text("private")
        another = self.root / "invalid.zip"
        with self.assertRaises(ValueError):
            evaluate.verify(folder, "a" * 40, 1, reader_zip=another)
        self.assertFalse(another.exists())

    def test_check_exported_zip_against_fresh_packet_without_writing(self):
        options = dict(suite="workflows", rename="trial_lime")
        first = self.packet(**options).parent
        other = self.packet("other", **options).parent
        reverse = self.packet("reverse", slot=3, **options).parent
        target = self.root / "trial.zip"
        copy = self.root / "other.zip"
        evaluate.verify(first, "a" * 40, 1, **options, reader_zip=target)
        evaluate.verify(other, "a" * 40, 1, **options, reader_zip=copy)
        self.assertEqual(copy.read_bytes(), target.read_bytes())
        with zipfile.ZipFile(target) as archive:
            for info in archive.infolist():
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
        with patch.object(evaluate.subprocess, "check_output", return_value="a" * 40), \
                patch.object(evaluate.subprocess, "run") as diff, redirect_stdout(io.StringIO()) as out:
            diff.return_value.returncode = 0
            evaluate.main(["verify", str(first), "--slot", "1", "--suite", "workflows",
                           "--rename", "trial_lime", "--check-reader-zip", str(target)])
            self.assertEqual(out.getvalue(), "")
        with self.assertRaisesRegex(ValueError, "reader ZIP differs"):
            evaluate.verify(reverse, "a" * 40, 3, **options, check_reader_zip=target)
        data = target.read_bytes()
        for changed in (data[:-1], data + b"extra", b"unrelated"):
            target.write_bytes(changed)
            with self.assertRaisesRegex(ValueError, "reader ZIP differs"):
                evaluate.verify(first, "a" * 40, 1, **options, check_reader_zip=target)
            self.assertEqual(target.read_bytes(), changed)
        with self.assertRaisesRegex(ValueError, "choose either"):
            evaluate.verify(first, "a" * 40, 1, **options, reader_zip=copy, check_reader_zip=target)

    def test_verify_pristine_pair_against_planned_assignment(self):
        options = dict(suite="workflows", rename="trial_lime")
        first = self.packet(slot=3, **options)
        other = self.packet("other", slot=3, **options)
        second = self.packet("second", slot=4, paired=first, **options)
        before = second.read_bytes()
        with patch.object(evaluate.subprocess, "check_output", return_value="a" * 40), \
                patch.object(evaluate.subprocess, "run") as diff, redirect_stdout(io.StringIO()) as out:
            diff.return_value.returncode = 0
            evaluate.main(["verify", str(second.parent), "--slot", "4", "--suite", "workflows",
                           "--rename", "trial_lime", "--paired", str(first)])
            self.assertEqual(out.getvalue(), "")
        for revision, slot, paired, name in (("b", 4, first, "trial_lime"), ("a", 4, other, "trial_lime"),
                                             ("a", 2, None, "trial_lime"), ("a", 4, None, "trial_rose")):
            with self.assertRaisesRegex(ValueError, "planned assignment"):
                evaluate.verify(second.parent, revision * 40, slot, name, paired, "workflows")
        self.assertEqual(second.read_bytes(), before)
        rows = evaluate.read_sheet(second)
        rows[0]["notes"] = "nonblank"
        with second.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        with self.assertRaisesRegex(ValueError, "blank sheet"):
            evaluate.verify(second.parent, "a" * 40, 4, paired=first, **options)

    def test_verify_refuses_changed_or_extra_material_without_repairing_it(self):
        sheet = self.packet()
        reader = sheet.parent / "reader"
        evaluate.verify(sheet.parent, "a" * 40, 1)
        for name in ("quick-reference.md", "01/main.crk", "02/prompt.txt", "11/handles.crk"):
            path = reader / name
            original = path.read_bytes()
            path.write_bytes(b"edited")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reader file differs"):
                evaluate.verify(sheet.parent, "a" * 40, 1)
            self.assertEqual(path.read_bytes(), b"edited")
            path.write_bytes(original)
        (reader / "01/private-notes").touch()
        with self.assertRaisesRegex(ValueError, "extra entries") as error:
            evaluate.verify(sheet.parent, "a" * 40, 1)
        self.assertNotIn("private-notes", str(error.exception))
        (reader / "01/private-notes").unlink()
        (reader / "02/main.crk").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            evaluate.verify(sheet.parent, "a" * 40, 1)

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

    def test_record_timed_tasks_and_report_attempts_without_combining_outcomes(self):
        # Synthetic command inputs check arithmetic and sheet handling only.
        sheet = self.packet(slot=3, suite="workflows")
        original = evaluate.read_sheet(sheet)
        for task, outcome, ms, checks in (
                ("offset-edit", "complete", "12", ("E111", "ok")),
                ("lookup-edit", "complete", "23", ("ok",)),
                ("lookup-repair", "incomplete", "31", ("error", "ok")),
                ("field-edit", "skipped", "", ())):
            args = ["record", "--consented", str(sheet), task, "--outcome", outcome]
            if ms:
                args.extend(["--elapsed-ms", ms])
            for check in checks:
                args.extend(["--check", check])
            evaluate.main(args)
        updated = evaluate.read_sheet(sheet)
        self.assertEqual([r["task"] for r in updated], [r["task"] for r in original])
        self.assertEqual(updated[-1]["first_correct_patch"], "2")
        report = evaluate.score([sheet])
        self.assertNotIn(original[0]["anonymous_id"], json.dumps(report))
        self.assertNotIn("E111 ok", json.dumps(report))
        group = report["variants"]["current"]
        self.assertEqual(group["overall"]["completion"], evaluate.ratio(2, 3))
        self.assertEqual(group["overall"]["first_patch"], evaluate.ratio(1, 3))
        trial = group["overall"]["measures"]["trial"]
        self.assertEqual(trial["skipped"], 1)
        self.assertEqual(trial["elapsed"]["complete"], {"observed": 2, "median_ms": 17.5})
        self.assertEqual(trial["elapsed"]["incomplete"], {"observed": 1, "median_ms": 31})
        self.assertEqual(trial["diagnostics"], {"E111": 1, "error": 1})
        self.assertEqual(trial["failed_checks"], {"failed": 2, "observed": 5, "rate": 0.4})
        skipped = group["tasks"]["field-edit"]["measures"]["trial"]
        self.assertIsNone(skipped["failed_checks"]["rate"])
        self.assertIsNone(skipped["elapsed"]["complete"]["median_ms"])
        self.assertNotIn("trial", group["tasks"]["field-repair"]["measures"])

    def test_record_requires_consent_and_preserves_sheet_on_invalid_or_failed_writes(self):
        sheet = self.packet()
        initial = sheet.read_bytes()
        task = "paired-edit"
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(["record", str(sheet), task, "--outcome", "skipped"])
        for outcome, ms, checks in (
                ("skipped", "1", []), ("skipped", "", ["ok"]), ("complete", "1", ["E111"]),
                ("complete", "1", []), ("complete", "", ["ok"]), ("incomplete", "-1", ["error"]),
                ("complete", "0", ["ok"]), ("incomplete", "1", ["E111: private text"]),
                ("complete", "1", ["E111 ok"]), ("incomplete", "1", ["E1"])):
            with self.subTest(outcome=outcome, ms=ms, checks=checks), self.assertRaises(ValueError):
                evaluate.record(sheet, task, outcome, ms, checks)
        with self.assertRaisesRegex(ValueError, "unknown task"):
            evaluate.record(sheet, "lookup-edit", "skipped", "", [])
        with patch.object(Path, "replace", side_effect=OSError("busy")), self.assertRaises(OSError):
            evaluate.record(sheet, task, "complete", "1", ["ok"])
        self.assertEqual(sheet.read_bytes(), initial)
        evaluate.record(sheet, task, "complete", "1", ["ok"])
        saved = sheet.read_bytes()
        with self.assertRaisesRegex(ValueError, "already recorded"):
            evaluate.record(sheet, task, "skipped", "", [])
        self.assertEqual(sheet.read_bytes(), saved)
        rows = evaluate.read_sheet(sheet)
        next(row for row in rows if row["task"] == task)["first_correct_patch"] = "2"
        with sheet.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        with self.assertRaisesRegex(ValueError, "disagree"):
            evaluate.score([sheet])

    def test_legacy_sheets_retain_their_scores_without_timings(self):
        sheet = self.packet()
        rows = evaluate.read_sheet(sheet)
        rows[0].update(first_check_ok="yes", first_correct_patch="1", notes="private")
        with sheet.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.LEGACY, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        overall = evaluate.score([sheet])["variants"]["current"]["overall"]
        self.assertEqual(overall["completion"], evaluate.ratio(1, 1))
        self.assertNotIn("trial", overall["measures"])
        evaluate.record(sheet, rows[1]["task"], "incomplete", "3", ["E103"])
        self.assertEqual(evaluate.read_sheet(sheet)[0]["notes"], "private")
        overall = evaluate.score([sheet])["variants"]["current"]["overall"]
        self.assertEqual(overall["completion"], evaluate.ratio(1, 2))
        self.assertEqual(overall["measures"]["trial"]["elapsed"]["complete"]["observed"], 0)

    def ranking_sheet(self, name, grades, *, paired=None, slot=1):
        # Synthetic rows for exercising the ranking arithmetic only.
        sheet = self.packet(name, slot, paired=paired, suite="workflows", rename="trial_lime")
        rows = evaluate.read_sheet(sheet)
        for row in rows:
            row.update(notes="private notes", experience="private background")
            row.update(grades.get(row["task"], {}))
        with sheet.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=evaluate.FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        return sheet

    def test_audit_private_sheet_reports_only_gaps_and_protocol_counts(self):
        sheet = self.ranking_sheet("synthetic", {
            "offset-edit": dict(explanation_before_feedback="yes", owner="unknown", mutation="na"),
            "lookup-edit": dict(first_check_ok="no", first_correct_patch="none", explanation_before_feedback="no"),
        })
        evaluate.record(sheet, "offset-edit", "complete", "1493", ["E111", "ok"])
        evaluate.record(sheet, "field-repair", "skipped", "", [])
        # No participant files or submitted patches are needed.
        (sheet.parent / "reader").rename(self.root / "elsewhere")
        before = sheet.read_bytes()
        args = ["audit", str(sheet.parent), "--slot", "1", "--suite", "workflows", "--rename", "trial_lime"]
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(args)
        with patch.object(evaluate.subprocess, "check_output", return_value="a" * 40), \
                patch.object(evaluate.subprocess, "run") as diff, redirect_stdout(io.StringIO()) as out:
            diff.return_value.returncode = 0
            evaluate.main([*args, "--consented"])
        blank = ["first_check_ok", "first_correct_patch", "explanation_before_feedback"]
        self.assertEqual(json.loads(out.getvalue()), {
            "tasks": 6, "skipped": 1, "timed": 1, "missing": {
                "offset-edit": ["allocation_or_blocking", "error", "view_lifetime"],
                "offset-repair": blank, "lookup-repair": blank, "field-edit": blank}})
        self.assertEqual(sheet.read_bytes(), before)

    def test_audit_rejects_mismatched_assignment_and_inconsistent_return(self):
        first = self.ranking_sheet("first", {})
        other = self.ranking_sheet("other", {})
        second = self.ranking_sheet("second", {}, slot=2, paired=first)
        options = dict(suite="workflows", rename="trial_lime")
        evaluate.audit(second.parent, "a" * 40, 2, paired=first, **options)
        for revision, paired in (("b", first), ("a", other)):
            with self.assertRaisesRegex(ValueError, "planned assignment"):
                evaluate.audit(second.parent, revision * 40, 2, paired=paired, **options)
        invalid = self.ranking_sheet("invalid", {"field-edit": dict(
            outcome="complete", elapsed_ms="20", checks="ok", first_check_ok="no", first_correct_patch="1")})
        with self.assertRaisesRegex(ValueError, "fields disagree"):
            evaluate.audit(invalid.parent, "a" * 40, 1, **options)

    def test_cohort_checks_order_balance_and_omits_private_fields(self):
        forward = self.ranking_sheet("forward", {})
        reverse = self.ranking_sheet("reverse", {"field-edit": dict(
            first_check_ok="yes", first_correct_patch="1", explanation_before_feedback="no")}, slot=3)
        (reverse.parent / "reader").rename(self.root / "elsewhere")
        args = ["cohort", "--suite", "workflows", "--rename", "trial_lime",
                "--assignment", "1", str(forward.parent), "--assignment", "3", str(reverse.parent)]
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(args)
        with patch.object(evaluate.subprocess, "check_output", return_value="a" * 40), \
                patch.object(evaluate.subprocess, "run") as diff, redirect_stdout(io.StringIO()) as out:
            diff.return_value.returncode = 0
            evaluate.main([*args, "--consented"])
        gaps = dict.fromkeys(evaluate.ORDERS["workflows"], 2)
        gaps["field-edit"] = 1
        self.assertEqual(json.loads(out.getvalue()), {
            "suite": "workflows", "variant": "current", "orders": {
                "forward": {"sheets": 1, "observed": 0}, "reverse": {"sheets": 1, "observed": 1}},
            "timed": 0, "skipped": 0, "sheets_with_gaps_by_task": gaps})

    def test_coverage_counts_eligible_readers_and_excludes_explicit_skips_from_scores(self):
        sheets = []
        args = ["cohort", "--consented", "--coverage", "--suite", "workflows", "--rename", "trial_lime"]
        for n, grade in enumerate(("correct", "incorrect", "na", "unknown", "correct")):
            slot = 1 if n % 2 == 0 else 3
            sheet = self.ranking_sheet(str(n), {"offset-edit": dict(
                explanation_before_feedback="yes", owner=grade,
                first_check_ok="no" if n < 3 else "", first_correct_patch="none" if n < 2 else "",
                files_changed="42" if n == 4 else "", tokens_before="9" if n == 4 else "",
                tokens_after="8" if n == 4 else "")}, slot=slot)
            sheets.append(sheet)
            args.extend(["--assignment", str(slot), str(sheet.parent)])
        evaluate.record(sheets[-1], "offset-edit", "skipped", "", [])
        with patch.object(evaluate.subprocess, "check_output", return_value="a" * 40), \
                patch.object(evaluate.subprocess, "run") as diff, redirect_stdout(io.StringIO()) as out:
            diff.return_value.returncode = 0
            evaluate.main(args)
        counts = json.loads(out.getvalue())["coverage"]
        empty = dict.fromkeys((*evaluate.RATES, "skipped"), 0)
        self.assertEqual(counts["offset-edit"], dict(empty, completion=2, first_patch=2,
                                                     first_check=3, owner=2, skipped=1))
        self.assertEqual(counts["lookup-repair"], empty)
        task = evaluate.score(sheets)["variants"]["current"]["tasks"]["offset-edit"]
        self.assertEqual(task["explanations"]["owner"], {**evaluate.ratio(1, 2), "na": 1, "unknown": 1})
        self.assertEqual(task["measures"]["files_changed"]["observed"], 0)
        self.assertEqual(task["measures"]["tokens"]["observed"], 0)
        self.assertEqual(task["measures"]["trial"]["skipped"], 1)
        rates = evaluate.rank(sheets, 2)["variants"]["current"]["rankings"]
        for measure, entries in rates.items():
            self.assertEqual(entries[0]["observed"], counts["offset-edit"][measure])
        for private in ("correct", "unknown", "private", "trial_lime", str(self.root),
                        *(evaluate.read_sheet(path)[0]["anonymous_id"] for path in sheets)):
            self.assertNotIn(private, out.getvalue())

    def test_cohort_refuses_mixed_or_repeated_blank_assignments(self):
        first = self.ranking_sheet("first", {}).parent
        library = self.ranking_sheet("library", {}, slot=2).parent
        wrong = self.packet("wrong", suite="workflows", rename="trial_oak").parent
        for slot, path, reason in (("1", first, "duplicate participant"), ("3", first, "planned assignment"),
                                   ("2", library, "each variant separately"), ("1", wrong, "planned assignment"),
                                   ("0", first, "expected slot")):
            with self.subTest(slot=slot, path=path), self.assertRaisesRegex(ValueError, "assignment 2: .*" + reason):
                evaluate.cohort([("1", first), (slot, path)], "a" * 40, "trial_lime", "workflows")

    def test_rank_per_measure_suppression_ties_and_redaction(self):
        sheets = []
        for n in range(4):
            grades = {
                "offset-edit": dict(first_check_ok="no", first_correct_patch="none"),
                "lookup-repair": dict(first_correct_patch="1" if n < 2 else "none"),
                "field-edit": dict(first_correct_patch=("1", "none", "", "")[n]),
                "field-repair": dict(explanation_before_feedback="yes",
                                     owner=("correct", "incorrect", "unknown", "na")[n])}
            sheets.append(self.ranking_sheet(str(n), grades, slot=3 if n % 2 else 1))
        evaluate.record(sheets[0], "offset-repair", "complete", "89999", ["E111", "ok"])
        evaluate.record(sheets[1], "offset-repair", "skipped", "", [])
        with redirect_stdout(io.StringIO()) as out:
            evaluate.main(["rank", "--consented", "--minimum-readers", "2", *map(str, sheets)])
        data = json.loads(out.getvalue())
        self.assertEqual(data, evaluate.rank(sheets[::-1], 2))
        self.assertEqual(data["contributors"], 4)
        rankings = data["variants"]["current"]["rankings"]
        self.assertEqual(rankings["completion"], [
            dict(rank=1, task="offset-edit", **evaluate.ratio(0, 4)),
            dict(rank=2, task="lookup-repair", **evaluate.ratio(2, 4)),
            dict(rank=2, task="field-edit", **evaluate.ratio(1, 2))])
        self.assertEqual(rankings["owner"], [dict(rank=1, task="field-repair", **evaluate.ratio(1, 2))])
        self.assertEqual(rankings["first_check"], [dict(rank=1, task="offset-edit", **evaluate.ratio(0, 4))])
        for private in ("89999", "E111", "offset-repair", "private", "trial_lime", str(self.root),
                        *(evaluate.read_sheet(path)[0]["anonymous_id"] for path in sheets)):
            self.assertNotIn(private, out.getvalue())
        self.assertNotIn("owner", evaluate.rank(sheets)["variants"]["current"]["rankings"])
        self.assertEqual(evaluate.rank(sheets, 5)["variants"], {})

    def test_rank_paired_intersects_each_measure_without_counting_readers_twice(self):
        sheets = []
        for n in range(3):
            current = self.ranking_sheet(f"current-{n}", {
                "lookup-edit": dict(first_correct_patch="1" if n < 2 else "none", first_check_ok="yes"),
                "offset-edit": dict(first_correct_patch="1" if n != 1 else "")})
            library = self.ranking_sheet(f"library-{n}", {
                "lookup-edit": dict(first_correct_patch="2" if n < 2 else "none",
                                    first_check_ok="no" if n == 0 else ""),
                "offset-edit": dict(first_correct_patch="1" if n != 2 else "")}, paired=current, slot=2)
            sheets.extend((library, current))
        sheets.append(self.ranking_sheet("unpaired", {"lookup-edit": dict(first_correct_patch="none")}))
        report = evaluate.rank(sheets, 2, paired=True)
        self.assertEqual(report["contributors"], 3)
        for variant in ("current", "library"):
            ranks = report["variants"][variant]["rankings"]
            self.assertEqual(set(ranks), {"completion", "first_patch"})
            self.assertEqual(ranks["completion"], [dict(task="lookup-edit", rank=1, **evaluate.ratio(2, 3))])
            self.assertEqual(ranks["first_patch"][0]["successes"], 2 if variant == "current" else 0)
        self.assertEqual(evaluate.rank(sheets, 2)["contributors"], 4)
        self.assertEqual(evaluate.rank(sheets[1::2], 2, paired=True)["status"], "insufficient")

    def test_paired_coverage_has_only_matched_counts_even_below_threshold(self):
        sheets = []
        for n in range(4):
            current = self.ranking_sheet(f"current-{n}", {"lookup-edit": dict(
                first_correct_patch="1", explanation_before_feedback="yes", owner="correct")},
                slot=1 if n % 2 == 0 else 3)
            library = self.ranking_sheet(f"library-{n}", {"lookup-edit": dict(
                first_correct_patch="none" if n < 3 else "", explanation_before_feedback="yes",
                owner=("incorrect", "na", "unknown", "correct")[n])},
                paired=current, slot=2 if n % 2 == 0 else 4)
            if n == 3:
                evaluate.record(library, "lookup-edit", "skipped", "", [])
            sheets.extend((library, current))
        sheets.append(self.ranking_sheet("extra", {"lookup-edit": dict(first_correct_patch="1")}))
        with redirect_stdout(io.StringIO()) as out:
            evaluate.main(["paired-coverage", "--consented", *map(str, sheets)])
        expected = {task: dict.fromkeys(evaluate.RATES, 0) for task in evaluate.ORDERS["workflows"]}
        expected["lookup-edit"].update(completion=3, first_patch=3, owner=1)
        self.assertEqual(json.loads(out.getvalue()), expected)
        self.assertEqual(evaluate.paired_coverage(sheets[::-1]), expected)
        for group in evaluate.rank(sheets, paired=True)["variants"].values():
            self.assertEqual(set(group["rankings"]), {"completion", "first_patch"})
            for measure, entries in group["rankings"].items():
                self.assertEqual(entries[0]["observed"], expected["lookup-edit"][measure])

    def test_paired_coverage_requires_consent_and_validates_even_blank_sheets(self):
        first = self.ranking_sheet("first", {})
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(["paired-coverage", str(first)])
        self.assertEqual(evaluate.paired_coverage([]), {})
        self.assertEqual(evaluate.rank([], paired=True)["status"], "insufficient")
        self.assertFalse(any(value for counts in evaluate.paired_coverage([first]).values()
                             for value in counts.values()))
        with self.assertRaisesRegex(ValueError, "duplicate participant"):
            evaluate.paired_coverage([first, first])
        with self.assertRaisesRegex(ValueError, "separately"):
            evaluate.paired_coverage([first, self.packet("original")])
        second = self.ranking_sheet("second", {}, slot=2, paired=first)
        second.write_bytes(second.read_bytes().replace(b"trial_lime", b"trial_sage"))
        with self.assertRaisesRegex(ValueError, "paired task order or identifiers differ"):
            evaluate.paired_coverage([first, second])

    def test_rank_requires_consent_and_valid_distinct_sheets(self):
        sheet = self.ranking_sheet("private", {"field-edit": dict(first_correct_patch="1")})
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            evaluate.main(["rank", str(sheet)])
        for threshold in (0, 1, 2.5):
            with self.assertRaisesRegex(ValueError, "at least two"):
                evaluate.rank([sheet], threshold)
        duplicate = self.root / "copy.csv"
        duplicate.write_bytes(sheet.read_bytes())
        with self.assertRaisesRegex(ValueError, "duplicate participant"):
            evaluate.rank([sheet, duplicate], 2)
        with self.assertRaisesRegex(ValueError, "separately"):
            evaluate.rank([sheet, self.packet("original")])
        with self.assertRaisesRegex(ValueError, "human.csv"):
            evaluate.rank([evaluate.ROOT / "workflows-agent.csv"])
        self.assertEqual(evaluate.rank([sheet], 2), {
            "status": "insufficient", "contributors": 0, "paired": False, "minimum_readers": 2, "variants": {}})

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
