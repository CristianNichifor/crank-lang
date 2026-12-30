"""Prepare anonymous human readability tasks or score consented evaluator sheets locally."""
import argparse
from collections import Counter
import csv
from fractions import Fraction
from io import BytesIO
import json
from pathlib import Path
import re
import secrets
import shutil
from statistics import median
import subprocess
import tempfile
import zipfile

if __package__:
    from .prepare import PAIRS, ROOT, SUITES, prepare
else:
    from prepare import PAIRS, ROOT, SUITES, prepare

ORDERS = {name: [topic + "-" + mode for topic in suite for mode in ("edit", "repair")]
          for name, suite in SUITES.items()}
TASKS = ORDERS["original"]
QUESTIONS = ("owner", "mutation", "allocation_or_blocking", "error", "view_lifetime")
RATES = ("completion", "first_patch", "first_check", *QUESTIONS)
COUNTS = ("corrections", "unrelated_diagnostics", "behavior_changes", "files_changed")
MEASURES = ("declarations", "tokens", "nesting")
REFERENCE = ROOT.parents[2] / "docs/reference/agent-quick-reference.md"
with (ROOT / "human.csv").open(newline="", encoding="utf-8") as template:
    FIELDS = next(csv.reader(template))
RECORD = ("outcome", "elapsed_ms", "checks")
LEGACY = FIELDS[:-len(RECORD)]


def read_sheet(path):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames not in (FIELDS, LEGACY):
            raise ValueError("expected the human.csv header")
        rows = list(reader)
        if reader.fieldnames == LEGACY:
            for row in rows:
                row.update(dict.fromkeys(RECORD, ""))
    if not rows or any(None in row or None in row.values() for row in rows):
        raise ValueError("expected one complete CSV row per task")
    names = [row["task"] for row in rows]
    if not any(names in (order, order[::-1]) for order in ORDERS.values()):
        raise ValueError("expected all tasks in forward or reverse order")
    for field, pattern in (("revision", r"[a-f0-9]{40}"), ("anonymous_id", r"[a-f0-9]{16}"),
                           ("variant", r"current|library")):
        if len({r[field] for r in rows}) != 1 or not re.fullmatch(pattern, rows[0][field]):
            raise ValueError(f"invalid or inconsistent {field}")
    for number, row in enumerate(rows, 1):
        if row["order"] != str(number):
            raise ValueError("order must match task position")
        original = PAIRS[row["task"].rsplit("-", 1)[0]]["identifier"]
        if row["identifier"] != original and not re.fullmatch(r"trial_[a-z]+", row["identifier"]):
            raise ValueError(f"invalid identifier for {row['task']}")
    return rows


def _assignment(revision, slot, rename, paired, suite, participant):
    """Alternate variants in each direction. Keep order and names fixed for paired trials."""
    tasks = ORDERS[suite] if slot in (1, 2) else ORDERS[suite][::-1]
    variant = "current" if slot in (1, 3) else "library"
    if paired:
        previous = read_sheet(paired)
        if previous[0]["variant"] == variant or [r["task"] for r in previous] != tasks:
            raise ValueError("pair with the other variant in the same task order")
        participant = previous[0]["anonymous_id"]
    rows = []
    for order, task in enumerate(tasks, 1):
        original = PAIRS[task.rsplit("-", 1)[0]]["identifier"]
        identifier = rename or original
        if paired and previous[order - 1]["identifier"] != identifier:
            raise ValueError("use the same held-out names for both variants")
        rows.append(dict(task=task, revision=revision, variant=variant, order=order,
                         identifier=identifier, anonymous_id=participant))
    return rows


def pack(destination, revision, slot, rename=None, paired=None, suite="original"):
    rows = _assignment(revision, slot, rename, paired, suite, secrets.token_hex(8))
    destination.mkdir()
    reader = destination / "reader"
    reader.mkdir()
    shutil.copyfile(REFERENCE, reader / "quick-reference.md")
    for row in rows:
        prepare(row["task"], reader / f"{row['order']:02}", rename)
    with (destination / "human.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _verify_reader(expected, reader):
    """Compare only expected paths. Never display the contents or names of extra files."""
    if reader.is_symlink() or not reader.is_dir():
        raise ValueError(f"expected a reader directory at {expected.name}")
    files = {path.name: path for path in expected.iterdir()}
    if set(files) != {path.name for path in reader.iterdir()}:
        raise ValueError(f"missing or extra entries in {expected.name}")
    for name, original in files.items():
        actual = reader / name
        if original.is_dir():
            _verify_reader(original, actual)
        elif actual.is_symlink() or not actual.is_file() or actual.read_bytes() != original.read_bytes():
            raise ValueError(f"reader file differs from the starter packet at {expected.name}/{name}")


def _reader_archive(expected):
    """Use a fixed timestamp and origin so the handoff can be checked byte for byte."""
    data = BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for path in sorted((expected / "reader").rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(path.relative_to(expected).as_posix())
                info.create_system = 3
                archive.writestr(info, path.read_bytes())
    return data.getvalue()


def verify(destination, revision, slot, rename=None, paired=None, suite="original", *,
           reader_zip=None, check_reader_zip=None):
    """Recreate a pristine packet and compare it before the reader sees any task."""
    if reader_zip is not None and check_reader_zip is not None:
        raise ValueError("choose either export or verification of an existing ZIP")
    rows = read_sheet(destination / "human.csv")
    with tempfile.TemporaryDirectory() as work:
        expected = Path(work) / "expected"
        pack(expected, revision, slot, rename, paired, suite)
        plan = read_sheet(expected / "human.csv")
        # A fresh packet has a fresh random ID unless paired with an earlier one.
        if not paired:
            for row in plan:
                row["anonymous_id"] = rows[0]["anonymous_id"]
        if plan != rows:
            raise ValueError("expected a blank sheet matching the checkout and planned assignment")
        _verify_reader(expected / "reader", destination / "reader")
        if reader_zip is not None:
            if reader_zip.resolve().is_relative_to(destination.resolve()):
                raise ValueError("save the reader ZIP outside the session")
            # Export only regenerated starter files. No evaluator notes or sheet.
            data = _reader_archive(expected)
            with reader_zip.open("xb") as stream:
                stream.write(data)
        elif check_reader_zip is not None:
            data = _reader_archive(expected)
            with check_reader_zip.open("rb") as stream:
                if stream.read(len(data) + 1) != data:
                    raise ValueError("reader ZIP differs from the planned starter packet")


def count(row, key):
    value = row[key]
    if not value:
        return None
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"{row['task']}: expected a nonnegative integer for {key}")
    return int(value)


def assessment(row):
    """Derive check and completion fields from the evaluator's ordered observations."""
    outcome = row["outcome"]
    if outcome == "skipped":
        if row["elapsed_ms"] or row["checks"]:
            raise ValueError("skipped tasks cannot have timings or compiler checks")
        return {"first_check_ok": "", "first_correct_patch": ""}
    if outcome not in ("complete", "incomplete") or not count(row, "elapsed_ms"):
        raise ValueError("expected complete or incomplete with positive elapsed_ms")
    checks = row["checks"].split()
    if not checks or any(not re.fullmatch(r"ok|error|E[0-9]{3}", c) for c in checks):
        raise ValueError("record each submitted check as ok, error or a code such as E111")
    if outcome == "complete" and checks[-1] != "ok":
        raise ValueError("the first correct patch must pass its compiler check")
    return {"first_check_ok": "yes" if checks[0] == "ok" else "no",
            "first_correct_patch": str(len(checks)) if outcome == "complete" else "none"}


def record(path, task, outcome, elapsed_ms, checks):
    """Fill one previously unscored task in a private, single-evaluator sheet."""
    rows = read_sheet(path)
    row = next((r for r in rows if r["task"] == task), None)
    if row is None:
        raise ValueError("unknown task for this sheet")
    if any(row[key] for key in (*RECORD, "first_check_ok", "first_correct_patch")):
        raise ValueError("task already recorded")
    if any(len(check.split()) != 1 for check in checks):
        raise ValueError("supply one result per --check")
    row.update(outcome=outcome, elapsed_ms=elapsed_ms, checks=" ".join(checks))
    row.update(assessment(row))
    for entry in rows:
        validate(entry)
    # A failed write must leave the existing private sheet intact.
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        updated = Path(temp) / "human.csv"
        with updated.open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        updated.chmod(0o600)
        updated.replace(path)


def validate(row):
    if any(row[key] for key in RECORD):
        if any(row[key] != value for key, value in assessment(row).items()):
            raise ValueError(f"{row['task']}: recorded outcome and check fields disagree")
    for key in ("first_check_ok", "explanation_before_feedback"):
        if row[key] not in ("", "yes", "no"):
            raise ValueError(f"{row['task']}: expected yes, no or blank for {key}")
    for key in QUESTIONS:
        if row[key] not in ("", "correct", "incorrect", "na", "unknown"):
            raise ValueError(f"{row['task']}: invalid grade for {key}")
        if row[key] and row["explanation_before_feedback"] != "yes":
            raise ValueError(f"{row['task']}: grade only explanations recorded before feedback")
    if row["first_correct_patch"] != "none":
        patch = count(row, "first_correct_patch")
        if patch == 0 or (patch == 1 and row["first_check_ok"] == "no"):
            raise ValueError(f"{row['task']}: inconsistent first correct patch")
    for key in COUNTS:
        count(row, key)
    for key in MEASURES:
        before, after = count(row, key + "_before"), count(row, key + "_after")
        if (before is None) != (after is None):
            raise ValueError(f"{row['task']}: record both {key} counts or neither")


def audit(destination, revision, slot, rename=None, paired=None, suite="original"):
    """Check a returned evaluator sheet without opening the reader's files or scoring answers."""
    return _audit(read_sheet(destination / "human.csv"), revision, slot, rename, paired, suite)


def _audit(rows, revision, slot, rename, paired, suite):
    plan = _assignment(revision, slot, rename, paired, suite, rows[0]["anonymous_id"])
    if len(plan) != len(rows) or any(row[key] != str(value) for row, expected in zip(rows, plan)
                                     for key, value in expected.items()):
        raise ValueError("sheet does not match the checkout and planned assignment")
    missing = {}
    skipped = timed = 0
    for row in rows:
        validate(row)
        if row["outcome"] == "skipped":
            skipped += 1
            continue
        if row["outcome"]:
            timed += 1
        gaps = [key for key in ("first_check_ok", "first_correct_patch", "explanation_before_feedback")
                if not row[key]]
        if row["explanation_before_feedback"] == "yes":
            gaps.extend(question for question in QUESTIONS if not row[question])
        if gaps:
            missing[row["task"]] = gaps
    return {"tasks": len(rows), "skipped": skipped, "timed": timed, "missing": missing}


def _observed(rows):
    return any(r["outcome"] or r["first_check_ok"] or r["first_correct_patch"] or
               any(r[k] for k in QUESTIONS) for r in rows)


def cohort(assignments, revision, rename=None, suite="original", coverage=False):
    """Audit one variant against assigned slots before scoring independent sheets."""
    seen, missing = set(), Counter()
    if coverage:
        counts = {task: dict.fromkeys((*RATES, "skipped"), 0) for task in ORDERS[suite]}
    orders = {direction: {"sheets": 0, "observed": 0} for direction in ("forward", "reverse")}
    variant = None
    skipped = timed = 0
    for position, (slot, directory) in enumerate(assignments, 1):
        try:
            if slot not in ("1", "2", "3", "4"):
                raise ValueError("expected slot 1, 2, 3 or 4")
            rows = read_sheet(Path(directory) / "human.csv")
            report = _audit(rows, revision, int(slot), rename, None, suite)
            first = rows[0]
            if variant is not None and variant != first["variant"]:
                raise ValueError("audit each variant separately")
            variant = first["variant"]
            if first["anonymous_id"] in seen:
                raise ValueError("duplicate participant")
            seen.add(first["anonymous_id"])
        except (ValueError, csv.Error) as error:
            raise ValueError(f"assignment {position}: {error}") from error
        order = orders["forward" if slot in ("1", "2") else "reverse"]
        order["sheets"] += 1
        order["observed"] += int(_observed(rows))
        missing.update(report["missing"].keys())
        skipped += report["skipped"]
        timed += report["timed"]
        if coverage:
            for row in rows:
                task = counts[row["task"]]
                task["skipped"] += int(row["outcome"] == "skipped")
                for measure, _ in _observations(row):
                    task[measure] += 1
    summary = {"suite": suite, "variant": variant, "orders": orders,
               "skipped": skipped, "timed": timed, "sheets_with_gaps_by_task": dict(missing)}
    if coverage:
        summary["coverage"] = counts
    return summary


def ratio(successes, observed):
    return {"successes": successes, "observed": observed,
            "rate": successes / observed if observed else None}


def trial_summary(rows):
    """Aggregate only the timed protocol, never impute data for older sheets."""
    attempts = [row for row in rows if row["outcome"] in ("complete", "incomplete")]
    elapsed = {}
    for result in ("complete", "incomplete"):
        times = [int(row["elapsed_ms"]) for row in attempts if row["outcome"] == result]
        elapsed[result] = {"observed": len(times), "median_ms": median(times) if times else None}
    checks = Counter(check for row in attempts for check in row["checks"].split())
    total = checks.total()
    failed = total - checks["ok"]
    return {"elapsed": elapsed, "skipped": sum(row["outcome"] == "skipped" for row in rows),
            "failed_checks": {"failed": failed, "observed": total, "rate": failed / total if total else None},
            "diagnostics": {key: n for key, n in checks.items() if key != "ok"}}


def summarize(rows):
    # A reader may decline after explaining a task. Keep the explicit skip
    # in the trial counts, but omit that task from all other aggregates.
    trial = trial_summary(rows) if any(r["outcome"] for r in rows) else None
    rows = [r for r in rows if r["outcome"] != "skipped"]
    checks = [r["first_check_ok"] for r in rows if r["first_check_ok"]]
    outcomes = [r["first_correct_patch"] for r in rows if r["first_correct_patch"]]
    grades = {}
    for key in QUESTIONS:
        values = [r[key] for r in rows]
        correct = values.count("correct")
        grades[key] = {**ratio(correct, correct + values.count("incorrect")),
                       "na": values.count("na"), "unknown": values.count("unknown") + values.count("")}
    measures = {}
    for key in MEASURES:
        paired = [r for r in rows if r[key + "_before"]]
        measures[key] = {"observed": len(paired),
                         **{side: sum(int(r[key + "_" + side]) for r in paired)
                            for side in ("before", "after")}}
    for key in COUNTS:
        numbers = [int(r[key]) for r in rows if r[key]]
        measures[key] = {"observed": len(numbers), "total": sum(numbers)}
    if trial is not None:
        measures["trial"] = trial
    return {"first_check": ratio(checks.count("yes"), len(checks)),
            "completion": ratio(len(outcomes) - outcomes.count("none"), len(outcomes)),
            "first_patch": ratio(sum(value != "none" and int(value) == 1 for value in outcomes), len(outcomes)),
            "explanations": grades, "measures": measures}


def _collect(paths):
    """Validate sheets and pairing before filtering any observations."""
    variants, seen, revisions = {}, {}, {}
    tasks = None
    for path in paths:
        rows = read_sheet(path)
        topics = {r["task"] for r in rows}
        if tasks is None:
            tasks = next(order for order in ORDERS.values() if set(order) == topics)
        elif set(tasks) != topics:
            raise ValueError("score each task suite separately")
        first = rows[0]
        variant, revision, participant = (first[k] for k in ("variant", "revision", "anonymous_id"))
        if (variant, participant) in seen:
            raise ValueError("duplicate participant for one variant")
        if revisions.setdefault(variant, revision) != revision:
            raise ValueError("mixed revisions for one variant")
        for row in rows:
            validate(row)
        order = [(r["task"], r["identifier"]) for r in rows]
        other = "library" if variant == "current" else "current"
        if seen.get((other, participant), order) != order:
            raise ValueError("paired task order or identifiers differ")
        seen[variant, participant] = order
        # A generated but unfilled packet does not count as a participant.
        if not _observed(rows):
            continue
        group = variants.setdefault(variant, {"revision": revision, "participants": 0, "rows": []})
        group["participants"] += 1
        group["rows"].extend(rows)
    return tasks or (), variants


def score(paths):
    """Keep evaluator notes, experience, identifiers and individual grades out of the report."""
    tasks, variants = _collect(paths)
    for group in variants.values():
        rows = group.pop("rows")
        group["overall"] = summarize(rows)
        group["tasks"] = {task: summarize([r for r in rows if r["task"] == task]) for task in tasks}
    return {"status": "observed" if variants else "unknown", "variants": variants}


def _observations(row):
    """Yield at most one observation per reader, variant, task and measure."""
    if row["outcome"] == "skipped":
        return
    patch = row["first_correct_patch"]
    if patch:
        yield "completion", patch != "none"
        yield "first_patch", patch != "none" and int(patch) == 1
    if row["first_check_ok"]:
        yield "first_check", row["first_check_ok"] == "yes"
    for question in QUESTIONS:
        if row[question] in ("correct", "incorrect"):
            yield question, row[question] == "correct"


def _ranked(entries):
    """Lowest success first. Preserve corpus order within exact ties."""
    result = []
    previous = None
    for position, (rate, task, counts) in enumerate(sorted(entries, key=lambda e: e[0]), 1):
        if rate != previous:
            rank = position
            previous = rate
        result.append({"rank": rank, "task": task, **counts})
    return result


def _rate_cells(paths, paired):
    """Select eligible readers for each task and measure before applying thresholds."""
    tasks, variants = _collect(paths)
    observations = {}
    for variant, group in variants.items():
        for row in group["rows"]:
            for measure, success in _observations(row):
                cell = observations.setdefault((variant, row["task"], measure), {})
                cell[row["anonymous_id"]] = success
    if paired:
        for task in tasks:
            for measure in RATES:
                current = observations.get(("current", task, measure), {})
                library = observations.get(("library", task, measure), {})
                readers = current.keys() & library.keys()
                for variant, cell in (("current", current), ("library", library)):
                    observations[variant, task, measure] = {key: cell[key] for key in readers}
    return tasks, variants, observations


def paired_coverage(paths):
    """Report only the matched denominators, including cells below the ranking threshold."""
    tasks, _, cells = _rate_cells(paths, paired=True)
    return {task: {measure: len(cells["current", task, measure]) for measure in RATES}
            for task in tasks}


def _check_minimum(minimum_readers):
    if type(minimum_readers) is not int or minimum_readers < 2:
        raise ValueError("minimum readers must be an integer of at least two")


def paired_outcomes(paths, minimum_readers=3):
    """Count how each matched reader fared on both variants, omitting cells below the threshold."""
    _check_minimum(minimum_readers)
    tasks, variants, cells = _rate_cells(paths, paired=True)
    published, contributors = {}, set()
    for task in tasks:
        measures = {}
        for measure in RATES:
            current, library = (cells[variant, task, measure] for variant in ("current", "library"))
            if len(current) < minimum_readers:
                continue
            contributors.update(current)
            pairs = Counter((current[reader], library[reader]) for reader in current)
            measures[measure] = {"observed": len(current), "both": pairs[True, True],
                                 "current_only": pairs[True, False], "library_only": pairs[False, True],
                                 "neither": pairs[False, False]}
        if measures:
            published[task] = measures
    revisions = {variant: group["revision"] for variant, group in variants.items()} if published else {}
    return {"status": "observed" if published else "insufficient", "minimum_readers": minimum_readers,
            "contributors": len(contributors), "revisions": revisions, "tasks": published}


def rank(paths, minimum_readers=3, paired=False):
    """Report only task rates supported by enough distinct readers."""
    _check_minimum(minimum_readers)
    tasks, variants, observations = _rate_cells(paths, paired)
    published, contributors = {}, set()
    for variant, group in variants.items():
        rankings = {}
        for measure in RATES:
            entries = []
            for task in tasks:
                cell = observations.get((variant, task, measure), {})
                readers = cell.keys()
                if len(readers) < minimum_readers:
                    continue
                contributors.update(readers)
                successes = sum(cell[key] for key in readers)
                entries.append((Fraction(successes, len(readers)), task, ratio(successes, len(readers))))
            if entries:
                rankings[measure] = _ranked(entries)
        if rankings:
            published[variant] = {"revision": group["revision"], "rankings": rankings}
    return {"status": "observed" if published else "insufficient", "paired": paired,
            "minimum_readers": minimum_readers, "contributors": len(contributors), "variants": published}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("pack", help="prepare a fresh folder and blank evaluator sheet")
    inspect = commands.add_parser("verify", help="check the blank packet against the planned assignment")
    archive = inspect.add_mutually_exclusive_group()
    archive.add_argument("--reader-zip", type=Path, help="write a new ZIP containing only verified reader files")
    archive.add_argument("--check-reader-zip", type=Path,
                         help="compare an existing ZIP byte for byte with the planned export")
    review = commands.add_parser("audit", help="check the returned human sheet for inconsistencies and gaps")
    group = commands.add_parser("cohort", help="audit independent sheets for one variant and suite")
    group.add_argument("--assignment", nargs=2, action="append", required=True, metavar=("SLOT", "DIRECTORY"))
    group.add_argument("--coverage", action="store_true",
                       help="count eligible readers per task and measure without reporting success rates")
    for command in (review, group):
        command.add_argument("--consented", action="store_true", required=True,
                             help="confirm permission to check the submitted evaluator sheets")
    for command in (make, inspect, review):
        command.add_argument("destination", type=Path)
        command.add_argument("--slot", type=int, choices=range(1, 5), required=True,
                             help="1 current forward, 2 library forward, 3 current reverse, 4 library reverse")
        command.add_argument("--paired", type=Path, help="first variant's evaluator sheet for the same participant")
    for command in (make, inspect, review, group):
        command.add_argument("--suite", choices=tuple(SUITES), default="original",
                             help="prepare a separate task suite, retaining original task numbers by default")
        command.add_argument("--rename", help="held-out trial_ name followed by lowercase letters")
    entry = commands.add_parser("record", help="record one observed outcome on a private evaluator sheet")
    entry.add_argument("--consented", action="store_true", required=True,
                       help="confirm permission to record this task")
    entry.add_argument("sheet", type=Path)
    entry.add_argument("task", help="task name from the generated human sheet")
    entry.add_argument("--outcome", required=True, choices=("complete", "incomplete", "skipped"))
    entry.add_argument("--elapsed-ms", default="", help="positive elapsed milliseconds for a checked task")
    entry.add_argument("--check", action="append", default=[], help="one per patch in order, ok, error or E###")
    report = commands.add_parser("score", help="summarize human sheets as JSON on stdout")
    ranking = commands.add_parser("rank", help="rank tasks by observed success within each variant")
    ranking.add_argument("--paired", action="store_true", help="match readers on each task and measure across variants")
    coverage = commands.add_parser("paired-coverage", help="count matched readers per task and measure before ranking")
    outcomes = commands.add_parser("paired-outcomes",
                                   help="count matched readers who succeeded on both, one or neither variant")
    for command in (ranking, outcomes):
        command.add_argument("--minimum-readers", type=int, default=3,
                             help="distinct readers per reported measure (default 3, minimum 2)")
    for command in (report, ranking, coverage, outcomes):
        command.add_argument("--consented", action="store_true", required=True,
                             help="confirm permission to aggregate every submitted sheet")
        command.add_argument("sheets", nargs="+", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command in ("pack", "verify", "audit", "cohort"):
            revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
            if subprocess.run(["git", "diff", "--quiet", revision, "--", ".", str(REFERENCE)], cwd=ROOT).returncode:
                raise ValueError("use a clean corpus and quick reference to pin the trial revision")
            if args.command == "cohort":
                print(json.dumps(cohort(args.assignment, revision, args.rename, args.suite, args.coverage), indent=2))
                return
            action = {"pack": pack, "verify": verify, "audit": audit}[args.command]
            options = {}
            if args.command == "verify":
                options = {"reader_zip": args.reader_zip, "check_reader_zip": args.check_reader_zip}
            result = action(args.destination, revision, args.slot, args.rename, args.paired, args.suite, **options)
            if args.command == "audit":
                print(json.dumps(result, indent=2))
        elif args.command == "record":
            record(args.sheet, args.task, args.outcome, args.elapsed_ms, args.check)
        else:
            if args.command == "rank":
                result = rank(args.sheets, args.minimum_readers, args.paired)
            elif args.command == "paired-coverage":
                result = paired_coverage(args.sheets)
            elif args.command == "paired-outcomes":
                result = paired_outcomes(args.sheets, args.minimum_readers)
            else:
                result = score(args.sheets)
            print(json.dumps(result, indent=2, sort_keys=True))
    except (ValueError, OSError, csv.Error, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
