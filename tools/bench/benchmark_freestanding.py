#!/usr/bin/env python3
"""Verify and measure the scalar freestanding checksum across four build variants."""

import argparse
import ctypes
import hashlib
import json
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SUPPORT = ROOT / "benchmarks" / "freestanding"
UNI = ROOT / "examples" / "freestanding-kernel.crk"
C = SUPPORT / "kernel.c"
NODE_RUNNER = SUPPORT / "wasm_runner.mjs"
LIMIT = 1 << 20
U32_MAX = (1 << 32) - 1
VARIANTS = {
    "unified-direct-wasm": "module.wasm",
    "unified-clang-wasm": "module.wasm",
    "unified-native": "module.so",
    "handwritten-c-native": "module.so",
}
COMPILER_SOURCES = (
    "crank.py", "crank_lang/frontend/modules.py", "crank_lang/frontend/frontend.py", "crank_lang/ir/ir.py", "crank_lang/ir/enum_lowering.py", "crank_lang/semantics/ownership.py",
    "crank_lang/semantics/liveness.py", "crank_lang/semantics/origins.py", "crank_lang/semantics/affine.py", "crank_lang/frontend/compiler_data.py", "crank_lang/frontend/interner.py", "crank_lang/backends/shared/resource_profile.py", "crank_lang/backends/shared/wasm_reader.py", "crank_lang/backends/c/backend.py", "runtime/c/c_runtime.h",
    "crank_lang/backends/shared/backend_access.py", "crank_lang/backends/shared/backend_cleanup.py", "crank_lang/backends/shared/backend_layouts.py", "crank_lang/backends/shared/backend_ops.py",
    "crank_lang/backends/shared/backend_sequence.py", "crank_lang/backends/direct_wasm/direct_wasm.py", "crank_lang/backends/direct_wasm/direct_wasm_memory.py", "crank_lang/backends/direct_wasm/direct_wasm_io.py",
    "crank_lang/backends/direct_wasm/wasm_abi.py", "crank_lang/backends/direct_wasm/wasm_allocator.py", "crank_lang/backends/shared/wasm_binary.py", "crank_lang/backends/direct_wasm/wasm_numeric.py",
)
ENVIRONMENT = {
    "quiet_window": "Coordinator-approved project quiet window. Unrelated machine activity is uncontrolled.",
    "cache_state": "OS caches are left warm and unflushed after verification. Worker processes are fresh.",
}


def oracle(seed, count):
    base = 1 << 24
    sample = ((seed ^ (seed // base)) % base) | 1
    digest = seed
    for remaining in range(min(count, LIMIT), 0, -1):
        sample = (sample ^ (sample * 128)) % base
        sample ^= sample // 512
        sample = (sample ^ (sample * 256)) % base
        upper, lower = divmod(digest, 8)
        digest = (upper + lower * (1 << 29)) ^ sample ^ remaining
    return digest


def vector(seed, count):
    return seed, count, oracle(seed, count)


def verification_vectors():
    rng = random.Random(971)
    seeds = [0, 1, 0xFFFFFF, 0x1000000, 0x80000000, U32_MAX]
    vectors = [vector(seed, n) for seed in seeds for n in (0, 1, 2, 31, 256, 4097)]
    vectors += [vector(rng.getrandbits(32), rng.randrange(8193)) for _ in range(48)]
    vectors += [vector(seed, n) for seed, n in zip(
        (0, 0x1000000, 0x80000000, U32_MAX), (LIMIT - 1, LIMIT, LIMIT + 1, U32_MAX))]
    return vectors


def run(command, *, request=None):
    options = {} if request is None else {"input": json.dumps(request)}
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                            timeout=120, **options)
    if result.returncode:
        raise RuntimeError(f"{command!r} exited {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout.strip()


def build_command(variant, directory):
    if variant == "handwritten-c-native":
        return ["clang", "-std=c11", "-O2", "-g", "-ffp-contract=off", "-fno-fast-math",
                "-shared", "-fPIC", str(C), "-o", str(directory / VARIANTS[variant])]
    cli = [sys.executable, str(ROOT / "crank"), "build", str(UNI), "-o", str(directory)]
    if variant == "unified-native":
        return cli + ["--profile", "hosted", "--target", "native", "--native-artifact", "shared", "--release"]
    flags = cli + ["--profile", "freestanding", "--target", "wasm", "--wasm-backend"]
    if variant == "unified-direct-wasm":
        return flags + ["direct"]
    return flags + ["clang", "--release"]


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(variant, directory, *, measured=False):
    directory.mkdir(parents=True)
    command = build_command(variant, directory)
    if measured:
        started = time.perf_counter_ns()
        run(command)
        elapsed = time.perf_counter_ns() - started
    else:
        run(command)
        elapsed = None
    artifact = directory / VARIANTS[variant]
    metadata = {"command": command, "bytes": artifact.stat().st_size, "sha256": sha256(artifact)}
    if elapsed is not None:
        metadata["build_ns"] = elapsed
    if artifact.suffix == ".wasm":
        profile = json.loads((directory / "module.profile.json").read_text())
        proof = profile["wasm"]
        if (profile["profile"] != "freestanding" or proof["sha256"] != metadata["sha256"]
                or any(proof[key] for key in ("imports", "memory_grow", "allocator"))):
            raise RuntimeError(f"{variant}: missing matching freestanding profile evidence")
        metadata["profile_evidence"] = profile
    return artifact, metadata


def execute(artifact, request):
    if artifact.suffix == ".wasm":
        command = ["node", str(NODE_RUNNER), str(artifact)]
    else:
        command = [sys.executable, str(Path(__file__).resolve()), "_native-worker", str(artifact)]
    return json.loads(run(command, request=request))


def checked(actual, case):
    seed, count, expected = case
    if actual != expected:
        raise RuntimeError(f"checksum({seed}, {count}) = {actual}; expected {expected}")


def native_worker(artifact, request):
    library = ctypes.CDLL(str(artifact))
    checksum = library.checksum
    checksum.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    checksum.restype = ctypes.c_uint32
    if request["mode"] == "verify":
        for case in request["vectors"]:
            checked(checksum(*case[:2]), case)
        return {"checked": len(request["vectors"])}
    case = request["vector"]
    seed, count, _ = case
    now = time.perf_counter_ns
    started = now()
    first = checksum(seed, count)
    first_elapsed = now() - started
    checked(first, case)
    for _ in range(request["warmups"]):
        checked(checksum(seed, count), case)
    outputs = [0] * request["calls"]
    started = now()
    for i in range(len(outputs)):
        outputs[i] = checksum(seed, count)
    warm_elapsed = now() - started
    for actual in outputs:
        checked(actual, case)
    return {
        "first_call_ns": first_elapsed,
        "warm_batch_ns": warm_elapsed,
        "warm_calls": len(outputs),
        "checksum": first,
        "observed_clock_step_ns": observed_clock_step(now),
    }


def observed_clock_step(now):
    before = now()
    steps = []
    for _ in range(256):
        after = now()
        if after > before:
            steps.append(after - before)
        before = after
    return min(steps)


def verify(output):
    vectors = verification_vectors()
    request = {"mode": "verify", "vectors": vectors}
    verified = {}
    for name in VARIANTS:
        artifact, metadata = build(name, output / name)
        result = execute(artifact, request)
        if result["checked"] != len(vectors):
            raise RuntimeError(f"{name}: verified {result['checked']} of {len(vectors)} vectors")
        verified[name] = {**metadata, "verification": result}
        print(f"{name}: {result['checked']} exact checksums", file=sys.stderr)
    return {"vectors": vectors, "artifacts": verified}


def validate_sample(sample, request):
    checked(sample["checksum"], request["vector"])
    if sample["warm_calls"] != request["calls"]:
        raise RuntimeError("incorrect warm call count")
    resolution = sample["observed_clock_step_ns"]
    if resolution <= 0 or sample["warm_batch_ns"] < max(20_000_000, 1000 * resolution):
        raise RuntimeError("warm batch is too short for this clock and host; increase --calls")


def paired_round(scratch, rng, request):
    build_order = list(VARIANTS)
    run_order = list(VARIANTS)
    rng.shuffle(build_order)
    rng.shuffle(run_order)
    built = {name: build(name, scratch / name, measured=True) for name in build_order}
    samples = {}
    for name in run_order:
        artifact, metadata = built[name]
        sample = execute(artifact, request)
        validate_sample(sample, request)
        samples[name] = {**sample, **metadata}
    return {"vector": request["vector"], "build_order": build_order, "run_order": run_order,
            "samples": samples}


def ms_range(values):
    milliseconds = [value / 1e6 for value in values]
    return (f"{statistics.median(milliseconds):.3f} "
            f"[{min(milliseconds):.3f}–{max(milliseconds):.3f}]")


def report(raw):
    versions = raw["versions"]
    lines = [
        "# Freestanding checksum benchmark", "",
        f"{len(raw['rounds'])} randomized paired rounds, {raw['parameters']['count']:,} samples per call. "
        f"Every warm batch used {raw['parameters']['calls']} checked calls. "
        "Times are median [min–max].", "",
        "| Variant | Build ms | Bytes | Node compile ms | Node instantiate ms | First call ms | Warm ms/call |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in VARIANTS:
        samples = [round_["samples"][name] for round_ in raw["rounds"]]
        columns = []
        for key in ("build_ns", "bytes", "node_compile_ns", "node_instantiate_ns", "first_call_ns"):
            if key not in samples[0]:
                columns.append("—")
            elif key == "bytes":
                columns.append(f"{statistics.median(sample[key] for sample in samples):,.0f}")
            else:
                columns.append(ms_range(sample[key] for sample in samples))
        warm = ms_range(s["warm_batch_ns"] / s["warm_calls"] for s in samples)
        lines.append(f"| {name} | {' | '.join(columns)} | {warm} |")
    ratios = []
    for round_ in raw["rounds"]:
        samples = round_["samples"]
        ratios.append(samples["unified-direct-wasm"]["warm_batch_ns"] /
                      samples["unified-clang-wasm"]["warm_batch_ns"])
    lines += [
        "",
        f"Median paired direct-to-Clang Wasm warm time ratio {statistics.median(ratios):.2f}×.", "",
        f"Tools were Node {versions['node']} (V8 {versions['v8']}), Python {versions['python'].split()[0]}, "
        f"and {versions['clang'].splitlines()[0]}. Clang variants used `-O2` and the direct emitter used its "
        "production settings.", "",
        f"{raw['environment']['quiet_window']} {raw['environment']['cache_state']}", "",
        "Build measures the command through exit, including the Unified front end and artifact output where applicable. "
        "Bytes and hashes cover full as-built artifacts. Clang debug sections can contain per-build paths.", "",
        "Node reads the file before timing WebAssembly compilation and instantiation. First call uses a fresh instance "
        "or a freshly loaded native library. Warm batches include the Node or ctypes call boundary and result capture, "
        "with checksum comparisons outside the batch timer. Engine tiering can continue during warm calls.", "",
        "This generated-sample kernel exercises scalar arithmetic and control flow. "
        "Its timings do not characterize parsing, collection handling, or general application workloads.", "",
        "Exact commands, version strings, hashes, checksums and individual timings are in `raw.json`.",
    ]
    return "\n".join(lines) + "\n"


def hash_sources(paths):
    return {str(path.relative_to(ROOT)): sha256(path) for path in paths}


def measure(output, args):
    output.mkdir(parents=True)
    sources = (UNI, C, NODE_RUNNER, Path(__file__).resolve())
    compiler_sources = [ROOT / name for name in COMPILER_SOURCES]
    raw = {
        "format": "unified.freestanding-benchmark.v1",
        "git_head": run(["git", "rev-parse", "HEAD"]),
        "git_status": run(["git", "status", "--short"]).splitlines(),
        "platform": platform.platform(),
        "versions": {"python": sys.version, "clang": run(["clang", "--version"]),
                     "node": run(["node", "--version"]), "v8": run(["node", "-p", "process.versions.v8"])},
        "sources_sha256": hash_sources(sources),
        "compiler_sources_sha256": hash_sources(compiler_sources),
        "parameters": {key: getattr(args, key) for key in ("runs", "seed", "count", "calls", "warmups")},
        "environment": ENVIRONMENT,
        "verification": verify(output / "artifacts"),
        "rounds": [],
    }
    rng = random.Random(args.seed)
    timed_vectors = [vector(rng.getrandbits(32), args.count) for _ in range(args.runs)]
    for case in timed_vectors:
        request = {"mode": "measure", "vector": case, "calls": args.calls, "warmups": args.warmups}
        with tempfile.TemporaryDirectory(prefix="freestanding-round-") as directory:
            raw["rounds"].append(paired_round(Path(directory), rng, request))
    if (hash_sources(sources) != raw["sources_sha256"]
            or hash_sources(compiler_sources) != raw["compiler_sources_sha256"]):
        raise RuntimeError("benchmark or compiler sources changed during the run")
    (output / "raw.json").write_text(json.dumps(raw, indent=2) + "\n")
    summary = report(raw)
    (output / "report.md").write_text(summary)
    print(summary, end="")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("verify", help="Build and check exact results without collecting timings")
    measured = sub.add_parser("measure", help="Build, verify and collect randomized paired samples")
    measured.add_argument("--output-dir", type=Path, required=True)
    measured.add_argument("--runs", type=int, default=9)
    measured.add_argument("--seed", type=int, default=1803)
    measured.add_argument("--count", type=int, default=LIMIT)
    measured.add_argument("--calls", type=int, default=32)
    measured.add_argument("--warmups", type=int, default=4)
    native = sub.add_parser("_native-worker")
    native.add_argument("artifact", type=Path)
    args = parser.parse_args()
    if args.command == "_native-worker":
        print(json.dumps(native_worker(args.artifact, json.load(sys.stdin))))
    elif args.command == "verify":
        with tempfile.TemporaryDirectory(prefix="freestanding-verify-") as directory:
            verify(Path(directory))
    else:
        if min(args.runs, args.calls, args.warmups, args.count) < 1 or args.count > LIMIT:
            parser.error(f"runs, calls, warmups and count must be positive, and count must be <= {LIMIT}")
        measure(args.output_dir.resolve(), args)


if __name__ == "__main__":
    main()
