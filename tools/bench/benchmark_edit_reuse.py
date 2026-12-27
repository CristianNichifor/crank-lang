"""Edit-reuse measurement on a frozen, aggregate-heavy connected workload.

The workload under ``benchmarks/edit-reuse/workload`` joins the graph analyzer,
the compiler-style pipeline, the self-hosted lexer and parser, and one module
of records, owning enums, generic data and a generic function. It is pinned by
``WORKLOAD_SHA256``; scripted edits are applied to a private copy.

Each worker process walks the same scenarios in order with one persistent
compiler session. The legacy ``session`` arm disables whole-bundle reuse and
``session+bundle`` enables it. The ``module`` arm uses the module compiler.
Every request is compared with a fresh stable compile plus C emission of the
same source state. Bundles embed source paths, so comparisons are made within
a worker. Runs alternate arm order between rounds and pair order between
scenarios. One extra worker per arm profiles compiler phases and reuse.

    python3 tools/bench/benchmark_edit_reuse.py --output-dir outputs/edit-reuse --rounds 3

Timings cover compilation and C emission in a warmed process. They exclude
process start, native compilation and linking.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

ROOT = Path(__file__).resolve().parents[2]
WORKLOAD = ROOT / "benchmarks" / "edit-reuse" / "workload"
# Re-pinned after the trait and assertion rename to the final names.
WORKLOAD_SHA256 = "cdf675c9ae42dca974b056fefb72ec79c33cbb324ce431d802f44ff3792d5980"
FORMAT = "unified.edit-reuse-benchmark.v2"
# Arm name -> CEmissionSession(reuse_unchanged_bundle=...).
ARMS = {"session": False, "session+bundle": True}
MEASUREMENT_ARMS = (*ARMS, "module")
SCENARIOS = ("cold", "unchanged", "scalar-leaf-body", "leaf-body", "unchanged-after-edit",
             "interface", "layout", "generic-body")
# (file, old, new) replacements; each old text must occur exactly once.
EDITS = {
    "scalar-leaf-body": (
        ("graph/parser.crk", "{ return byte == 32 or byte == 9 }",
         "{ return byte == 9 or byte == 32 }"),),
    "leaf-body": (
        ("report.crk", "Outcome.Scalar(value) { return value + 2 }",
         "Outcome.Scalar(value) { return value + 3 }"),),
    "interface": (
        ("report.crk", "export fn weigh(outcome: Outcome) -> u64 {",
         "export fn weigh(outcome: Outcome, bias: u64) -> u64 {"),
        ("report.crk", "Outcome.Empty { return 1 }", "Outcome.Empty { return 1 + bias }"),
        ("report.crk", "weigh(move outcome)", "weigh(move outcome, 7)"),
        ("main.crk", "weigh(move first)", "weigh(move first, 7)")),
    "layout": (
        ("report.crk", "pub type Sample { id: u64, weight: u64 }",
         "pub type Sample { id: u64, weight: u64, scale: u64 }"),
        ("report.crk", "Sample { id: value, weight: value % 7 }",
         "Sample { id: value, weight: value % 7, scale: 2 }"),
        ("report.crk", "sample.weight * 3", "sample.weight * 3 * sample.scale")),
    "generic-body": (
        ("report.crk", "export fn identity(comptime T: Type, value: T) -> T { return value }",
         "export fn identity(comptime T: Type, value: T) -> T {\n"
         "    let copy = value\n    return copy\n}"),),
}


def inventory(root):
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(root).rglob("*.crk"))}


def workload_sha256(root=WORKLOAD):
    encoded = json.dumps(inventory(root), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def prepare(destination):
    """Copy the pinned workload; refuse a drifted or pre-existing tree."""
    if workload_sha256() != WORKLOAD_SHA256:
        raise ValueError("Edit-reuse workload differs from its pinned inventory")
    shutil.copytree(WORKLOAD, destination)
    return Path(destination) / "main.crk"


def mutate(root, scenario):
    for name, old, new in EDITS.get(scenario, ()):
        path = Path(root) / name
        text = path.read_text()
        if text.count(old) != 1:
            raise ValueError(f"{scenario}: edit anchor is not unique in {name}: {old!r}")
        path.write_text(text.replace(old, new))


def reuse_gate(function):
    """Name the first signature rule that keeps a function out of reuse."""
    from crank_lang.incremental.incremental_functions import _scalar
    attrs = function.attrs
    identity = attrs.get("function_instance_id")
    if type(identity) is not tuple or len(identity) != 2:
        return "no stable identity"
    if identity[1]:
        return "generic specialization"
    if any(type(attrs.get(name)) is not str for name in (
            "source_signature_sha256", "source_body_sha256", "source_location_sha256")):
        return "no source revision"
    if attrs.get("using") is not None:
        return "ambient context"
    if attrs.get("constraints") or attrs.get("foreign"):
        return "constraints or foreign"
    if not _scalar(attrs.get("return")):
        return "non-scalar return"
    for parameter in attrs.get("params", ()):
        if parameter.attrs.get("comptime"):
            return "comptime parameter"
        if parameter.attrs.get("mutable") or parameter.attrs.get("readonly"):
            return "borrowed parameter"
        if not _scalar(parameter.attrs.get("type")):
            return "non-scalar parameter"
    return None


def _eligibility(ir, entries):
    gates = {}
    for function in ir.functions.values():
        gate = reuse_gate(function)
        if gate is None:
            gate = ("reusable" if function.attrs["function_instance_id"] in entries
                    else "scalar signature, body not replayable")
        gates[gate] = gates.get(gate, 0) + 1
    return dict(sorted(gates.items(), key=lambda item: (-item[1], item[0])))


def _phases(profiler, total_ns):
    phases = {}
    for event in sorted(profiler.events, key=lambda event: event["id"]):
        row = phases.setdefault(event["phase"], {"count": 0, "exclusive_ns": 0, "inclusive_ns": 0})
        row["count"] += 1
        row["exclusive_ns"] += event["exclusive_ns"]
        row["inclusive_ns"] += event["inclusive_ns"]
    attributed = sum(row["exclusive_ns"] for row in phases.values())
    # Dependency summaries, manifests and C emission have no phase of their own.
    phases["unattributed"] = {"count": 1, "exclusive_ns": max(0, total_ns - attributed),
                              "inclusive_ns": max(0, total_ns - attributed)}
    return phases


def run_worker(config):
    from crank_lang.incremental import semantic_session
    if not semantic_session._BOOTSTRAPPED:
        raise RuntimeError("Worker requires the strict semantic source bootstrap")
    from crank_lang.backends.c.backend import CBackend
    from tools.bench.benchmark_semantic_session import _emitted_bundle_sha256, compile_fresh_stable
    from crank_lang.support.compiler_profile import CompilerProfiler
    from crank_lang.backends.c.emitted_c import CEmissionSession

    work = Path(config["work_dir"])
    entry = prepare(work / "workload")
    profile = config["mode"] == "profile"
    arm = config["arm"]
    if arm == "module":
        from tools.bench.module_edit import ModuleEditSession
        session = ModuleEditSession()
        emit = session.emit
    else:
        session = CEmissionSession(reuse_unchanged_bundle=ARMS[arm])

        def emit(entry):
            return session.emit(entry, profile="hosted")
    samples = []

    def fresh():
        started = time.perf_counter_ns()
        ir = compile_fresh_stable(entry)
        backend = CBackend(ir, profile="hosted")
        source, manifest = backend.generate()
        duration = time.perf_counter_ns() - started
        digest = _emitted_bundle_sha256(source, manifest, backend.native_header,
                                        backend.native_modules, backend.native_entry)
        return duration, digest, ir

    def candidate(scenario):
        profiler = None
        if profile:
            profiler = CompilerProfiler(work / "profiles" / f"{scenario}.json")
            profiler.__enter__()
        try:
            started = time.perf_counter_ns()
            emission = emit(entry)
            duration = time.perf_counter_ns() - started
        finally:
            if profiler is not None:
                profiler.__exit__(None, None, None)
        digest = _emitted_bundle_sha256(emission.source, emission.manifest,
                                        emission.native_header, emission.native_modules,
                                        emission.native_entry)
        return duration, digest, emission, profiler

    try:
        for index, scenario in enumerate(SCENARIOS):
            mutate(work / "workload", scenario)
            sources = inventory(work / "workload")
            if (index + config["round"]) % 2:
                fresh_ns, expected, ir = fresh()
                session_ns, actual, emission, profiler = candidate(scenario)
            else:
                session_ns, actual, emission, profiler = candidate(scenario)
                fresh_ns, expected, ir = fresh()
            if actual != expected:
                raise ValueError(f"{arm}/{scenario}: emitted bundle differs from a fresh compile")
            if inventory(work / "workload") != sources:
                raise ValueError(f"{scenario}: source changed during measurement")
            sample = {"scenario": scenario, "fresh_ns": fresh_ns, "session_ns": session_ns,
                      "emitted_bundle_sha256": actual, "sources": sources,
                      "functions": len(ir.functions),
                      "c_bodies_reused": emission.body_hits,
                      "c_bodies_emitted": emission.eligible_bodies_emitted,
                      "bundle_reused": emission.bundle_reused}
            if arm == "module":
                sample["module_stats"] = {
                    name: session.stats[name] for name in ("fallback", "checked", "reused")}
            else:
                entries = session._functions._entries
                sample["function_entries"] = len(entries)
                # A bundle hit stages no functions. Its published graph still
                # describes the previous request and is excluded here.
                sample["rechecks_run"], sample["rechecks_skipped"] = (
                    (0, 0) if emission.bundle_reused else entries.work[:2])
                if profiler is not None:
                    sample["dependency_queries"] = (
                        None if emission.bundle_reused else asdict(session._functions.query_stats))
                    sample["eligibility"] = _eligibility(ir, entries)
            if profiler is not None:
                sample["phases"] = _phases(profiler, session_ns)
                sample["counters"] = dict(profiler.counters)
            samples.append(sample)
            del ir, emission
    finally:
        session.close()
    return {"format": FORMAT, "mode": config["mode"], "arm": config["arm"],
            "round": config["round"], "samples": samples}


def _launch(destination, arm, mode, round_index):
    work = destination / f"{arm}-{mode}-{round_index}"
    work.mkdir(parents=True)
    config = work / "config.json"
    config.write_text(json.dumps({"work_dir": str(work), "mode": mode, "arm": arm,
                                  "round": round_index, "result": str(work / "result.json")}))
    subprocess.run([sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/semantic_session.py"),
                    str(Path(__file__).resolve()), "--worker", str(config)],
                   cwd=ROOT, check=True)
    return json.loads((work / "result.json").read_text())


def run(destination, *, rounds=3):
    destination = Path(destination).resolve()
    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"Output directory must be absent or empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    status = subprocess.run(["git", "status", "--porcelain=v1"], cwd=ROOT,
                            capture_output=True, text=True).stdout
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True).stdout.strip()
    # Reverse the arm order on alternating rounds.
    workers = {arm: [] for arm in MEASUREMENT_ARMS}
    for index in range(rounds):
        for arm in (MEASUREMENT_ARMS if index % 2 == 0 else reversed(MEASUREMENT_ARMS)):
            workers[arm].append(_launch(destination, arm, "measure", index))
    summary = {}
    for arm in MEASUREMENT_ARMS:
        profiled_worker = _launch(destination, arm, "profile", 0)
        rows = summary[arm] = {}
        for index, scenario in enumerate(SCENARIOS):
            timed = [record["samples"][index] for record in workers[arm]]
            fresh = [sample["fresh_ns"] for sample in timed]
            session = [sample["session_ns"] for sample in timed]
            profiled = profiled_worker["samples"][index]
            rows[scenario] = {
                "fresh_ns": fresh, "session_ns": session,
                "fresh_median_ns": statistics.median(fresh) if fresh else None,
                "session_median_ns": statistics.median(session) if session else None,
                "pair_ratios": [s / f for s, f in zip(session, fresh)],
                **{name: profiled[name] for name in (
                    "functions", "c_bodies_reused", "c_bodies_emitted",
                    "bundle_reused", "phases", "counters")}}
            if arm == "module":
                rows[scenario]["module_stats"] = profiled["module_stats"]
                rows[scenario]["module_stats_by_round"] = [sample["module_stats"] for sample in timed]
            else:
                rows[scenario].update({name: profiled[name] for name in (
                    "function_entries", "rechecks_run", "rechecks_skipped",
                    "eligibility", "dependency_queries")})
    report = {"format": FORMAT, "revision": revision, "git_status": status,
              "workload_sha256": WORKLOAD_SHA256, "rounds": rounds,
              "workload": {"files": len(inventory(WORKLOAD)),
                           "lines": sum(path.read_text().count("\n")
                                        for path in WORKLOAD.rglob("*.crk"))},
              "summary": summary}
    (destination / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    (destination / "report.md").write_text(render(report))
    return report


def _ms(value):
    return "n/a" if value is None else f"{value / 1e6:.1f}"


def render(report):
    workload = report["workload"]
    lines = ["# Edit-reuse measurement", "",
             f"Revision `{report['revision']}`"
             f"{' (dirty checkout)' if report['git_status'] else ''}; workload "
             f"`{report['workload_sha256'][:12]}`, {workload['files']} files, "
             f"{workload['lines']} lines; {report['rounds']} paired rounds.",
             "Compile plus C emission in a warmed process; every emitted bundle "
             "matched a fresh compile.", ""]
    for arm, scenarios in report["summary"].items():
        lines += [f"## Arm `{arm}`", ""]
        if arm == "module":
            lines += ["| Scenario | Fresh ms | Module ms | Module / fresh pairs | Functions | "
                      "Modules checked / reused | Fallback |",
                      "| --- | ---: | ---: | --- | ---: | ---: | --- |"]
            for scenario, row in scenarios.items():
                ratios = ", ".join(f"{ratio:.2f}" for ratio in row["pair_ratios"])
                stats = row["module_stats"]
                lines.append(
                    f"| {scenario} | {_ms(row['fresh_median_ns'])} | "
                    f"{_ms(row['session_median_ns'])} | {ratios} | {row['functions']} | "
                    f"{stats['checked']} / {stats['reused']} | {stats['fallback'] or '—'} |")
        else:
            lines += ["| Scenario | Fresh ms | Session ms | Session / fresh pairs | Functions | "
                      "Entries | C bodies reused / emitted | Rechecks run / skipped | "
                      "Bundle reused |",
                      "| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | --- |"]
            for scenario, row in scenarios.items():
                ratios = ", ".join(f"{ratio:.2f}" for ratio in row["pair_ratios"])
                lines.append(
                    f"| {scenario} | {_ms(row['fresh_median_ns'])} | "
                    f"{_ms(row['session_median_ns'])} | {ratios} | {row['functions']} | "
                    f"{row['function_entries']} | {row['c_bodies_reused']} / "
                    f"{row['c_bodies_emitted']} | {row['rechecks_run']} / "
                    f"{row['rechecks_skipped']} | {'yes' if row['bundle_reused'] else 'no'} |")
            lines += ["", "### Checked dependencies", "",
                      "A dash means a whole-bundle hit bypassed the graph.", "",
                      "| Scenario | Demanded | Local facts unchanged / changed | Dirty | Summaries reused / built |",
                      "| --- | ---: | ---: | ---: | ---: |"]
            for scenario, row in scenarios.items():
                queries = row["dependency_queries"]
                if queries is None:
                    lines.append(f"| {scenario} | - | - | - | - |")
                else:
                    lines.append(f"| {scenario} | {queries['demanded']} | "
                                 f"{queries['unchanged']} / {queries['changed']} | "
                                 f"{queries['dirty']} | "
                                 f"{queries['summaries_reused']} / {queries['summaries_built']} |")
        names = []
        for row in scenarios.values():
            names += [name for name in row["phases"] if name not in names]
        lines += ["", f"### `{arm}` phase time, exclusive ms (one profiled worker)", "",
                  "| Phase | " + " | ".join(scenarios) + " |",
                  "| --- | " + " | ".join("---:" for _ in scenarios) + " |"]
        for name in names:
            cells = [(_ms(row["phases"][name]["exclusive_ns"]) if name in row["phases"] else "")
                     for row in scenarios.values()]
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
        lines.append("")
    eligibility = report["summary"]["session"]["unchanged"]["eligibility"]
    lines += ["## Function reuse eligibility (unchanged request)", "",
              "| First rule that excludes the function | Functions |", "| --- | ---: |",
              *[f"| {gate} | {count} |" for gate, count in eligibility.items()], ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker is not None:
        config = json.loads(args.worker.read_text())
        Path(config["result"]).write_text(json.dumps(run_worker(config), indent=2) + "\n")
        return
    if args.output_dir is None or not 0 <= args.rounds <= 9:
        parser.error("--output-dir is required and --rounds must be between 0 and 9")
    print(render(run(args.output_dir, rounds=args.rounds)))


if __name__ == "__main__":
    main()
