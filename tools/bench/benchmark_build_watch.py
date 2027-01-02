#!/usr/bin/env python3
"""Measure isolated saves through hosted native watch with a paired fresh arm."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import dataclass
import json
import math
import re
import os
import shutil
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import crank  # noqa: E402
from crank_lang.backends.c import backend, build_facts, native_build  # noqa: E402
from crank_lang.backends.c.native_build import digest_file, host_target  # noqa: E402
from crank_lang.tooling.build_watch import Rounds, captured  # noqa: E402
from tools.bench.benchmark_scalability import generate_workload, mutate  # noqa: E402

FORMAT = "crank.build-watch.v1"
ARTIFACTS = ("module.c", "module.h", "module.json", "module.layouts.json")
ARMS = ("fresh", "incremental")
CLOCKS = ("save_to_c_ms", "save_to_published_ms", "save_to_running_ms")
FLAGS = ("build", "--watch", "--scalar")
MISSING_INPUT = "watch-missing-input.o"


@dataclass(frozen=True)
class Snapshot:
    c_bundle: dict
    artifacts: dict
    execution: tuple
    diagnostics: str


def check_parity(fresh, incremental, expected_stdout):
    for arm, found in zip(ARMS, (fresh, incremental), strict=True):
        if found.execution != (0, expected_stdout, b""):
            raise ValueError(f"{arm} executable gave {found.execution!r}, expected {expected_stdout!r}")
    for part in ("diagnostics", "c_bundle", "artifacts"):
        left, right = getattr(fresh, part), getattr(incremental, part)
        if left != right:
            if isinstance(left, dict):
                changed = sorted(name for name in left.keys() | right.keys() if left.get(name) != right.get(name))
                raise ValueError(f"{part} mismatch: {', '.join(changed)}")
            raise ValueError(f"{part} mismatch: {left!r} vs {right!r}")


class Arm:
    def __init__(self, entry, output, *, incremental, facts=False, check_items=False,
                 options=(), client=None, artifacts=ARTIFACTS, record_launch=False):
        self.output = output
        self.executable = output / host_target().program_name
        self.client = client or [self.executable]
        self.artifacts = artifacts
        self.record_launch = record_launch
        words = [*FLAGS, "-o", str(output), str(entry), *options]
        if facts:
            words.append("--build-facts")
        if check_items:
            words.append("--check-items")
        self.watch = Rounds(captured(crank.main, words), self.publish, incremental=incremental)
        self.incremental = incremental

    def publish(self, number, changed, watched, status, output, errors):
        if status:
            raise ValueError(f"watch round {number} failed: {errors}")
        if self.watch.used_incremental != self.incremental:
            raise ValueError(f"watch round {number} used the wrong compiler path")
        self.published = perf_counter_ns()
        if self.record_launch:
            with subprocess.Popen(self.client, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                self.launched = perf_counter_ns()
                try:
                    stdout, stderr = child.communicate(timeout=30)
                except BaseException:
                    # Cancellation must reap the launched client too.
                    child.kill()
                    child.communicate()
                    raise
                self.process = subprocess.CompletedProcess(self.client, child.returncode, stdout, stderr)
        else:
            self.process = subprocess.run(self.client, capture_output=True, timeout=30)
        self.ran = perf_counter_ns()
        self.diagnostics = errors

    def _failed_round(self, number, changed):
        replies = []
        with patch.object(self.watch, "publish", lambda *args: replies.append(args)):
            self.watch.round(number, {str(changed)})
        [(_, _, _, status, output, errors)] = replies
        return status, output, errors

    def reject(self, number, changed, *, item_line=None):
        """A failed save must diagnose the edit without touching the publication."""
        before = published_digests(self.output)
        status, output, errors = self._failed_round(number, changed)
        if item_line is not None:
            # Documentation is checked after lowering, so the module arm
            # must reach E821 without falling back to the fresh compiler.
            if (status != 1 or f"{changed.resolve()}:{item_line}:9: error[E821]" not in errors
                    or self.watch.used_incremental != self.incremental):
                raise ValueError(f"expected a checked documentation diagnostic, got {status}: {errors}")
        elif status != 1 or "E108" not in errors or self.watch.used_incremental:
            raise ValueError(f"expected a fresh argument-count diagnostic, got {status}: {errors}")
        self._check_preserved(before)
        return status, output, errors

    def reject_link(self, number, changed):
        """Fail the real link after compiling an otherwise valid edit."""
        before = published_digests(self.output)
        missing = changed.resolve().with_name(MISSING_INPUT)
        if missing.exists():
            raise ValueError(f"expected missing linker input: {missing}")
        link = backend._link_reusing
        failed = False

        def missing_input(command, *args, **kwargs):
            nonlocal failed
            # Forward the path directly to ld so the driver cannot reject
            # the input before the linker runs. Keep ordinary link caching.
            try:
                return link([*command, "-Xlinker", str(missing)], *args, **kwargs)
            except subprocess.CalledProcessError as error:
                failed = missing.name in (error.stderr or "")
                raise

        with patch.object(backend, "_link_reusing", missing_input):
            status, output, errors = self._failed_round(number, changed)
        if not failed or status != 1 or output or missing.name not in errors or self.watch.used_incremental != self.incremental:
            raise ValueError(f"expected a missing linker input diagnostic, got {status}: {errors}")
        self._check_preserved(before)
        return status, output, errors

    def _check_preserved(self, before):
        if published_digests(self.output) != before:
            raise ValueError("failed save changed the published artifacts or native object receipt")
        process = subprocess.run(self.client, capture_output=True, timeout=30)
        if (process.returncode, process.stdout, process.stderr) != (0, self.process.stdout, b""):
            raise ValueError("failed save lost the runnable program")

    def sample(self, number, edit=None, *, saved=()):
        build_artifacts = backend._build_artifacts
        emissions = []

        def at_c_boundary(emitter, source, manifest, *args, **kwargs):
            emitted = perf_counter_ns()
            bundle = {"source": source, "manifest": manifest, "header": emitter.native_header,
                      "entry": emitter.native_entry, **{f"unit {name}": unit
                                                       for name, unit in emitter.native_modules.items()}}
            emissions.append((emitted, bundle))
            return build_artifacts(emitter, source, manifest, *args, **kwargs)

        with patch.object(backend, "_build_artifacts", at_c_boundary):
            start = perf_counter_ns()
            changed = {str(path) for path in saved}
            if edit is not None:
                file, text = edit
                file.write_text(text, encoding="utf-8")
                changed.add(str(file))
            self.watch.round(number, changed)
        if len(emissions) != 1:
            raise ValueError(f"watch round {number} reached native emission {len(emissions)} times")
        emitted, bundle = emissions[0]
        if not start <= emitted <= self.published <= self.ran:
            raise ValueError(f"watch round {number} reported milestones out of order")
        paths = {name: (self.output / name).read_bytes() for name in self.artifacts}
        snapshot = Snapshot(bundle, paths, (self.process.returncode, self.process.stdout, self.process.stderr),
                            self.diagnostics)
        receipt = json.loads((self.output / ".native-cache" / "build.json").read_text())
        stats = {"save_to_c_ms": (emitted - start) / 1e6,
                 "save_to_published_ms": (self.published - start) / 1e6,
                 "save_to_running_ms": (self.ran - start) / 1e6,
                 "objects": len(receipt["units"]),
                 "objects_reused": sum(unit["reused"] for unit in receipt["units"])}
        if self.record_launch:
            stats["save_to_launch_ms"] = (self.launched - start) / 1e6
        return snapshot, stats


def _timed(function, record, intervals=None):
    def measured(*args, **kwargs):
        start = perf_counter_ns()
        try:
            return function(*args, **kwargs)
        finally:
            end = perf_counter_ns()
            if intervals is not None: intervals.append((start, end))
            record["inclusive_ns"] += end - start
            record["calls"] += 1
    return measured


def _link_window(drivers, traces, identities, supplied):
    """Time one image, including a serial gap or a driver retry.

    The link and query can run in either order. Each list has sequential
    calls, so intersections across the two lists cannot double count time.
    """
    spans = drivers + traces + identities
    origin = min((start for start, _ in spans), default=0)
    end = max((stop for _, stop in spans), default=0)

    def relative(intervals):
        return [[start - origin, stop - origin] for start, stop in intervals]

    if traces:
        mode = "parallel" if supplied else "serial"
        overlap = sum(max(0, min(b, d) - max(a, c))
                      for a, b in drivers for c, d in traces)
    else:
        # Older compilers include the query in link_tool_identity. Its
        # duration also covers hashing the linker, so never use it as a proxy.
        mode = "unavailable" if identities else "none"
        overlap = None
    return {"calls": int(bool(spans)), "inclusive_ns": end - origin,
            "trace_mode": mode, "overlap_ns": overlap,
            "driver_intervals_ns": relative(drivers), "trace_intervals_ns": relative(traces),
            "identity_intervals_ns": relative(identities)}


def profile_save(arm, number, *args, **kwargs):
    """Instrument one separate save. Never include these times in the paired medians.

    The benchmark runs one compiler job and links a single image.
    Tool identity runs concurrently with the dependency scan, and the
    objects scope includes both. A foreign link can overlap its tool
    identity query, and compiler_sha256 is part of receipt generation.
    Do not add these inclusive times.
    """
    # The same harness runs against the prior compiler. Include separate
    # dependency and linker probes only where the compiler exposes them.
    nested = [(native_build, name) for name in ("_dependency_scan", "_header_digests", "link_driver_trace")
              if hasattr(native_build, name)]
    # The linker can reuse an existing image. Count the actual driver
    # invocations separately from receipt validation and staged copies.
    stages = {"link_driver": {"calls": 0, "inclusive_ns": 0}}
    link = backend._link_reusing
    identify = native_build.link_tool_identity
    supplied = False
    drivers, traces, identities = [], [], []

    def observe_identity(*args, **kwargs):
        nonlocal supplied
        supplied = kwargs.get("trace") is not None
        return identify(*args, **kwargs)

    def observe_link(*args, **kwargs):
        run = _timed(backend.compiler_process.run, stages["link_driver"], drivers)
        with patch.object(backend.compiler_process, "run", run):
            return link(*args, **kwargs)

    with ExitStack() as stack:
        for module, name in (
            (shutil, "which"),
            (native_build, "build_objects"),
            (native_build, "dependency_identity"),
            *nested,
            (native_build, "tool_identity"),
            (native_build, "cached_object_valid"),
            (native_build, "_compile_object"),
            (native_build, "foreign_object_inputs"),
            (native_build, "stage_foreign_objects"),
            (native_build, "verify_foreign_inputs"),
            (native_build, "link_tool_identity"),
            (backend, "_link_reusing"),
            (native_build, "publish_cache"),
            (arm.watch, "install"),
            (backend, "_with_build_facts"),
            (build_facts, "compiler_sha256"),
        ):
            stages[name] = record = {"calls": 0, "inclusive_ns": 0}
            function = getattr(module, name)
            if name == "_link_reusing": function = observe_link
            if name == "link_tool_identity": function = observe_identity
            spans = {"link_tool_identity": identities, "link_driver_trace": traces}.get(name)
            stack.enter_context(patch.object(module, name, _timed(function, record, spans)))
        snapshot, stats = arm.sample(number, *args, **kwargs)
    stages["link_and_identity"] = _link_window(drivers, traces, identities, supplied)
    return snapshot, {**stats, "stages": stages}


def published_digests(output):
    """Include sidecars, object and link receipts, excluding private object files."""
    files = {path for path in output.iterdir() if path.is_file()}
    cache = output / ".native-cache"
    files.add(cache / "build.json")
    files.update(cache.glob("*.json"))
    return {str(path.relative_to(output)): digest_file(path) for path in files}


def checked_facts(output, source, runtime, *, artifacts=ARTIFACTS, image=None, c_exports=False):
    """Bind the receipt to the generated project, observed runtime reads and real outputs."""
    names = (*artifacts, "module.ir.json", image or host_target().program_name, "build.json")
    _, facts = build_facts._read_reproduction(output / name for name in names)
    inputs = {path.name: digest_file(path) for path in source.glob("*.crk")}
    inputs.update(("runtime:" + Path(path).name, digest_file(path)) for path in runtime)
    # Concurrent C exports pin the slot header in the receipt even when
    # the program uses no arena and the watch reader never opens it.
    if c_exports:
        slots = "c_arena_slots_runtime.h"
        inputs["runtime:" + slots] = digest_file(backend.runtime_files.ROOT / slots)
    if "runtime:c_runtime.h" not in inputs or inputs != facts["inputs"]:
        changed = sorted(name for name in inputs.keys() | facts["inputs"].keys()
                         if inputs.get(name) != facts["inputs"].get(name))
        raise ValueError(f"build facts do not describe the current sources and runtime: {changed}")
    return facts


SHARED_BODY = 'export extern "C" fn scalar_adjust(value: i32) -> i32 { return value + 1 }\n'
FOREIGN_BODY = ('extern "C" fn c_work(n: i32) -> i32;\n'
                'fn main() { unsafe { print(c_work(40)) } }\n')
LINKED_CASES = ("shared_comment", "shared_body", "foreign_object", "foreign_body")
LINKED_CLOCKS = (*CLOCKS[:2], "save_to_launch_ms", CLOCKS[2])


def linked_arms(source, shared, *, record_launch=False):
    source.mkdir(parents=True)
    artifacts = (*ARTIFACTS, "module.hpp", "module_ctypes.py") if shared else (*ARTIFACTS, "module.imports.h")
    options = ("--native-artifact", "shared") if shared else ("--foreign-object", str(source / "work.o"))

    def arm(name):
        out = source / name
        # A fresh process prevents the dynamic loader from returning an
        # old image after publication. The Python binding must work too.
        client = [sys.executable, "-I", "-B", "-c",
                  "import sys; sys.path.insert(0, sys.argv[1]); import module_ctypes as library; "
                  "print(library.scalar_adjust(40))", str(out)] if shared else None
        return Arm(source / "main.crk", out, incremental=name == "incremental", facts=True, options=options,
                   client=client, artifacts=artifacts, record_launch=record_launch)

    return {name: arm(name) for name in ARMS}


def compile_provider(obj, delta):
    # External compilation belongs to the provider, outside watch.
    subprocess.run(["clang", "-fPIC", "-x", "c", "-c", "-", "-o", obj],
                   input=f"int c_work(int n) {{ return n + {delta}; }}\n",
                   text=True, check=True, timeout=30)


def linked_evidence(source, shared, arms, results, expected, order):
    check_parity(*(results[name][0] for name in ARMS), f"{expected}\n".encode())
    facts = {}
    provider_hash = None if shared else digest_file(source / "work.o")
    for name, current in arms.items():
        facts[name] = checked_facts(current.output, source, current.watch.files.runtime,
                                    artifacts=current.artifacts, image="module.so" if shared else host_target().program_name,
                                    c_exports=shared)
        if not shared:
            native = json.loads((current.output / "module.native.json").read_text())
            provider, = native["foreign_objects"]
            if provider["sha256"] != provider_hash:
                raise ValueError(f"{name} foreign receipt does not match the edited object")
    if facts["fresh"]["inputs"] != facts["incremental"]["inputs"]:
        raise ValueError(f"{source.name} source or runtime inputs differ")
    return {"expected": expected, "order": order, "inputs": facts["fresh"]["inputs"],
            "outputs": {name: facts[name]["outputs"] for name in ARMS},
            **({} if shared else {"foreign_object": provider_hash})}


def profile_linked(folder):
    """Profile separate shared and foreign-object saves outside the timed edit pairs."""
    evidence = {}
    for kind in ("shared", "foreign"):
        source = folder / kind
        entry, obj = source / "main.crk", source / "work.o"
        shared = kind == "shared"
        arms = linked_arms(source, shared)
        body = SHARED_BODY if shared else FOREIGN_BODY
        schedule = (("initial", 41), ("comment" if shared else "object", 41 if shared else 42),
                    ("body", 42 if shared else 43))
        for number, (edit, expected) in enumerate(schedule, 1):
            if not shared and edit in ("initial", "object"):
                compile_provider(obj, expected - 40)
            if edit == "comment":
                body += "// editorial change\n"
            if edit == "body":
                body = body.replace("+ 1", "+ 2") if shared else body.replace("c_work(40)", "c_work(41)")
            if edit != "object":
                entry.write_text(body, encoding="utf-8")
            saved = () if edit == "initial" else (obj if edit == "object" else entry,)
            order = ARMS if number % 2 else tuple(reversed(ARMS))
            results = {name: profile_save(arms[name], number, saved=saved) for name in order}
            evidence[f"{kind}_{edit}"] = {
                **linked_evidence(source, shared, arms, results, expected, order),
                "stages": {name: results[name][1]["stages"] for name in ARMS},
                "objects_reused": {name: results[name][1]["objects_reused"] for name in ARMS},
            }
    return evidence


def linked_body(case, edit):
    if case == "shared_comment":
        return SHARED_BODY + (f"// editorial change {edit}\n" if edit else "")
    if case == "shared_body":
        return SHARED_BODY.replace("+ 1", f"+ {edit + 1}")
    if case == "foreign_body":
        return FOREIGN_BODY.replace("c_work(40)", f"c_work({40 + edit})")
    return FOREIGN_BODY


# Only after all interleaved saves. Linux perf_counter_ns shares one clock
# across processes. The child may enter Python before Popen returns.
SHARED_PROBE = """import sys, time
sys.path.insert(0, sys.argv[1])
entered = time.perf_counter_ns()
import module_ctypes as library
loaded = time.perf_counter_ns()
answer = library.scalar_adjust(40)
called = time.perf_counter_ns()
print(answer, entered, loaded, called)
"""


def shared_client_probe(output, expected):
    """Attribute one extra execution of the final shared image, outside the save clocks."""
    command = [sys.executable, "-I", "-B", "-c", SHARED_PROBE, str(output)]
    start = perf_counter_ns()
    run = subprocess.run(command, capture_output=True, timeout=30, check=True)
    end = perf_counter_ns()
    answer, entered, loaded, called = map(int, run.stdout.split())
    if run.stderr or answer != expected or not start <= entered <= loaded <= called <= end:
        raise ValueError("invalid shared client probe")
    return {"answer": answer, "startup_ns": entered - start, "binding_import_ns": loaded - entered,
            "call_ns": called - loaded, "exit_ns": end - called}


def linked_benchmark(folder, samples, before_save):
    """Keep distinct watch histories for four edit types and exclude every seed."""
    projects = {case: linked_arms(folder / case, case.startswith("shared"), record_launch=True)
                for case in LINKED_CASES}
    rows = {case: [] for case in LINKED_CASES}
    with patch.dict(os.environ, {"CRANK_NATIVE_OBJECT_CACHE": "", "UNI_NATIVE_JOBS": "1"}):
        for edit in range(samples + 1):
            before_save(edit)
            order = ARMS if not edit or edit % 2 else ARMS[::-1]
            for case, arms in projects.items():
                source = folder / case
                shared, object_only = case.startswith("shared"), case == "foreign_object"
                entry, obj = source / "main.crk", source / "work.o"
                if not shared and (not edit or object_only):
                    compile_provider(obj, edit + 1)
                body = linked_body(case, edit)
                if not edit:
                    entry.write_bytes(body.encode())
                    change = {}
                elif object_only:
                    change = {"saved": (obj,)}
                else:
                    change = {"edit": (entry, body)}
                results = {name: arms[name].sample(edit + 1, **change) for name in order}
                expected = 41 if case == "shared_comment" else 41 + edit
                evidence = linked_evidence(source, shared, arms, results, expected, order)
                if edit:
                    rows[case].append({"edit": edit, **evidence, **{name: results[name][1] for name in ARMS}})
        before_save(samples + 1)  # Match the coordinator's final result boundary.
        probes = {name: shared_client_probe(arm.output, rows["shared_body"][-1]["expected"])
                  for name, arm in projects["shared_body"].items()}
    return {"flags": [*FLAGS, "--build-facts"], "cases": rows, "parity_comparisons": samples + 1,
            "shared_client_probe": probes}


def compare_linked(base, candidate):
    """Report driver calls for the same source, provider and replay order."""
    cases = ("shared_initial", "shared_comment", "shared_body", "foreign_initial", "foreign_object", "foreign_body")
    before, after = base["profiled_linked"], candidate["profiled_linked"]
    if set(before) != set(cases) or set(after) != set(cases):
        raise ValueError("incomplete linked watch comparison")
    rows = []
    for case in cases:
        def identity(record):
            inputs = {name: digest for name, digest in record["inputs"].items() if name.endswith(".crk")}
            provider = record["foreign_object"] if case.startswith("foreign_") else None
            return inputs, provider, record["expected"], record["order"]
        if identity(before[case]) != identity(after[case]):
            raise ValueError(f"{case} linked watch workloads differ")
        for arm in ARMS:
            calls = [report[case]["stages"][arm]["link_driver"]["calls"] for report in (before, after)]
            rows.append((case, arm, *calls))
    return rows


def verify_recovery(folder, work):
    """Compare interface, item documentation and link recovery outside the timed workload."""
    entry = work.source
    leaf = entry.with_name("worker0.crk")
    original = {path: path.read_bytes() for path in (entry, leaf)}
    arms = {name: Arm(entry, folder / "recovery" / name, incremental=(name == "incremental"), facts=True, check_items=True)
            for name in ARMS}
    evidence = {}

    def pair(number, stage, expected, saved=()):
        results = {name: profile_save(arm, number, saved=saved) for name, arm in arms.items()}
        check_parity(*(results[name][0] for name in ARMS), f"{expected}\n".encode())
        facts = {name: checked_facts(arm.output, entry.parent, arm.watch.files.runtime)
                 for name, arm in arms.items()}
        # Binary debug paths and IR analysis counters may differ. Their digests
        # must match each arm's own files. Compare the portable inputs directly.
        for field in ("inputs", "compiler_sha256", "target", "clang", "native_artifact", "optimize"):
            if facts["fresh"][field] != facts["incremental"][field]:
                raise ValueError(f"{stage} build facts differ in {field}")
        evidence[stage] = {
            "inputs": facts["fresh"]["inputs"],
            "outputs": {name: facts[name]["outputs"] for name in ARMS},
            "objects_reused": {name: results[name][1]["objects_reused"] for name in ARMS},
            "stages": {name: results[name][1]["stages"] for name in ARMS},
        }

    pair(1, "initial", work.expected)
    mutate(folder, "public-interface")
    repair = entry.read_bytes()
    entry.write_bytes(original[entry])
    rejected = [arm.reject(2, leaf) for arm in arms.values()]
    if rejected[0] != rejected[1]:
        raise ValueError("watch diagnostics or status differ for the stale caller")
    evidence["rejected"] = {"status": rejected[0][0], "diagnostic": "E108", "publication_preserved": True}
    entry.write_bytes(repair)
    pair(3, "repaired", work.expected + 7, (entry,))
    # A documentation-only error in an imported file must be visible
    # even when the caller can reuse its previous check.
    worker = leaf.read_bytes()
    declaration = b"export fn score_0("
    if worker.count(declaration) != 1:
        raise ValueError("expected one worker declaration")
    broken = worker.replace(declaration, b"/// See [Missing].\n" + declaration)
    leaf.write_bytes(broken)
    line = worker[:worker.index(declaration)].count(b"\n") + 1
    rejected = [arm.reject(4, leaf, item_line=line) for arm in arms.values()]
    if rejected[0] != rejected[1]:
        raise ValueError("watch diagnostics or status differ for the broken documentation link")
    evidence["item_rejected"] = {"status": rejected[0][0], "diagnostic": "E821", "publication_preserved": True}
    # Same size and timestamp, as on a filesystem with coarse timestamps.
    stamp = leaf.stat()
    leaf.write_bytes(broken.replace(b"[Missing]", b"[score_0]"))
    os.utime(leaf, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    pair(5, "item_repaired", work.expected + 7, (leaf,))
    # The next save changes the answer. A failed link must leave the
    # previous answer runnable, then the identical source must succeed.
    if repair.count(b"score_0(7)") != 1:
        raise ValueError("expected one repaired worker call")
    entry.write_bytes(repair.replace(b"score_0(7)", b"score_0(8)"))
    rejected = [arm.reject_link(6, entry) for arm in arms.values()]
    if rejected[0] != rejected[1]:
        raise ValueError("watch diagnostics or status differ for the failed link")
    evidence["link_rejected"] = {"status": rejected[0][0], "diagnostic": MISSING_INPUT,
                                 "publication_preserved": True}
    pair(7, "link_repaired", work.expected + 8, (entry,))
    for path, data in original.items():
        path.write_bytes(data)
    pair(8, "reverted", work.expected, original)
    if evidence["initial"]["inputs"] != evidence["reverted"]["inputs"]:
        raise ValueError("reverted source and runtime receipts differ from the original")
    for name in ARMS:
        first = evidence["initial"]["outputs"][name]
        last = evidence["reverted"]["outputs"][name]
        if any(first[part] != last[part] for part in ARTIFACTS):
            raise ValueError(f"{name} reverted C, manifest, header or layouts differ from the original")
    return evidence


def edit_source(original, amount):
    before = "    return total\n"
    if original.count(before) != 1:
        raise ValueError("the generated worker must have one return of total")
    return original.replace(before, f"    return total + {amount}\n")


def benchmark(folder, *, samples, lines, modules, recovery=False, linked=False, before_save=None):
    work = generate_workload(folder, lines=lines, modules=modules)
    inputs = {path.name: digest_file(path) for path in sorted((folder / "bench").glob("*.crk"))}
    leaf = work.source.with_name("worker0.crk")
    original = leaf.read_text(encoding="utf-8")
    arms = {name: Arm(work.source, folder / name, incremental=(name == "incremental")) for name in ARMS}
    rows = []
    with patch.dict(os.environ, {"CRANK_NATIVE_OBJECT_CACHE": "", "UNI_NATIVE_JOBS": "1"}):
        # The optional multi-process comparison schedules whole pairs here,
        # outside both clocks. Its seed and final attribution are separate.
        if before_save: before_save(0)
        seed = {name: arm.sample(1)[0] for name, arm in arms.items()}
        check_parity(*(seed[name] for name in ARMS), f"{work.expected}\n".encode())
        for amount in range(1, samples + 1):
            if before_save: before_save(amount)
            order = ARMS if amount % 2 else tuple(reversed(ARMS))
            edit = leaf, edit_source(original, amount)
            measured = {name: arms[name].sample(amount + 1, edit) for name in order}
            check_parity(*(measured[name][0] for name in ARMS), f"{work.expected + amount}\n".encode())
            rows.append({"edit": amount, "order": order, **{name: measured[name][1] for name in ARMS}})
        report = {"format": FORMAT, "inputs": inputs, "flags": list(FLAGS),
                  "source_lines": work.lines, "worker_modules": modules,
                  "samples": rows, "parity_comparisons": len(rows) + 1}
        # Use a distinct body so this save does not just exercise a
        # cached link. Both arms have the same warm history.
        amount = samples + 1
        if before_save: before_save(amount)
        edit = leaf, edit_source(original, amount)
        profiled = {name: profile_save(arm, amount + 1, edit) for name, arm in arms.items()}
        check_parity(*(profiled[name][0] for name in ARMS), f"{work.expected + amount}\n".encode())
        report["profiled_edit"] = {"edit": amount, **{name: profiled[name][1] for name in ARMS}}
        if recovery:
            leaf.write_text(original, encoding="utf-8")
            report["recovery"] = verify_recovery(folder, work)
        if linked:
            report["profiled_linked"] = profile_linked(folder)
    return report


def validate_timing_rows(rows, clocks):
    for index, row in enumerate(rows, 1):
        if (type(row["edit"]) is not int or row["edit"] != index
                or tuple(row["order"]) != (ARMS if index % 2 else ARMS[::-1])):
            raise ValueError("edit or lowering order differs")
        for arm in ARMS:
            times = [row[arm][key] for key in clocks]
            if ("stages" in row[arm] or times != sorted(times)
                    or not all(type(t) in (float, int) and math.isfinite(t) and t > 0 for t in times)):
                raise ValueError("invalid or instrumented watch timing")


def validate_saves(report):
    """Check one uninstrumented save sequence and return its comparable inputs."""
    try:
        rows, modules, lines = report["samples"], report["worker_modules"], report["source_lines"]
        if (report["format"] != FORMAT or not isinstance(rows, list) or not rows
                or type(report["parity_comparisons"]) is not int or report["parity_comparisons"] != len(rows) + 1
                or type(modules) is not int or modules < 1 or type(lines) is not int or lines < 1):
            raise ValueError("incomplete watch comparison")
        # Old watch reports recorded only dimensions. Compare those only
        # with equally old reports. Paired replay always requires hashes.
        inputs = report.get("inputs")
        if "inputs" in report or "flags" in report:
            if (not isinstance(inputs, dict) or len(inputs) != modules + 2
                    or set(inputs) != {"main.crk", "generic.crk", *(f"worker{i}.crk" for i in range(modules))}
                    or not all(re.fullmatch("[0-9a-f]{64}", digest) for digest in inputs.values())):
                raise ValueError("incomplete watch input hashes")
        if "flags" in report and report["flags"] != list(FLAGS):
            raise ValueError("unexpected watch compiler flags")
        validate_timing_rows(rows, CLOCKS)
        return lines, modules, inputs, report.get("flags"), len(rows)
    except (KeyError, TypeError, AttributeError, OverflowError) as error:
        raise ValueError("malformed watch sample or workload") from error


def compare_saves(base, candidate):
    """Report separate medians only for matching, parity-checked edit sequences."""
    if validate_saves(base) != validate_saves(candidate):
        raise ValueError("watch workloads differ")
    return [(arm, *(median(row[arm]["save_to_running_ms"] for row in report["samples"])
                    for report in (base, candidate))) for arm in ARMS]


def positive(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=positive, default=3)
    parser.add_argument("--lines", type=positive, default=500)
    parser.add_argument("--modules", type=positive, default=5)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--profile-linked", action="store_true",
                        help="also attribute shared library and foreign object saves outside timing")
    parser.add_argument("--verify-recovery", action="store_true",
                        help="also check native receipts and recovery after interface, documentation and linker failures outside timing")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("incremental native watch requires Linux")
    with tempfile.TemporaryDirectory(prefix="crank-watch-benchmark-") as directory:
        report = benchmark(Path(directory), samples=args.samples, lines=args.lines, modules=args.modules,
                           recovery=args.verify_recovery, linked=args.profile_linked)
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{report['source_lines']} lines, {report['worker_modules']} workers, "
          f"{report['parity_comparisons']} matching build pairs")
    if args.verify_recovery:
        print("Untimed checks passed for build receipts, stale caller E108, broken item link E821, link failure, repair and reversal")
    if args.profile_linked:
        print("Separate verified saves, actual linker driver calls (fresh / incremental)")
        for case, record in report["profiled_linked"].items():
            calls = [record["stages"][name]["link_driver"]["calls"] for name in ARMS]
            print(f"{case:>22} {calls[0]} / {calls[1]}")
            if case.startswith("foreign_"):
                for name in ARMS:
                    window = record["stages"][name]["link_and_identity"]
                    overlap = window["overlap_ns"]
                    duration = "unmeasured" if overlap is None else f"{overlap / 1e6:.2f} ms"
                    print(f"{name:>22} {window['trace_mode']} query, overlap {duration}, "
                          f"window {window['inclusive_ns'] / 1e6:.2f} ms")
    for arm in ARMS:
        rows = [sample[arm] for sample in report["samples"]]
        for field in CLOCKS:
            times = [row[field] for row in rows]
            print(f"{arm:>11} {field:>22} {median(times):8.2f} ms "
                  f"[{min(times):.2f}, {max(times):.2f}]")
    print("Separate verified warm save, inclusive ms (nested and overlapping)")
    print(f"{'Stage':>22} {'fresh':>10} {'incremental':>12}")
    profile = report["profiled_edit"]
    for stage in profile["fresh"]["stages"]:
        fresh, incremental = [profile[name]["stages"][stage] for name in ARMS]
        if fresh["calls"] or incremental["calls"]:
            print(f"{stage:>22} {fresh['inclusive_ns']/1e6:10.2f} {incremental['inclusive_ns']/1e6:12.2f}")


if __name__ == "__main__":
    main()
