"""Profile semantic-session requests through the strict source bootstrap.

This is phase evidence, not a timing benchmark. Fresh references are compiled
outside each CompilerProfiler recorder and candidate requests are profiled one
at a time on the same generated source paths.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import subprocess

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_scalability as scaling
from tools.bench.benchmark_semantic_session import canonical_ir_sha256

from crank_lang.incremental import semantic_session
from crank_lang.tooling.compiler_profile import CompilerProfiler
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = tuple(scaling.EDIT_SCENARIOS)
FORMAT = "unified.semantic-session-profile.v1"


def _pins():
    result = scaling.pins()
    result["sources"][Path(__file__).name] = scaling.sha256(Path(__file__).read_bytes())
    return result


def _cache(session):
    return {"hits": session.hits, "misses": session.misses, "size": session.size}


def _git_status():
    return subprocess.run(["git", "status", "--porcelain=v1"], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout


def _expected_cache(index):
    return (
        ({"hits": 0, "misses": 0, "size": 0}, {"hits": 0, "misses": 1, "size": 1}),
        ({"hits": 0, "misses": 1, "size": 1}, {"hits": 1, "misses": 1, "size": 1}),
        ({"hits": 1, "misses": 1, "size": 1}, {"hits": 1, "misses": 2, "size": 1}),
        ({"hits": 1, "misses": 2, "size": 1}, {"hits": 1, "misses": 3, "size": 1}),
    )[index]


def _fresh(entry):
    _, checker, diagnostics, _ = compile_path(entry)
    if diagnostics:
        diagnostic = diagnostics[0]
        raise Fault(diagnostic.code, diagnostic.message, diagnostic.token, diagnostic.hint)
    return lower(checker)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def run(output_dir, *, name="small", lines=None, modules=None):
    if not semantic_session._BOOTSTRAPPED or semantic_session._RUNTIME is None:
        raise semantic_session.CompilerDrift("Profile driver requires strict source bootstrap")
    semantic_session._RUNTIME.validate()
    status_before = _git_status()
    destination = Path(output_dir).resolve()
    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"Profile output must be absent or empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    profile_dir = destination / "profiles"
    receipt_dir = destination / "receipts"
    profile_dir.mkdir()
    receipt_dir.mkdir()
    before_pins = _pins()
    runtime = semantic_session._RUNTIME
    runtime.validate()
    compiler = asdict(runtime.identity)
    work = destination / "work"
    workload = scaling.generate_workload(work, name, lines=lines, modules=modules)
    # Profile the fresh-discovery path; verified reuse skips discovery.
    session = semantic_session.SemanticSession(max_entries=1, reuse_verified_discovery=False)
    receipts = []
    try:
        for index, scenario in enumerate(SCENARIOS):
            scaling.mutate(work, scenario)
            sources = scaling.inventory(work / "bench")
            runtime.validate()
            fresh = _fresh(workload.source)
            fresh_hash = canonical_ir_sha256(fresh)
            del fresh
            profile_path = profile_dir / f"{scenario}.json"
            before_cache = _cache(session)
            with CompilerProfiler(profile_path):
                from crank_lang.tooling.compiler_profile import phase
                with phase("semantic session request"):
                    candidate = session.compile(workload.source)
            runtime.validate()
            candidate_hash = canonical_ir_sha256(candidate)
            del candidate
            after_cache = _cache(session)
            expected_before, expected_after = _expected_cache(index)
            if before_cache != expected_before or after_cache != expected_after:
                raise ValueError(f"{scenario}: unexpected cache transition")
            profile = json.loads(profile_path.read_text())
            if profile.get("status") != "complete" or profile.get("exit_code") != 0:
                raise ValueError(f"{scenario}: incomplete compiler profile")
            if candidate_hash != fresh_hash:
                raise ValueError(f"{scenario}: candidate IR differs from fresh reference")
            if scaling.inventory(work / "bench") != sources:
                raise ValueError(f"{scenario}: source changed during profile")
            pins_after = _pins()
            if pins_after != before_pins:
                raise semantic_session.CompilerDrift("Source/compiler pins changed during profile")
            receipts.append({
                "format": FORMAT,
                "scenario": scenario,
                "work_dir": str(work),
                "source_inventory": sources,
                "fresh_ir_sha256": fresh_hash,
                "candidate_ir_sha256": candidate_hash,
                "cache_before": before_cache,
                "cache_after": after_cache,
                "compiler": compiler,
                "pins_before": before_pins,
                "pins_after": pins_after,
                "profile": str(profile_path),
                "profile_sha256": scaling.sha256(profile_path.read_bytes()),
                "git_status": status_before,
            })
            _write(receipt_dir / f"{scenario}.json", receipts[-1])
        runtime.validate()
        after_pins = _pins()
        if after_pins != before_pins:
            raise semantic_session.CompilerDrift("Source/compiler pins changed during profiling")
        status_after = _git_status()
        if status_after != status_before:
            raise semantic_session.CompilerDrift("Git worktree changed during profiling")
        workload_record = {"name": workload.name, "requested_lines": workload.requested_lines,
                           "actual_lines": workload.lines, "modules": workload.modules,
                           "source": str(workload.source)}
        result = {"format": FORMAT, "phase": "profile", "workload": workload_record,
                  "compiler": compiler, "pins": before_pins, "receipts": receipts,
                  "git_status_before": status_before, "git_status_after": status_after}
        _write(destination / "profile.json", result)
        return result
    finally:
        session.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--name", choices=tuple(scaling.SIZES), default="small")
    parser.add_argument("--lines", type=int)
    parser.add_argument("--modules", type=int)
    args = parser.parse_args(argv)
    run(args.output_dir, name=args.name, lines=args.lines, modules=args.modules)


if __name__ == "__main__":
    main()
