#!/usr/bin/env python3
"""Compare pinned Wasm compiler snapshots on the freestanding checksum."""

import argparse
import hashlib
import io
import json
import platform
import random
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_freestanding as prior
from crank_lang.backends.shared.resource_profile import _sections
from crank_lang.backends.direct_wasm.wasm_binary import uleb


ROOT = prior.ROOT
WORKLOAD = prior.UNI.relative_to(ROOT)
BASELINE = "78d6b11c60c1f38c409fb6e81f8dd7e42197289e"
ARCHIVED_RAW = ROOT / "benchmarks/freestanding/results/ad7a5b1/raw.json"
ARCHIVED_RAW_SHA256 = "aab984d3fd96ceeec2cf93d3cc49780ad7625f0fa8afc9646f8f5e6e26b96d05"
ARCHIVED_CLANG_STANDARD_SHA256 = "4a7c1b67a3221a9dacc03288bb1cbc6a116d187d9ade946939dd23032a3fe88f"
VARIANTS = {
    "baseline-direct": ("baseline", "direct"),
    "candidate-direct": ("candidate", "direct"),
    "baseline-clang": ("baseline", "clang"),
    "candidate-clang": ("candidate", "clang"),
}
ROUNDS, CALLS, WARMUPS, SEED = 9, 32, 4, 1803


def snapshot(revision, directory):
    commit = prior.run(["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"])
    archive = subprocess.check_output(["git", "archive", "--format=tar", commit], cwd=ROOT, timeout=30)
    directory.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(directory, filter="data")
    return {
        "commit": commit,
        "git_archive_sha256": hashlib.sha256(archive).hexdigest(),
        "sources_sha256": {
            str(name): prior.sha256(directory / name) for name in (*prior.COMPILER_SOURCES, WORKLOAD)
        },
    }


def historical_anchor():
    if prior.sha256(ARCHIVED_RAW) != ARCHIVED_RAW_SHA256:
        raise RuntimeError("the archived ad7a5b1 benchmark metadata changed")
    raw = json.loads(ARCHIVED_RAW.read_text())
    artifacts = raw["verification"]["artifacts"]
    return {
        "git_head": raw["git_head"],
        "workload_sha256": raw["sources_sha256"][str(WORKLOAD)],
        "raw_sha256": ARCHIVED_RAW_SHA256,
        "direct_bytes": artifacts["unified-direct-wasm"]["bytes"],
        "direct_sha256": artifacts["unified-direct-wasm"]["sha256"],
        "clang_prior_full_sha256": artifacts["unified-clang-wasm"]["sha256"],
        "clang_standard_sha256": ARCHIVED_CLANG_STANDARD_SHA256,
    }


def module_fingerprint(path):
    binary = path.read_bytes()
    standard = b"\0asm\x01\0\0\0" + b"".join(
        bytes([kind]) + uleb(len(payload)) + payload for kind, payload in _sections(binary).items()
    )
    return {
        "bytes": len(binary),
        "sha256": hashlib.sha256(binary).hexdigest(),
        "standard_bytes": len(standard),
        "standard_sha256": hashlib.sha256(standard).hexdigest(),
    }


def build(variant, snapshots, output, *, measured=False):
    revision, backend = VARIANTS[variant]
    repo = snapshots / revision
    output.mkdir(parents=True)
    command = [sys.executable, str(repo / "crank"), "build", str(repo / WORKLOAD), "-o", str(output),
               "--profile", "freestanding", "--target", "wasm", "--wasm-backend", backend]
    if backend == "clang":
        command.append("--release")
    if measured:
        started = time.perf_counter_ns()
        prior.run(command)
        elapsed = time.perf_counter_ns() - started
    else:
        prior.run(command)
        elapsed = None

    artifact = output / "module.wasm"
    metadata = module_fingerprint(artifact)
    evidence = json.loads((output / "module.profile.json").read_text())
    proof = evidence["wasm"]
    if (evidence["profile"] != "freestanding" or evidence["wasm_backend"] != backend
            or proof["sha256"] != metadata["sha256"] or any(
                proof[key] for key in ("imports", "memory_grow", "allocator"))):
        raise RuntimeError(f"{variant}: missing matching freestanding profile evidence")
    metadata.update(command=command, profile=evidence)
    if elapsed is not None:
        metadata["build_ns"] = elapsed
    return artifact, metadata


def verify(snapshots, raw, output):
    vectors = prior.verification_vectors()
    variants = [name for name, (revision, _) in VARIANTS.items() if revision in raw["snapshots"]]
    results = {}
    for variant in variants:
        artifact, metadata = build(variant, snapshots, output / variant)
        verified = prior.execute(artifact, {"mode": "verify", "vectors": vectors})
        if verified != {"checked": len(vectors), "imports": []}:
            raise RuntimeError(f"{variant}: unexpected oracle verification {verified}")
        results[variant] = {**metadata, "verification": verified}
        print(f"{variant}: {verified['checked']} exact checksums", file=sys.stderr)

    anchor = raw["historical_anchor"]
    baseline = results["baseline-direct"]
    if (baseline["bytes"], baseline["sha256"]) != (anchor["direct_bytes"], anchor["direct_sha256"]):
        raise RuntimeError("baseline Direct Wasm differs from the archived ad7a5b1 binary")
    if results["baseline-clang"]["standard_sha256"] != anchor["clang_standard_sha256"]:
        raise RuntimeError("baseline Clang Wasm differs from the archived ad7a5b1 standard sections")
    if "candidate-clang" in results and results["candidate-clang"]["standard_sha256"] != anchor["clang_standard_sha256"]:
        raise RuntimeError("candidate Clang control changed standard Wasm sections")
    if "candidate-direct" in results and results["candidate-direct"]["standard_sha256"] == baseline["standard_sha256"]:
        raise RuntimeError("candidate Direct Wasm did not change this workload")
    return {"vectors": vectors, "artifacts": results}


def paired_round(snapshots, scratch, vectors, rng, verified):
    build_order, run_order = list(VARIANTS), list(VARIANTS)
    rng.shuffle(build_order)
    rng.shuffle(run_order)
    built = {name: build(name, snapshots, scratch / name, measured=True) for name in build_order}
    request = {"mode": "measure", "vector": vectors, "calls": CALLS, "warmups": WARMUPS}
    samples = {}
    for name in run_order:
        artifact, metadata = built[name]
        identity = "sha256" if name.endswith("-direct") else "standard_sha256"
        if metadata[identity] != verified[name][identity]:
            raise RuntimeError(f"{name}: measured artifact differs from its verified artifact")
        sample = prior.execute(artifact, request)
        prior.validate_sample(sample, request)
        samples[name] = {**metadata, **sample}
    return {"vector": vectors, "build_order": build_order, "run_order": run_order, "samples": samples}


def report(raw):
    versions = raw["versions"]
    snapshots = raw["snapshots"]
    artifacts = raw["verification"]["artifacts"]
    lines = [
        "# Literal-shift compiler comparison", "",
        f"Baseline `{snapshots['baseline']['commit'][:12]}`, candidate `{snapshots['candidate']['commit'][:12]}`. "
        "Both snapshots used the same freestanding checksum source and flags.", "",
        f"{ROUNDS} paired rounds, {prior.LIMIT:,} generated samples per call, {WARMUPS} checked warmups and "
        f"{CALLS} checked timed calls per batch. Times show median [min–max].", "",
        "| Variant | Standard module bytes | Build ms | Node compile ms | Node instantiate ms | First call ms | Warm ms/call |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in VARIANTS:
        samples = [round_["samples"][name] for round_ in raw["rounds"]]
        metrics = [prior.ms_range(sample[key] for sample in samples) for key in (
            "build_ns", "node_compile_ns", "node_instantiate_ns", "first_call_ns")]
        metrics.append(prior.ms_range(sample["warm_batch_ns"] / CALLS for sample in samples))
        lines.append(f"| {name} | {artifacts[name]['standard_bytes']} | {' | '.join(metrics)} |")
    lines += ["", "| Paired baseline ÷ candidate | First call | Warm batch |",
              "| --- | ---: | ---: |"]
    for backend in ("direct", "clang"):
        ratios = []
        for key in ("first_call_ns", "warm_batch_ns"):
            pairs = [row["samples"] for row in raw["rounds"]]
            values = [pair[f"baseline-{backend}"][key] / pair[f"candidate-{backend}"][key] for pair in pairs]
            ratios.append(f"{statistics.median(values):.2f}× [{min(values):.2f}–{max(values):.2f}]")
        lines.append(f"| {backend} | {' | '.join(ratios)} |")
    lines += [
        "",
        "Baseline Direct Wasm matches the archived 590-byte artifact exactly. Both Clang controls match the "
        "archived standard sections after excluding custom sections such as debug information.", "",
        f"Tools were Node {versions['node']} (V8 {versions['v8']}), Python {versions['python'].split()[0]}, "
        f"and {versions['clang'].splitlines()[0]}. Clang controls used `-O2`.", "",
        f"{raw['environment']['quiet_window']} {raw['environment']['cache_state']}", "",
        "Build time covers a fresh compiler command through exit. Node compilation and instantiation are separate. "
        "Warm calls include the JS boundary and result capture, with exact comparisons outside the batch timer. "
        "Engine tiering can occur during the calls. These timings do not identify a tiering or OSR mechanism.", "",
        "The checksum exercises a fixed scalar kernel. Git archives, section and artifact hashes, exact commands, "
        "paired observations and version strings are recorded in `raw.json`.",
    ]
    return "\n".join(lines) + "\n"


def pipeline(output, candidate, *, measured=False):
    output.mkdir(parents=True)
    anchor = historical_anchor()
    harness_sources = (
        Path(__file__).resolve(), ROOT / "tools/bench/benchmark_freestanding.py", prior.NODE_RUNNER,
        ROOT / "crank_lang/backends/shared/resource_profile.py", ROOT / "crank_lang/backends/direct_wasm/wasm_binary.py",
    )
    raw = {
        "format": "unified.literal-shifts-benchmark.v1",
        "historical_anchor": anchor,
        "platform": platform.platform(),
        "versions": {"python": sys.version, "clang": prior.run(["clang", "--version"]),
                     "node": prior.run(["node", "--version"]), "v8": prior.run(["node", "-p", "process.versions.v8"])},
        "harness_sha256": prior.hash_sources(harness_sources),
    }
    with tempfile.TemporaryDirectory(prefix="literal-shift-snapshots-") as directory:
        snapshots = Path(directory)
        raw["snapshots"] = {"baseline": snapshot(BASELINE, snapshots / "baseline")}
        if candidate is not None:
            raw["snapshots"]["candidate"] = snapshot(candidate, snapshots / "candidate")
        for name, source in raw["snapshots"].items():
            if source["sources_sha256"][str(WORKLOAD)] != anchor["workload_sha256"]:
                raise RuntimeError(f"{name}: checksum workload changed since the archived benchmark")
        raw["verification"] = verify(snapshots, raw, output / "artifacts")
        if not measured:
            (output / "verification.json").write_text(json.dumps(raw, indent=2) + "\n")
            return

        raw["parameters"] = {"rounds": ROUNDS, "seed": SEED, "count": prior.LIMIT,
                             "calls": CALLS, "warmups": WARMUPS}
        raw["environment"] = prior.ENVIRONMENT
        raw["rounds"] = []
        rng = random.Random(SEED)
        vectors = [prior.vector(rng.getrandbits(32), prior.LIMIT) for _ in range(ROUNDS)]
        for vector in vectors:
            with tempfile.TemporaryDirectory(prefix="literal-shift-round-") as scratch:
                raw["rounds"].append(paired_round(
                    snapshots, Path(scratch), vector, rng, raw["verification"]["artifacts"]))
        for name, source in raw["snapshots"].items():
            actual = {file: prior.sha256(snapshots / name / file) for file in source["sources_sha256"]}
            if actual != source["sources_sha256"]:
                raise RuntimeError(f"{name}: source snapshot changed during the benchmark")
    if prior.hash_sources(harness_sources) != raw["harness_sha256"]:
        raise RuntimeError("benchmark harness sources changed during the benchmark")
    (output / "raw.json").write_text(json.dumps(raw, indent=2) + "\n")
    summary = report(raw)
    (output / "report.md").write_text(summary)
    print(summary, end="")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for action in ("verify", "measure"):
        command = sub.add_parser(action)
        command.add_argument("--candidate", required=action == "measure", metavar="COMMIT")
        command.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    pipeline(args.output_dir.resolve(), args.candidate, measured=args.command == "measure")


if __name__ == "__main__":
    main()
