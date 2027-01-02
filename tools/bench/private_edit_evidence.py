"""Collect bounded sustained edit and KV emission evidence on a Linux CI worker."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path
from statistics import median
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.bench import benchmark_private_edits as private
from tools.bench import edit_stress as stress

SEED, STEPS_PER_CYCLE, CYCLES = 1, 80, 3
KV_SAMPLES, KV_ROUNDS = 3, 3
KV_TARGET_MS = 200


def repeated_schedule(schedule, cycles):
    """Repeat an existing schedule with its original files restored at each boundary."""
    initial, *rest = schedule["steps"]
    present = set(initial["files"])
    for step in rest:
        for name, text in step["files"].items():
            if text is None:
                present.remove(name)
            else:
                present.add(name)
    restore = {**initial, "kind": "reversal", "name": "restore initial sources",
               "files": {**initial["files"], **{name: None for name in sorted(present - initial["files"].keys())}}}
    return {**schedule, "steps": [initial, *rest, *([restore, *rest] * (cycles - 1))]}


def stress_evidence(report, schedule, worker, cycle_steps):
    steps, records = schedule["steps"], worker["records"]
    failures = [f"Stress step {row['step']} ({row['arm']}, {row['check']}) {row['detail']}"
                for row in report["failures"]]
    if report["not_covered"]:
        failures.append("Stress omitted pinned cases " + ", ".join(report["not_covered"]))
    if (worker["arm"] != stress.MODULE or len(records) != len(steps) or
            report["steps"] != len(steps) or not steps or len(steps) % cycle_steps):
        return [], [*failures, "Stress worker did not complete the sustained module schedule"]
    if not worker["peak_kib"]:
        failures.append("Stress worker did not report peak RSS")

    cycles = []
    for start in range(0, len(steps), cycle_steps):
        number = start // cycle_steps + 1
        cycle_steps_and_records = zip(steps[start:start + cycle_steps], records[start:start + cycle_steps], strict=True)
        invalid = repairs = private_reuses = successful_fallbacks = 0
        rss = []
        for offset, (step, record) in enumerate(cycle_steps_and_records):
            stats, outcome = record["module"], record["outcome"]
            invalid += step["kind"] == "invalid" and outcome != "ok" and record.get("published_kept", False)
            repairs += step["kind"] == "recovery" and step["name"] == "undo" and outcome == "ok"
            successful_fallbacks += outcome == "ok" and stats["fallback"] is not None
            private_reuses += (step["kind"] == "private" and outcome == "ok"
                               and stats["fallback"] is None and stats["reused"] > 0)
            rss.append(record["resident_kib"])
            if number > 1:
                difference = stress.compare(records[offset], record)
                if difference is not None:
                    failures.append(f"Stress cycle {number} step {offset} changed on reversal ({difference[1]})")
        for count, work in ((invalid, "failed edits preserving publication"), (repairs, "repairs undoing edits"),
                            (private_reuses, "private edits reusing modules")):
            if not count:
                failures.append(f"Stress cycle {number} has no {work}")
        resident = None
        if all(rss):
            resident = {"first": rss[0], "last": rss[-1], **stress.distribution(rss)}
        else:
            failures.append(f"Stress cycle {number} has missing RSS samples")
        cycles.append({"cycle": number, "failed_edits": invalid, "undo_repairs": repairs,
                       "private_edits_with_reuse": private_reuses, "successful_fallbacks": successful_fallbacks,
                       "resident_kib": resident})
    return cycles, failures


def _store_sequence(workers):
    rounds = [run["requests"]["store.crk"]["ms"] for run in workers]
    later = [value for row in rounds for value in row[2::2]]
    return {
        "first_ms": median(row[0] for row in rounds),
        "repeat_ms": median(later) if later else None,
        "undo_ms": median(value for row in rounds for value in row[1::2]),
        "first_slowest": sum(row[0] == max(row) for row in rounds),
        "rounds": len(rounds),
        "samples": sum(map(len, rounds)),
        "within_150": sum(value <= 150 for row in rounds for value in row),
        "within_target": sum(value <= KV_TARGET_MS for row in rounds for value in row),
    }


def _sequence_rows(summaries):
    lines = ["", "Store medians in ms by request order within each round. First slowest includes ties. "
             "Thresholds include edits and undos.", "",
             f"| Tree | First edit | Later edits | Undo | First slowest | ≤150 ms | ≤{KV_TARGET_MS} ms |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm, row in summaries.items():
        later = "n/a" if row["repeat_ms"] is None else f"{row['repeat_ms']:.2f}"
        lines.append(f"| {arm} | {row['first_ms']:.2f} | {later} | {row['undo_ms']:.2f} | "
                     f"{row['first_slowest']}/{row['rounds']} | {row['within_150']}/{row['samples']} | "
                     f"{row['within_target']}/{row['samples']} |")
    return lines


def kv_evidence(report, samples, rounds, *, arm="candidate"):
    failures = [f"KV {failure}" for failure in report["failures"]]
    workers = report["projects"].get("kv", {}).get(arm, [])
    if not report["emit_c"] or report["collection"] != "off" or len(workers) != rounds:
        return None, [*failures, "KV did not complete the isolated C-emission rounds"]
    edits = private.KV_EDITS
    expected_requests = {private.COLD: samples, private.NO_CHANGE: samples,
                         **dict.fromkeys(edits, 2 * samples)}
    # The untimed verifier checks the original and both states of every edit.
    expected_answers = sum(expected_requests.values()) + 1 + 2 * len(edits)
    retained, answers = [], 0
    elapsed = {label: [] for label in expected_requests}
    counts = {label: [] for label in expected_requests}
    unavailable = []
    for index, worker in enumerate(workers, 1):
        reason = worker.get("counter_unavailable")
        if reason:
            unavailable.append(f"Round {index} reported {reason}")
        for label, count in expected_requests.items():
            timings = worker["requests"].get(label, {}).get("ms", [])
            if len(timings) != count:
                failures.append(f"KV round {index} did not measure {count} {label} requests")
                timings = []
            elif any(type(value) not in (int, float) or not isfinite(value) or value <= 0 for value in timings):
                failures.append(f"KV round {index} has invalid timings for {label}")
                timings = []
            instructions = worker["requests"].get(label, {}).get("instructions", [])
            if not reason and (len(instructions) != count or any(value <= 0 for value in instructions)):
                unavailable.append(f"Round {index} had incomplete counts for {label}")
            counts[label].extend(instructions)
            elapsed[label].extend(timings)
        answers += worker["answers_compared"]
        if worker["answers_compared"] != expected_answers:
            failures.append(f"KV round {index} did not check all {expected_answers} answers")
        by_edit = worker["memory"].get("by_edit", {})
        if set(by_edit) != set(edits) or any(set(by_edit[label]) != {"new", "old"} for label in edits):
            failures.append(f"KV round {index} did not record retained data for both directions of every edit")
        else:
            values = [by_edit[label][direction] for label in edits for direction in ("new", "old")]
            if (any(type(value) is not int or value <= 0 for value in values)
                    or worker["memory"].get("after_edit_bytes") != max(values)):
                failures.append(f"KV round {index} has inconsistent retained bytes")
            else:
                retained.append(max(values))
    store_ms = elapsed["store.crk"]
    return {
        "request_ms": {
            label: {"samples": len(values), "min": min(values), "median": median(values), "max": max(values)}
            for label, values in elapsed.items() if values
        },
        "counter_unavailable": unavailable,
        "compiler_instructions": None if unavailable else {
            label: {"samples": len(values), "min": min(values), "median": median(values), "max": max(values)}
            for label, values in counts.items()
        },
        "store_sequence": _store_sequence(workers) if store_ms and not failures else None,
        "store_samples": len(store_ms), "target_ms": KV_TARGET_MS, "answers_compared": answers,
        "max_retained_bytes": max(retained, default=None),
        "store_median_ms": median(store_ms) if store_ms else None,
        "store_range_ms": [min(store_ms), max(store_ms)] if store_ms else None,
    }, failures


def _matched_workers(report, rounds):
    arms = ("base", "candidate")
    if (report["rounds"] != rounds or report["samples"] != KV_SAMPLES or report["profile_passes"]
            or report.get("profile_bodies") or set(report["projects"].get("kv", {})) != set(arms)):
        raise ValueError(f"Expected {rounds} unprofiled, paired KV rounds")
    workers = report["projects"]["kv"]
    for arm in arms:
        _, failures = kv_evidence(report, KV_SAMPLES, rounds, arm=arm)
        if failures:
            raise ValueError(f"{arm}: " + ", ".join(failures))
    for turn in range(rounds):
        for position, arm in enumerate(arms[::-1] if turn % 2 else arms, 1):
            worker = workers[arm][turn]
            if (worker.get("round"), worker.get("position")) != (turn + 1, position):
                raise ValueError(f"Unexpected launch order for {arm} round {turn + 1}")
    return workers


def _round_ratios(workers, label):
    return [median(right["requests"][label]["ms"]) / median(left["requests"][label]["ms"])
            for left, right in zip(workers["base"], workers["candidate"], strict=True)]


def _cold_target(paired, repeated):
    """Stress the observed range with the largest control factor in either direction."""
    ratios = _round_ratios(paired, private.COLD)
    controls = _round_ratios(repeated, private.COLD)
    factor = max(max(controls), 1 / min(controls))
    low, high = min(ratios) / factor, max(ratios) * factor
    status = "within" if high <= 1.01 else "above" if low > 1.01 else "unresolved"
    return (f"The 1% KV cold overhead assessment on this runner is **{status}**. "
            f"{sum(r <= 1.01 for r in ratios)}/{len(ratios)} paired rounds were at or below 1%. "
            f"Applying the largest same-revision timing factor ({factor:.3f}×) in both directions "
            f"expands the observed range to {100 * (low - 1):+.2f}% through {100 * (high - 1):+.2f}%. "
            "This sensitivity check gives no confidence level and does not gate CI.")


def store_target_rows(workers):
    """Split the timed store edit/undo pairs without pooling either revision."""
    rows = ["", f"Store requests at or below {KV_TARGET_MS} ms on this runner. "
            "Each round alternates edits and undos. The retained peak covers all edited files.", "",
            "| Tree | Edit median ms | Edits in target | Undo median ms | Undos in target | Peak retained bytes |",
            "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for arm in ("base", "candidate"):
        runs = workers[arm]
        cells = [arm]
        for offset in (0, 1):
            values = [value for run in runs for value in run["requests"]["store.crk"]["ms"][offset::2]]
            cells.extend((f"{median(values):.2f}", f"{sum(x <= KV_TARGET_MS for x in values)}/{len(values)}"))
        cells.append(f"{max(run['memory']['after_edit_bytes'] for run in runs):,}")
        rows.append("| " + " | ".join(cells) + " |")
    return rows


def describe_control(comparison, control):
    """Report the spread of two experiments separately, without subtracting noise."""
    paired, repeated = (_matched_workers(report, 6) for report in (comparison, control))
    for key in ("machine", "python"):
        if not comparison.get(key) or comparison[key] != control.get(key):
            raise ValueError(f"Expected matching {key} metadata for the KV control")
    candidate = comparison["trees"]["candidate"]["commit"]
    base = comparison["trees"]["base"]["commit"]
    if (not candidate or not base or base == candidate or base.endswith("-dirty") or candidate.endswith("-dirty")
            or any(control["trees"][arm]["commit"] != candidate for arm in ("base", "candidate"))):
        raise ValueError("Expected distinct clean revisions and the candidate on both control arms")

    lines = ["## KV timing control", "",
             f"Architecture `{comparison['machine']}` on Python `{comparison['python']}`. "
             f"Six alternating rounds comparing `{base}` with `{candidate}`, then six comparing "
             "the candidate with itself. Positive changes mean a slower second arm. "
             "Ranges span observed paired changes across rounds.", "",
             "| Request | Candidate vs base | Same revision |", "| --- | ---: | ---: |"]
    for label in (private.COLD, private.NO_CHANGE, *private.KV_EDITS):
        cells = []
        for workers in (paired, repeated):
            changes = [100 * (ratio - 1) for ratio in _round_ratios(workers, label)]
            cells.append(f"{median(changes):+.2f}% ({min(changes):+.2f}% to {max(changes):+.2f}%)")
        lines.append(f"| {label} | {cells[0]} | {cells[1]} |")
    lines += store_target_rows(paired)
    lines += _sequence_rows({arm: _store_sequence(paired[arm]) for arm in ("base", "candidate")})
    lines += ["", _cold_target(paired, repeated)]
    for title, workers in (("Candidate vs base", paired), ("Same revision", repeated)):
        rows = paired_cpu_rows(workers)
        if rows:
            lines += ["", f"### {title}", *rows]
    return "\n".join(lines) + "\n"


def paired_cpu_rows(workers):
    """Older reports have elapsed samples alone. Never mix partial CPU samples."""
    labels = (private.NO_CHANGE, "store.crk")
    if not any("cpu_ms" in run["requests"][label] for runs in workers.values() for run in runs for label in labels):
        return []
    lines = ["", "Median elapsed and process CPU time for the same requests. "
             "A gap can reflect waiting or scheduling. It does not identify a cause.", "",
             "| Round | Request | Base wall ms | Base CPU ms | Candidate wall ms | Candidate CPU ms |",
             "| ---: | --- | ---: | ---: | ---: | ---: |"]
    for number, pair in enumerate(zip(workers["base"], workers["candidate"], strict=True), 1):
        for label in labels:
            cells = []
            for arm, run in zip(("base", "candidate"), pair, strict=True):
                row = run["requests"][label]
                cpu = row.get("cpu_ms")
                if (not isinstance(cpu, list) or len(cpu) != len(row["ms"])
                        or any(type(v) not in (int, float) or not isfinite(v) or v < 0 for v in cpu)):
                    raise ValueError(f"{arm} round {number} has missing or invalid CPU times for {label}")
                cells.extend((median(row["ms"]), median(cpu)))
            lines.append(f"| {number} | {label} | " + " | ".join(f"{value:.2f}" for value in cells) + " |")
    return lines


def describe_paired_kv(report):
    """Check the two counterbalanced CI rounds before interpreting their medians."""
    arms = ("base", "candidate")
    workers = _matched_workers(report, 2)
    lines = ["## Matched KV rounds", "",
             "Cold and store times are medians through hosted C. Retained bytes are the largest "
             "measurement after any edit or undo in a separate traced replay.", "",
             "| Round | First tree | Tree | Cold ms | Store ms | Peak bytes | Peak file | Direction |",
             "| ---: | --- | --- | ---: | ---: | ---: | --- | --- |"]
    cold_ratios = []
    for number, order in enumerate((arms, arms[::-1]), 1):
        cold = {}
        for arm in order:
            worker = workers[arm][number - 1]
            cold[arm] = median(worker["requests"][private.COLD]["ms"])
            store = median(worker["requests"]["store.crk"]["ms"])
            peak, file, direction = max(
                (worker["memory"]["by_edit"][label][key], label, direction)
                for label in private.KV_EDITS for key, direction in (("new", "edit"), ("old", "undo")))
            lines.append(f"| {number} | {order[0]} | {arm} | {cold[arm]:.2f} | {store:.2f} | "
                         f"{peak:,} | {file} | {direction} |")
        cold_ratios.append(cold["candidate"] / cold["base"])
    lines += _sequence_rows({arm: _store_sequence(workers[arm]) for arm in arms})
    lines += paired_cpu_rows(workers)
    lines += ["", f"Median paired cold change {100 * (median(cold_ratios) - 1):+.2f}%. "
              f"The two rounds span {100 * (min(cold_ratios) - 1):+.2f}% to {100 * (max(cold_ratios) - 1):+.2f}%. "
              "Cold overhead remains unresolved in this job. Read each six-round KV control separately. "
              f"Review targets are at most 1% cold overhead, at most {KV_TARGET_MS} ms per store edit "
              "and less than 20,000,000 retained bytes. These measurements do not set pass or fail."]
    return "\n".join(lines) + "\n"


EMISSION_PHASES = ("IR join", "emitter setup", "C generation", "fragment publication")
EMISSION_COUNTS = ("fragment hits", "bodies emitted", "fragments published")


def emission_row(profile):
    """Reconcile the C subtree in ns before rounding its exclusive costs for display."""
    children = defaultdict(list)
    for event in profile["events"]:
        children[event["parent_id"]].append(event)
    roots = [event for event in children[None] if event["phase"] == "C emission"]
    if len(roots) != 1:
        raise ValueError("Expected one top-level C emission")
    root = roots[0]
    phases = children[root["id"]]
    if tuple(event["phase"] for event in phases) != EMISSION_PHASES:
        raise ValueError("Incomplete C emission phases")

    def reconcile(event):
        subs = children[event["id"]]
        total = event["exclusive_ns"] + sum(reconcile(child) for child in subs)
        if event["error"] or event["exclusive_ns"] < 0 or total != event["inclusive_ns"]:
            raise ValueError(f"Unreconciled phase {event['phase']}")
        return total

    total = reconcile(root)
    exclusive = [event["exclusive_ns"] for event in phases]
    nested = total - root["exclusive_ns"] - sum(exclusive)
    counts = [profile.get("counters", {}).get(name) for name in EMISSION_COUNTS]
    if any(type(value) is not int or value < 0 for value in counts):
        raise ValueError("Incomplete C emission counters")
    return [*exclusive, nested, root["exclusive_ns"], total], counts


def _profile_answers(samples, edits):
    # Timed requests, original, edit and undo, both pass directions,
    # repaired edit and both body directions.
    return 2 * samples * (1 + len(edits)) + 1 + (2 + 3 + 2) * len(edits)


def _phase_costs(profile):
    """Charge each event once, even if a named pass runs more than once."""
    events = profile["events"]
    ids = {event["id"] for event in events}
    children = defaultdict(list)
    for event in events:
        children[event["parent_id"]].append(event)
    if (None in ids or len(ids) != len(events)
            or sorted(e["phase"] for e in children[None]) != ["C emission", "module request"]):
        raise ValueError("Expected distinct event IDs and both KV profile roots")
    pending = children[None].copy()
    costs = defaultdict(int)
    visited = 0
    while pending:
        event = pending.pop()
        visited += 1
        nested = children[event["id"]]
        exclusive = event["exclusive_ns"]
        if (event["error"] or type(exclusive) is not int or exclusive < 0 or type(event["inclusive_ns"]) is not int
                or exclusive + sum(child["inclusive_ns"] for child in nested) != event["inclusive_ns"]):
            raise ValueError(f"Unreconciled phase {event['phase']}")
        costs[event["phase"]] += exclusive
        pending.extend(nested)
    if visited != len(events):
        raise ValueError("Disconnected profile events")
    # Require the same C scopes and fragment accounting as --profiles.
    emission_row(profile)
    return costs


def _setup_walks(profile, setup):
    counters = profile["counters"]
    keys = ("prior declarations", "prior declaration ns", "current declarations", "current declaration ns")
    if all(key not in counters for key in keys):
        return "n/a | n/a"
    values = [counters.get(key) for key in keys]
    if any(type(n) is not int or n < 0 for n in values):
        raise ValueError("Invalid declaration counters")
    prior, old_ns, current, new_ns = values
    if (prior > current or old_ns + new_ns > setup
            or (not prior and old_ns) or (not current and new_ns)):
        raise ValueError("Unreconciled declaration counters")
    return f"{prior} / {old_ns / 1e6:.3f} | {current} / {new_ns / 1e6:.3f}"


def _first_edit_rows(workers, turn):
    runs = [workers[arm][turn] for arm in ("base", "candidate")]
    if all("first_store_pass" not in run for run in runs):
        return []  # Older reports contain only repeat profiles.
    lines = [f"### First store.crk edit, round {turn + 1}", "",
             "First minus repeat on each tree, in exclusive ms. A fresh store starts the verification "
             "replay. A phase absent on one path contributes zero.", "",
             "| Phase | Base first | Base repeat | Difference | Candidate first | Candidate repeat | Difference |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    pairs, walks = [], []
    for arm, run in zip(("base", "candidate"), runs, strict=True):
        first = run.get("first_store_pass")
        if not first or first.get("direction") != "new":
            raise ValueError("Expected first store edit on both trees")
        repeat = run["passes"]["store.crk"][0]
        pair = _phase_costs(first), _phase_costs(repeat)
        pairs.append(pair)
        for label, profile, costs in (("first", first, pair[0]), ("repeat", repeat, pair[1])):
            cells = _setup_walks(profile, costs["emitter setup"])
            walks.append(f"| {arm} | {label} | {cells} |")
    names = {name for pair in pairs for costs in pair for name in costs}
    for name in [*sorted(names), None]:
        cells = [name or "Total"]
        for pair in pairs:
            first, repeat = (sum(costs.values()) if name is None else costs.get(name, 0) for costs in pair)
            cells.extend((f"{first / 1e6:.3f}", f"{repeat / 1e6:.3f}", f"{(first - repeat) / 1e6:+.3f}"))
        lines.append("| " + " | ".join(cells) + " |")
    return [*lines, "", "Declaration walks included in emitter setup. Older profiles show n/a.", "",
            "| Tree | Edit | Prior count / ms | Current count / ms |",
            "| --- | --- | ---: | ---: |", *walks, ""]


def describe_paired_profiles(report):
    """Compare the two instrumented KV trees from one sustained job."""
    workers = report["projects"]["kv"]
    arms = ("base", "candidate")
    rounds = report["rounds"]
    if (report["failures"] or not (report["emit_c"] and report["profile_passes"] and report["profile_bodies"])
            or rounds < 1 or report["samples"] < 1 or set(workers) != set(arms)
            or any(len(workers[arm]) != rounds for arm in arms)):
        raise ValueError("Expected successful paired KV C profiles")
    edits = private.APP_EDITS["kv"]
    expected = _profile_answers(report["samples"], edits)
    lines = ["## Paired KV phase costs", "",
             "Instrumented replay in exclusive milliseconds. Change is candidate minus base. "
             "Repeated phases are summed. Totals use unrounded times. Per-fragment clock coverage can vary by "
             "revision. Module setup excludes source and import resolution. Dependency validation excludes "
             "nested rechecks. Module request is the remainder after the named phases. Use the separate "
             "uninstrumented comparison for elapsed time.", ""]
    for turn in range(rounds):
        order = arms[::-1] if turn % 2 else arms
        pair = []
        for arm in arms:
            worker = workers[arm][turn]
            if (worker["failures"] or worker["answers_compared"] != expected
                    or (worker["round"], worker["position"]) != (turn + 1, order.index(arm) + 1)
                    or set(worker["passes"]) != set(edits)):
                raise ValueError(f"Invalid {arm} KV replay in round {turn + 1}")
            pair.append(worker["passes"])
        for edit in edits:
            if any([row["direction"] for row in passes[edit]] != ["new", "old"] for passes in pair):
                raise ValueError(f"Expected edit then undo for {edit}")
            for index, direction in enumerate(("edit", "undo")):
                base, candidate = (_phase_costs(passes[edit][index]) for passes in pair)
                label = f"{edit} {direction}, round {turn + 1}"
                if base.keys() != candidate.keys():
                    raise ValueError(f"Incompatible phase names for {label}")
                lines.extend([f"### {label}", "",
                              "| Phase | Base | Candidate | Change |",
                              "| --- | ---: | ---: | ---: |"])
                rows = [(phase, base[phase], candidate[phase])
                        for phase in sorted(candidate, key=lambda name: (-candidate[name], name))]
                rows.append(("Total", sum(base.values()), sum(candidate.values())))
                for phase, left, right in rows:
                    lines.append(f"| {phase} | {left / 1e6:.3f} | {right / 1e6:.3f} | {(right - left) / 1e6:+.3f} |")
                lines.append("")
        lines += _first_edit_rows(workers, turn)
    return "\n".join(lines)


def generation_row(profile):
    """Split inclusive generation once. Validation and inflate are inside the body loop."""
    counters = profile["counters"]
    generation, = [e["inclusive_ns"] for e in profile["events"] if e["phase"] == "C generation"]
    names = ("C generation ns: signatures", "C generation ns: bodies", "C generation ns: runtime selection",
             "fragment validation ns", "fragment decompression ns", "compressed hits")
    values = [counters.get(name) for name in names]
    if any(type(value) is not int or value < 0 for value in values):
        raise ValueError("Incomplete C generation counters")
    signatures, bodies, runtime, validation, inflate, packed = values
    other_bodies = bodies - validation - inflate
    other = generation - signatures - bodies - runtime
    if (other_bodies < 0 or other < 0 or packed > counters["fragment hits"]
            or (not packed and inflate)):
        raise ValueError("Inconsistent C generation counters")
    return [signatures, validation, inflate, other_bodies, runtime, other, generation], packed


def packing_row(profile, packed):
    """Count bytes read from hits, including headers and checksums."""
    counters = profile["counters"]
    zstd, size = counters.get("zstd hits"), counters.get("packed hit bytes")
    if (type(zstd) is not int or not 0 <= zstd <= packed or type(size) is not int
            or size < packed or (not packed and size)):
        raise ValueError("Inconsistent C packing counters")
    return zstd, size


def linkage_row(profile, other):
    """The native unit stages are a subset of other generation."""
    counters = profile["counters"]
    times = [counters.get("C generation ns: " + name)
             for name in ("native references and linkage", "native units", "source assembly")]
    reused = counters.get("linkage graph reused")
    size, over = counters.get("linkage graph bytes"), counters.get("linkage graph over budget")
    if (type(reused) is not int or reused not in (0, 1)
            or type(size) is not int or size < 0 or type(over) is not int or over not in (0, 1)
            or (over and size) or (reused and not (over or size))
            or any(type(value) is not int or value < 0 for value in times) or sum(times) > other):
        raise ValueError("Inconsistent C linkage counters")
    return times, reused, size, over


def describe_profiles(report):
    """Check only the candidate breakdown. A base compiler can predate the phase scopes."""
    if report["failures"] or not (report["emit_c"] and report["profile_passes"] and report.get("profile_bodies")):
        raise ValueError("Expected successful C pass and body replays")
    lines = ["## Candidate C emission", "",
             "Exclusive milliseconds from a separate replay. Nested work and the outer scope are listed separately. "
             "Totals use unrounded times. The final three columns count fragments or bodies.", "",
             "| Project | Round | Edit | Direction | IR join | Setup | Generate | Publish | Nested | Outer | Total | "
             "Hits | Emitted | Published |", "| --- | ---: | --- | --- |" + " ---: |" * 10]
    regions = ["", "### Inside C generation", "",
               "Inclusive generation split into disjoint milliseconds. Validation includes replaying type declarations. "
               "Signatures include the shared check of records and names when declaration replay is active. "
               "Reused declarations count the saved C typedefs restored before body emission. "
               "Inflate includes UTF-8 decoding. Runtime covers header selection and assembly. "
               "Per-fragment clocks add overhead in this replay. Compare elapsed times separately.", "",
               "| Project | Round | Edit | Direction | Signatures | Validation | Inflate | Other body work | "
               "Runtime | Other generation | Total | Compressed hits | Zstd hits | Packed hit bytes | Reused declarations |",
               "| --- | ---: | --- | --- |" + " ---: |" * 11]
    linkage = ["", "### Native unit assembly", "",
               "Milliseconds inside Other generation. Graph reuse is 1 when the ordered call sites matched. "
               "Budget bytes cover the retained call index and cycle set. Over budget is 1 when the graph "
               "was built but could not be kept. Linkage covers C emission before Clang or the external linker runs.", "",
               "| Project | Round | Edit | Direction | References and linkage | Native units | Source assembly | "
               "Graph reuse | Budget bytes | Over budget |",
               "| --- | ---: | --- | --- |" + " ---: |" * 6]
    for name, edits in private.APP_EDITS.items():
        workers = report["projects"].get(name, {}).get("candidate", [])
        if not workers or len(workers) != report["rounds"]:
            raise ValueError(f"Missing candidate rounds for {name}")
        expected = _profile_answers(report["samples"], edits)
        for turn, worker in enumerate(workers, 1):
            if worker["answers_compared"] != expected:
                raise ValueError(f"{name} round {turn} did not verify all {expected} answers")
            for edit in edits:
                profiles = worker["passes"].get(edit, [])
                if [row["direction"] for row in profiles] != ["new", "old"]:
                    raise ValueError(f"{name} round {turn} missing edit or undo for {edit}")
                for direction, profile in zip(("edit", "undo"), profiles, strict=True):
                    try:
                        times, counts = emission_row(profile)
                        parts, packed = generation_row(profile)
                        zstd, size = packing_row(profile, packed)
                        stages, reused, cost, over = linkage_row(profile, parts[-2])
                        declarations = "n/a"
                        if "signature declarations reused" in profile["counters"]:
                            declarations = profile["counters"]["signature declarations reused"]
                            if type(declarations) is not int or declarations < 0:
                                raise ValueError("Invalid signature declaration count")
                    except ValueError as error:
                        raise ValueError(f"{name} round {turn} {edit} {direction}: {error}") from error
                    cells = [name, str(turn), edit, direction, *(f"{value / 1e6:.3f}" for value in times),
                             *map(str, counts)]
                    lines.append("| " + " | ".join(cells) + " |")
                    values = [*cells[:4], *(f"{value / 1e6:.3f}" for value in parts),
                              str(packed), str(zstd), str(size), str(declarations)]
                    regions.append("| " + " | ".join(values) + " |")
                    cells = [*cells[:4], *(f"{value / 1e6:.3f}" for value in stages),
                             str(reused), str(cost), str(over)]
                    linkage.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines + regions + linkage) + "\n"


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def describe(evidence):
    lines = ["# Private edit evidence", "",
             f"Schedule `{evidence['schedule_sha256']}` with {evidence['steps']} requests per isolated arm.",
             f"Failed correctness and coverage checks **{len(evidence['failures'])}**.", "",
             "| Cycle | Failed edits | Undo repairs | Private edits with module hits | Successful fallbacks | "
             "First RSS MiB | Median RSS MiB | Last RSS MiB | Max RSS MiB |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in evidence["cycles"]:
        rss = row["resident_kib"]
        sizes = " | ".join(f"{rss[key] / 1024:.1f}" if rss else "n/a" for key in ("first", "p50", "last", "max"))
        lines.append(f"| {row['cycle']} | {row['failed_edits']} | {row['undo_repairs']} | "
                     f"{row['private_edits_with_reuse']} | {row['successful_fallbacks']} | {sizes} |")
    peak = evidence["module_peak_kib"]
    if peak:
        lines += ["", f"Module worker peak RSS was {peak / 1024:.1f} MiB."]
    kv = evidence["kv"]
    if kv and kv["store_median_ms"] is not None:
        low, high = kv["store_range_ms"]
        med, target = kv["store_median_ms"], kv["target_ms"]
        lines += ["", f"KV store edits and reversals through hosted C took a median {med:.1f} ms "
                  f"({low:.1f}–{high:.1f} ms across {kv['store_samples']} samples). "
                  f"The median was {med - target:+.1f} ms relative to the {target} ms target."]
    if kv and kv.get("store_sequence"):
        lines += _sequence_rows({"candidate": kv["store_sequence"]})
    if kv and kv["request_ms"]:
        lines += ["", "KV hosted C emission, including checking and lowering.", "",
                  "| Request | Samples | Min ms | Median ms | Max ms |", "| --- | ---: | ---: | ---: | ---: |"]
        for label, row in kv["request_ms"].items():
            lines.append(f"| {label} | {row['samples']} | {row['min']:.1f} | {row['median']:.1f} | {row['max']:.1f} |")
    if kv and kv["max_retained_bytes"] is not None:
        lines += ["", f"KV peak retained Python allocations after an edit or reversal were "
                  f"{kv['max_retained_bytes'] / 1e6:.2f} MB."]
    if kv and kv["compiler_instructions"]:
        lines += ["", "KV compiler thread, user-space hardware instructions through C emission.", "",
                  "| Request | Samples | Min | Median | Max |", "| --- | ---: | ---: | ---: | ---: |"]
        for label, row in kv["compiler_instructions"].items():
            lines.append(f"| {label} | {row['samples']} | {row['min']:,} | {row['median']:,} | {row['max']:,} |")
    elif kv:
        lines += ["", "KV compiler instruction counts unavailable. Timing and memory are reported separately.",
                  *[f"- {reason}" for reason in kv["counter_unavailable"]]]
    if evidence["failures"]:
        lines += ["", "## Failures", "", *(f"- {failure}" for failure in evidence["failures"])]
    return "\n".join(lines) + "\n"


def run(output):
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Output directory must be absent or empty: {output}")
    output.mkdir(parents=True, exist_ok=True)
    schedule = repeated_schedule(stress.plan(SEED, STEPS_PER_CYCLE), CYCLES)
    replay = output / "sustained-schedule.json"
    write_json(replay, schedule)

    stress_output = output / "stress"
    stress_report = stress.run(stress_output, replay=replay, cold=0)
    worker = json.loads((stress_output / "workers" / "module-0.result.json").read_text())
    cycles, failures = stress_evidence(stress_report, schedule, worker, STEPS_PER_CYCLE)
    kv_report = private.run({"candidate": ROOT}, ["kv"], KV_SAMPLES, KV_ROUNDS, collection="off", emit_c=True)
    write_json(output / "kv.json", kv_report)
    kv, kv_failures = kv_evidence(kv_report, KV_SAMPLES, KV_ROUNDS)

    evidence = {"revision": stress_report["revision"], "schedule_sha256": stress_report["schedule_sha256"],
                "steps": len(schedule["steps"]), "cycles": cycles, "module_peak_kib": worker["peak_kib"],
                "kv": kv, "failures": [*failures, *kv_failures]}
    write_json(output / "evidence.json", evidence)
    (output / "evidence.md").write_text(describe(evidence), encoding="utf-8")
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output-dir", type=Path)
    mode.add_argument("--paired-kv", type=Path, help="Validate the two matched CI rounds from paired.json")
    mode.add_argument("--kv-control", nargs=2, type=Path, metavar=("COMPARISON", "CONTROL"),
                      help="Compare six matched rounds with six candidate-only rounds")
    mode.add_argument("--paired-profiles", type=Path, help="Compare KV phase costs from paired-profiles.json")
    mode.add_argument("--profiles", type=Path, help="Validate and summarize a separate C profile JSON report")
    args = parser.parse_args()
    try:
        if args.kv_control:
            print(describe_control(*(json.loads(path.read_text(encoding="utf-8")) for path in args.kv_control)), end="")
            return 0
        if args.paired_kv:
            print(describe_paired_kv(json.loads(args.paired_kv.read_text(encoding="utf-8"))), end="")
            return 0
        if args.paired_profiles:
            try:
                print(describe_paired_profiles(json.loads(args.paired_profiles.read_text(encoding="utf-8"))), end="")
            except (KeyError, TypeError) as error:
                raise ValueError(f"Malformed paired profile: {error}") from error
            return 0
        if args.profiles:
            print(describe_profiles(json.loads(args.profiles.read_text(encoding="utf-8"))), end="")
            return 0
        if sys.platform != "linux":
            parser.error("Linux is required for per-request RSS")
        evidence = run(args.output_dir.resolve())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"private_edit_evidence: {error}", file=sys.stderr)
        return 1
    print(describe(evidence), end="")
    return int(bool(evidence["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
