"""Capture bounded, per-scenario cProfile evidence for emitted-C sessions.

This diagnostic is separate from emitted-C timing benchmarks: cProfile adds
substantial overhead, and its reports are for attribution rather than speed
comparisons. It checks each result against a fresh stable compile and bundle.
With --module the C reference stays the same and program_join.verify checks the joined IR.
Run through ``python -I -S semantic_session.py profile_emitted_c_session.py``.
"""
from __future__ import annotations

import argparse
import cProfile
from dataclasses import asdict
import json
from pathlib import Path
import pstats
import subprocess

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_scalability as scaling
from tools.bench.benchmark_semantic_session import (
    _emitted_bundle_sha256, canonical_ir_sha256, compile_fresh_stable,
)
from crank_lang.incremental import semantic_session

ROOT = Path(__file__).resolve().parents[2]
FORMAT = "unified.emitted-c-session-profile.v1"
SCENARIOS = ("cold", "unchanged", "leaf-body")
MAX_FUNCTIONS = 60


def _git_status():
    return subprocess.run(["git", "status", "--porcelain=v1"], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout


def _pins():
    result = scaling.pins()
    result["sources"][Path(__file__).name] = scaling.sha256(Path(__file__).read_bytes())
    return result


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _profile_rows(profile):
    stats = pstats.Stats(profile).stats
    rows = []
    for (filename, line, name), (primitive, calls, total, cumulative, _) in stats.items():
        rows.append({"function": f"{filename}:{line}({name})", "calls": calls,
                     "primitive_calls": primitive, "total_seconds": total,
                     "cumulative_seconds": cumulative})
    rows.sort(key=lambda row: (-row["cumulative_seconds"], row["function"]))
    return rows[:MAX_FUNCTIONS]


def run(output_dir, *, lines=10_000, modules=40, module=False):
    if not semantic_session._BOOTSTRAPPED or semantic_session._RUNTIME is None:
        raise semantic_session.CompilerDrift("Profile driver requires strict source bootstrap")
    runtime = semantic_session._RUNTIME
    runtime.validate()
    status_before = _git_status()
    destination = Path(output_dir).resolve()
    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"Profile output must be absent or empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    profile_dir = destination / "profiles"
    profile_dir.mkdir()
    pins_before = _pins()
    compiler = asdict(runtime.identity)
    work = destination / "work"
    workload = scaling.generate_workload(work, "hosted-10k", lines=lines, modules=modules)
    schema = "crank.module-emitted-c-profile.v1" if module else FORMAT
    session = None
    receipts = []
    try:
        if module:
            from tools.bench.module_edit import ModuleEditSession
            session = ModuleEditSession()
            profiled_call = "ModuleEditSession.compile"
        else:
            from crank_lang.backends.c.emitted_c import CEmissionSession
            session = CEmissionSession()
            profiled_call = "CEmissionSession.compile"
        for scenario in SCENARIOS:
            scaling.mutate(work, scenario)
            sources = scaling.inventory(work / "bench")
            runtime.validate()
            reference = compile_fresh_stable(workload.source)
            reference_ir = canonical_ir_sha256(reference)
            from crank_lang.backends.c.backend import CBackend
            reference_backend = CBackend(reference, profile="hosted")
            ref_source, ref_manifest = reference_backend.generate()
            reference_bundle = _emitted_bundle_sha256(
                ref_source, ref_manifest, reference_backend.native_header,
                reference_backend.native_modules, reference_backend.native_entry)
            del reference, reference_backend, ref_source, ref_manifest

            profiler = cProfile.Profile()
            candidate = profiler.runcall(session.compile, workload.source, profile="hosted")
            runtime.validate()
            candidate_ir = canonical_ir_sha256(candidate.ir)
            candidate_bundle = _emitted_bundle_sha256(
                candidate.source, candidate.manifest, candidate.native_header,
                candidate.native_modules, candidate.native_entry)
            verification = {}
            counters = {"body_hits": candidate.body_hits,
                        "eligible_bodies_emitted": candidate.eligible_bodies_emitted}
            if module:
                counters.update(session.stats)
                if counters["fallback"] is not None:
                    raise ValueError(f"{scenario}: module profiling fell back: {counters['fallback']}")
                session.verify_ir(candidate.ir)
                if candidate_bundle != reference_bundle:
                    raise ValueError(f"{scenario}: emitted C differs from fresh compile")
                verification = {
                    "ir_verification": "program_join.verify",
                    "reference_ir_sha256": reference_ir,
                    "reference_emitted_bundle_sha256": reference_bundle,
                }
            else:
                if candidate_ir != reference_ir or candidate_bundle != reference_bundle:
                    raise ValueError(f"{scenario}: emitted C or complete IR differs from fresh compile")
            if scaling.inventory(work / "bench") != sources:
                raise ValueError(f"{scenario}: source changed during profile")
            profile_path = profile_dir / f"{scenario}.json"
            _write(profile_path, {
                "format": schema, "scenario": scenario,
                "profiled_call": profiled_call,
                "cprofile_is_timing_benchmark": False,
                "counters": {**counters, "functions": len(candidate.ir.functions)},
                "ir_sha256": candidate_ir, "emitted_bundle_sha256": candidate_bundle,
                "functions_by_cumulative_time": _profile_rows(profiler),
                **verification,
            })
            receipts.append({"scenario": scenario, "profile": str(profile_path),
                             "profile_sha256": scaling.sha256(profile_path.read_bytes()),
                             "sources": sources, "ir_sha256": candidate_ir,
                             "emitted_bundle_sha256": candidate_bundle,
                             **counters, **verification})
            del candidate

        runtime.validate()
        pins_after = _pins()
        status_after = _git_status()
        if pins_after != pins_before or status_after != status_before:
            raise semantic_session.CompilerDrift("Compiler or checkout changed during profiling")
        report = {"format": schema, "phase": "profile",
                  "workload": {"name": workload.name, "requested_lines": workload.requested_lines,
                               "actual_lines": workload.lines, "modules": workload.modules},
                  "compiler": compiler, "pins_before": pins_before,
                  "pins_after": pins_after, "receipts": receipts,
                  "git_status_before": status_before, "git_status_after": status_after}
        _write(destination / "profile.json", report)
        return report
    finally:
        if session is not None:
            session.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--lines", type=int, default=10_000)
    parser.add_argument("--modules", type=int, default=40)
    parser.add_argument("--module", action="store_true", help="profile the module edit session")
    args = parser.parse_args(argv)
    if not 1 <= args.lines <= 10_000 or not 1 <= args.modules <= 40:
        parser.error("profile bounds are lines <= 10,000 and modules <= 40")
    run(args.output_dir, lines=args.lines, modules=args.modules, module=args.module)


if __name__ == "__main__":
    main()
