"""Collect bounded sustained edit and KV emission evidence on a Linux CI worker."""
from __future__ import annotations

import argparse
import json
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


def kv_evidence(report, samples, rounds):
    failures = [f"KV {failure}" for failure in report["failures"]]
    workers = report["projects"].get("kv", {}).get("candidate", [])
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
            instructions = worker["requests"].get(label, {}).get("instructions", [])
            if not reason and (len(instructions) != count or any(value <= 0 for value in instructions)):
                unavailable.append(f"Round {index} had incomplete counts for {label}")
            counts[label].extend(instructions)
            elapsed[label].extend(timings)
        answers += worker["answers_compared"]
        if worker["answers_compared"] != expected_answers:
            failures.append(f"KV round {index} did not check all {expected_answers} answers")
        by_edit = worker["memory"].get("by_edit", {})
        if any(set(by_edit.get(label, {})) != {"new", "old"} for label in edits):
            failures.append(f"KV round {index} did not record retained data for both directions of every edit")
        else:
            retained.append(worker["memory"]["after_edit_bytes"])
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
        "store_samples": len(store_ms), "target_ms": KV_TARGET_MS, "answers_compared": answers,
        "max_retained_bytes": max(retained, default=None),
        "store_median_ms": median(store_ms) if store_ms else None,
        "store_range_ms": [min(store_ms), max(store_ms)] if store_ms else None,
    }, failures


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
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("Linux is required for per-request RSS")
    try:
        evidence = run(args.output_dir.resolve())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"private_edit_evidence: {error}", file=sys.stderr)
        return 1
    print(describe(evidence), end="")
    return int(bool(evidence["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
