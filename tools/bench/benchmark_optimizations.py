"""Paired native LTO and Direct Wasm optimization checks and measurements."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import random
import shutil
import sys
import tarfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_config_arena as arena

ROOT = Path(__file__).resolve().parents[2]
BASELINE = "fddf64a"
SEED = arena.SEED
MODES = ("none", "thin", "full")
VARIANTS = tuple("native-" + mode for mode in MODES) + ("direct-baseline", "direct-candidate")


def git(*args):
    return arena.command(["git", *args]).stdout.decode()


def current_sources():
    paths = git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0")
    return {path: arena.sha((ROOT / path).read_bytes()) for path in sorted(set(paths))
            if path and (ROOT / path).is_file()}


def state():
    return {"head": git("rev-parse", "HEAD").strip(), "dirty": git("status", "--porcelain"),
            "sources": current_sources()}


def pins(directory):
    # Snapshot keys must match git paths and the workload prefixes on every host.
    return {path.relative_to(directory).as_posix(): arena.sha(path.read_bytes())
            for path in sorted(directory.rglob("*")) if path.is_file()
            and "__pycache__" not in path.parts}


def prepare_snapshots(dest, before, baseline_ref=BASELINE):
    snapshots = dest / "snapshots"
    snapshots.mkdir()
    baseline = git("rev-parse", "--verify", baseline_ref + "^{commit}").strip()
    archive = snapshots / "baseline.tar"
    arena.command(["git", "archive", "--format=tar", "--output", str(archive), baseline])
    baseline_dir = snapshots / "baseline"
    baseline_dir.mkdir()
    with tarfile.open(archive) as stream:
        stream.extractall(baseline_dir, filter="data")
    candidate_dir = snapshots / "candidate"
    candidate_dir.mkdir()
    for path in before["sources"]:
        target = candidate_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, target)
    records = {"baseline": {"commit": baseline, "archive_sha256": arena.sha(archive.read_bytes()),
                             "sources": pins(baseline_dir)},
               "candidate": {"commit": before["head"], "dirty": before["dirty"],
                             "sources": pins(candidate_dir)}}
    # The compiler/flags vary; the source-language workload and all its library
    # dependencies must remain identical across the Direct comparison.
    workload = ["examples/config-arena-report.crk", *records["baseline"]["sources"],
                *records["candidate"]["sources"]]
    workload = sorted({path for path in workload if path == "examples/config-arena-report.crk"
                       or path.startswith("core/") and path.endswith(".crk")})
    for path in workload:
        if records["baseline"]["sources"].get(path) != records["candidate"]["sources"].get(path):
            raise AssertionError("Baseline/candidate language workload differs: " + path)
    records["unchanged_workload"] = workload
    if state() != before:
        raise AssertionError("Source snapshot changed while preparing archives")
    return records


def discover_tools():
    result = {name: shutil.which(name) for name in ("clang", "ld.lld", "node")}
    if not all(result.values()):
        raise RuntimeError("Required tools: clang, ld.lld, node")
    return {**result, "python": sys.executable}


def tool_pins(tools):
    return {name: {"invocation": str(Path(path).absolute()), "path": str(Path(path).resolve()),
                   "sha256": arena.sha(Path(path).resolve().read_bytes()),
                   "version": arena.command([path, "--version"]).stdout.decode().strip()}
            for name, path in tools.items()}


def layout(dest, variant):
    return dest / "build" / variant, "direct-wasm" if variant.startswith("direct-") else "unified-native"


def build_commands(dest, candidate_fuse_try_push=False):
    result = {}
    for variant in VARIANTS:
        snapshot = "baseline" if variant == "direct-baseline" else "candidate"
        source = dest / "snapshots" / snapshot
        parent, engine = layout(dest, variant)
        command = [sys.executable, str(source / "crank"), "build",
                   str(source / "examples/config-arena-report.crk"), "-o", str(parent / engine)]
        command += (["--target", "wasm", "--wasm-backend", "direct"] if variant.startswith("direct-")
                    else ["--target", "native", "--release", "--native-artifact", "exe",
                          "--native-lto", variant.removeprefix("native-")])
        if variant == "direct-candidate" and candidate_fuse_try_push:
            command.append("--wasm-fuse-try-push")
        result[variant] = command
    return result


def inventory(dest):
    result = {}
    for variant in VARIANTS:
        parent, engine = layout(dest, variant)
        artifact = arena.artifact(parent, engine)
        result[variant] = {"bytes": artifact.stat().st_size, "sha256": arena.sha(artifact.read_bytes()),
                           "manifest_sha256": arena.sha((artifact.parent / "module.json").read_bytes())}
        if variant.startswith("direct-"):
            result[variant]["memory"] = arena.memory_limits(artifact.read_bytes())
    return result


def cache_records(dest):
    return {variant: arena.native_build_cache(layout(dest, variant)[0])
            for variant in VARIANTS if variant.startswith("native-")}


def prepare_rss(dest):
    prepared = arena.prepare_collector()
    directory = dest / "rss-collector"
    directory.mkdir(parents=True, exist_ok=True)
    binary, source = directory / "rss-supervisor", directory / "benchmark_rss.c"
    shutil.copy2(prepared["binary"], binary)
    shutil.copy2(prepared["source"], source)
    record = {**prepared, "build_binary": prepared["binary"], "build_source": prepared["source"],
              "binary": str(binary), "source": str(source)}
    check_rss_collector(record)
    return record


def check_rss_collector(record):
    for path, digest in ((record["binary"], record["binary_sha256"]),
                         (record["source"], record["source_sha256"]),
                         (record["build_binary"], record["binary_sha256"])):
        if arena.sha(Path(path).read_bytes()) != digest:
            raise AssertionError("RSS collector changed")


def rss_observations(dest, tools):
    wire, expected = arena.workloads()["large"]
    result = {}
    for variant in VARIANTS:
        parent, engine = layout(dest, variant)
        result[variant] = arena.collect_peak_rss(parent, engine, tools, wire, expected)
    return result


def preflight(dest, tools):
    """Use the shared 223-case oracle; no performance clock is consulted."""
    cases = arena.verification_cases()
    if len(cases) != 223:
        raise AssertionError("The controlled corpus must retain all 223 oracle cases")
    counts = {}
    for variant in VARIANTS:
        parent, engine = layout(dest, variant)
        for wire, expected in cases.items():
            arena.verify_case(parent, engine, tools, wire, expected)
        extra = 0
        if variant.startswith("direct-"):
            for wire, expected in arena.workloads().values():
                arena.verify_case(parent, engine, tools, wire, expected, 3)
                extra += 4
        counts[variant] = {"oracle_cases": len(cases), "checked_warmup_calls": extra}
    return counts


def jobs(rng):
    groups = [(size, mode) for size in arena.workloads() for mode in ("process", "first", "fourth")]
    rng.shuffle(groups)
    result = []
    for size, mode in groups:
        pair = list(VARIANTS[:3] if mode == "process" else VARIANTS[3:])
        rng.shuffle(pair)
        result.extend((size, mode, variant) for variant in pair)
    return result


def assert_unchanged(dest, before, snapshots, artifacts, tools, pinned_tools, fingerprint=None):
    if state() != before or inventory(dest) != artifacts or tool_pins(tools) != pinned_tools:
        raise AssertionError("Source, dirty state, tool or artifact drift")
    if fingerprint is not None and arena.verification_fingerprint() != fingerprint:
        raise AssertionError("Oracle corpus drift")
    for name in ("baseline", "candidate"):
        if pins(dest / "snapshots" / name) != snapshots[name]["sources"]:
            raise AssertionError("Archived source drift: " + name)
    if arena.sha((dest / "snapshots/baseline.tar").read_bytes()) != snapshots["baseline"]["archive_sha256"]:
        raise AssertionError("Baseline archive drift")


def paired_summary(samples, baseline, candidate, metric=None):
    groups = {baseline: {}, candidate: {}}
    for sample in samples:
        variant = sample["variant"]
        if variant not in groups:
            continue
        key = (sample["round"], sample.get("input"), sample.get("mode"))
        if key in groups[variant]:
            raise AssertionError("Duplicate paired sample")
        groups[variant][key] = sample["ms"] if metric is None else sample["metrics"][metric]
    base, changed = groups[baseline], groups[candidate]
    if not base or base.keys() != changed.keys():
        raise AssertionError("Missing same-round paired samples")
    deltas = [changed[key] - value for key, value in base.items()]
    zeros = sum(value == 0 for value in base.values())
    ratios = [changed[key] / value for key, value in base.items()] if not zeros else None
    return {"pairs": len(base), "delta_ms": arena.stats(deltas),
            "ratio": arena.stats(ratios) if ratios is not None else None, "zero_baselines": zeros}


def comparison_summaries(report):
    comparisons = [("native-none", "native-thin"), ("native-none", "native-full"),
                   ("direct-baseline", "direct-candidate")]
    result = [{"metric": "build_ms", "input": None, "mode": "build", "baseline": base,
               "candidate": candidate, **paired_summary(report["build_samples"], base, candidate)}
              for base, candidate in comparisons]
    for size in report["workloads"]:
        for mode in ("process", "first", "fourth"):
            samples = [sample for sample in report["samples"] if (sample["input"], sample["mode"]) == (size, mode)]
            metric = "process_ms" if mode == "process" else "guest_ms"
            for base, candidate in (comparisons[:2] if mode == "process" else comparisons[2:]):
                result.append({"metric": metric, "input": size, "mode": mode, "baseline": base,
                               "candidate": candidate, **paired_summary(samples, base, candidate, metric)})
    return result


def interval(summary):
    return f'{summary["median"]:.3f} [{summary["min"]:.3f}–{summary["max"]:.3f}]'


def render(report):
    lines = ["# Controlled optimization comparison", "",
             "Native modes share one source snapshot; Direct compares an archived baseline with the candidate.",
             "Native process time includes startup and pipe I/O. Wasm first/fourth guest time excludes module compile/instantiate; these are separate metrics.", "",
             "| Variant | Bytes | Warm build invocation ms, median [min–max] |", "| --- | ---: | ---: |"]
    for variant, artifact in report["artifacts"].items():
        values = [sample["ms"] for sample in report["build_samples"] if sample["variant"] == variant]
        lines.append(f'| {variant} | {artifact["bytes"]} | {interval(arena.stats(values))} |')
    lines += ["", "| Input | Mode | Variant | ms, median [min–max] |", "| --- | --- | --- | ---: |"]
    for size in report["workloads"]:
        for mode in ("process", "first", "fourth"):
            for variant in (VARIANTS[:3] if mode == "process" else VARIANTS[3:]):
                metric = "process_ms" if mode == "process" else "guest_ms"
                values = [sample["metrics"][metric] for sample in report["samples"]
                          if (sample["input"], sample["mode"], sample["variant"]) == (size, mode, variant)]
                lines.append(f'| {size} | {mode} | {variant} | {interval(arena.stats(values))} |')
    lines += ["", "Same-round differences use candidate minus baseline; time ratios use candidate / baseline. Positive differences and ratios above 1 mean more elapsed time. Ranges are observed min–max, not confidence intervals.",
              "", "| Input | Mode | Candidate versus baseline | Pairs | Delta ms, median [min–max] | Time ratio, median [min–max] |",
              "| --- | --- | --- | ---: | ---: | ---: |"]
    summaries = report["paired_summaries"] if "paired_summaries" in report else comparison_summaries(report)
    for summary in summaries:
        ratio = interval(summary["ratio"]) if summary["ratio"] is not None else "undefined (zero baseline)"
        lines.append(f'| {summary["input"] or "—"} | {summary["mode"]} | {summary["candidate"]} / {summary["baseline"]} | {summary["pairs"]} | {interval(summary["delta_ms"])} | {ratio} |')
    lines += ["", "| Variant | Large-input whole-process peak RSS (Linux KiB) |", "| --- | ---: |"]
    for variant, value in report["rss_kib"].items():
        lines.append(f"| {variant} | {value} |")
    lines += ["", "Warm unmanaged caches; seeded paired rounds, not cold compilation or confidence intervals.",
              "Build invocation includes source checking/emission, object reuse and relinking. LTO mode can change both runtime code and link cost.",
              "Native stdin uses a pipe; exact output/status are checked, but native consumed bytes are not observed. Wasm consumed bytes and every warmup result are checked.",
              "Direct differences include compiler changes between the pinned commits; they are not an isolated single-pass causal estimate.",
              "RSS is one separate checked large-input first-call/process observation using Linux wait4 of the exact target child. It includes Node/GC overhead, is outside timing samples and is not live parser heap usage.",
              "No real ARM64 or universal speedup claim. Exact samples, commands, archives and hashes are in raw.json.", ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("verify", "measure"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--baseline", default=BASELINE, help="Direct compiler baseline Git revision")
    parser.add_argument("--candidate-fuse-try-push", action="store_true", help="enable experimental fusion only in Direct candidate")
    args = parser.parse_args(argv)
    started_utc = datetime.now(timezone.utc).isoformat()
    if args.samples < 3:
        parser.error("--samples must be at least 3")
    dest = args.output_dir.resolve()
    before = state()
    if args.phase == "measure" and before["dirty"]:
        parser.error("measurement requires a clean committed source snapshot")
    if args.phase == "measure" and (not sys.platform.startswith("linux") or not hasattr(arena.os, "wait4")):
        parser.error("measurement requires Linux wait4 child peak RSS collection")
    tools = discover_tools()
    pinned_tools = tool_pins(tools)
    verification = dest / "verification.json"
    if args.phase == "verify":
        if (dest / "snapshots").exists():
            parser.error("choose a fresh verification output directory")
        dest.mkdir(parents=True, exist_ok=True)
        snapshots = prepare_snapshots(dest, before, args.baseline)
    else:
        if not verification.exists() or any((dest / name).exists() for name in ("raw.json", "report.md")):
            parser.error("measure requires a matching verify run and no existing raw.json")
        prior = json.loads(verification.read_text())
        snapshots = prior["snapshots"]
        if bool(prior.get("candidate_fuse_try_push", False)) != args.candidate_fuse_try_push:
            parser.error("candidate optimization differs from verification")
        if git("rev-parse", "--verify", args.baseline + "^{commit}").strip() != snapshots["baseline"]["commit"]:
            parser.error("baseline differs from verification; use the same --baseline")
        if prior["source_state"] != before or prior["tools"] != pinned_tools:
            parser.error("verification source/tool pins differ; verify in a fresh directory")
        assert_unchanged(dest, before, snapshots, prior["artifacts"], tools, pinned_tools)
    fingerprint = arena.verification_fingerprint()
    if args.phase == "measure" and fingerprint != prior["oracle_fingerprint"]:
        parser.error("verification oracle corpus differs")
    rss_collector = None
    if args.phase == "measure":
        try:
            rss_collector = prepare_rss(dest)
        except Exception as error:
            parser.error(f"Linux child RSS collection is unavailable: {error}")
    commands = build_commands(dest, args.candidate_fuse_try_push)
    for command in commands.values():
        arena.command(command)
    artifacts = inventory(dest)
    if args.phase == "measure" and artifacts != prior["artifacts"]:
        raise AssertionError("Initial rebuild differs from verified artifacts")
    checked = preflight(dest, tools)
    report = {"format": "unified.optimization-comparison.v1", "phase": args.phase,
              "started_utc": started_utc, "source_state": before,
              "candidate_fuse_try_push": args.candidate_fuse_try_push,
              "snapshots": snapshots, "tools": pinned_tools, "commands": commands,
              "artifacts": artifacts, "preflight": checked, "seed": SEED, "rounds": args.samples,
              "platform": platform.platform(), "machine": platform.machine(), "python": sys.version,
              "oracle_fingerprint": fingerprint,
              "initial_native_cache": cache_records(dest), "node_flags": arena.NODE_FLAGS,
              "stdin_transport": "pipe", "native_consumed_bytes": "not observed",
              "workloads": {name: {"bytes": len(wire), "sha256": arena.sha(wire),
                                     "expected_status": expected[0], "expected_stdout_hex": expected[1].hex()}
                            for name, (wire, expected) in arena.workloads().items()}}
    if args.phase == "measure":
        report.update(build_samples=[], samples=[], native_cache=[])
        rng = random.Random(SEED)
        for round_id in range(args.samples):
            order = list(VARIANTS)
            rng.shuffle(order)
            for variant in order:
                start = time.perf_counter_ns()
                arena.command(commands[variant])
                elapsed = (time.perf_counter_ns() - start) / 1e6
                report["build_samples"].append({"round": round_id, "variant": variant, "ms": elapsed})
                if variant.startswith("native-"):
                    report["native_cache"].append({"round": round_id, "variant": variant,
                                                   **arena.native_build_cache(layout(dest, variant)[0])})
            if inventory(dest) != artifacts:
                raise AssertionError("Artifacts changed during repeated builds")
            for size, mode, variant in jobs(rng):
                wire, expected = arena.workloads()[size]
                parent, engine = layout(dest, variant)
                metrics = arena.execute(parent, engine, tools, wire, expected, 3 if mode == "fourth" else 0)
                report["samples"].append({"round": round_id, "input": size, "mode": mode,
                                          "variant": variant, "metrics": metrics})
            assert_unchanged(dest, before, snapshots, artifacts, tools, pinned_tools, fingerprint)
        report["rss_kib"] = rss_observations(dest, tools)
        check_rss_collector(rss_collector)
        report["rss_method"] = {"method": arena.RSS_METHOD, "collector_build": rss_collector,
                                "unit": "KiB", "input": "large", "observations_per_variant": 1,
                                "invocation": "one native process or Wasm first-call process/instance",
                                "scope": "whole target process, including Node runtime; not live parser heap",
                                "separate_from_timed_samples": True}
        report["paired_summaries"] = comparison_summaries(report)
    assert_unchanged(dest, before, snapshots, artifacts, tools, pinned_tools, fingerprint)
    report["post_hashes_verified"] = True
    (dest / ("raw.json" if args.phase == "measure" else "verification.json")).write_text(json.dumps(report, indent=2) + "\n")
    if args.phase == "measure":
        (dest / "report.md").write_text(render(report))
    print(args.phase + ": all five variants passed the complete oracle corpus")


if __name__ == "__main__":
    main()
