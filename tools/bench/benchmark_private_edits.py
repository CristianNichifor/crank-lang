#!/usr/bin/env python3
"""Private edits against a module store that stays in memory: instructions, ms, memory, and the answers.

    python3 tools/bench/benchmark_private_edits.py
    python3 tools/bench/benchmark_private_edits.py --base ../other-tree --projects kv --json outputs/private-edits.json

A private edit changes function bodies of one module and nothing that an importer can see. The projects are
applications/kv, benchmarks/edit-reuse/workload and a generated one of 5,000 lines (benchmark_scalability.py)
by default. Use --projects formatter build_tool kv for the three application workloads.
Each has a process of its own, which does this:

1. cold: new stores check the project. The first one also fills the tables of the process.
2. no change: the last of these stores checks the same files again.
3. Each edit and its way back, --samples times.
4. Memory, by tracemalloc: what a new store holds after its first check, and after the first edit and its return.
5. Answers, not timed: the store takes every edit once more. Its warnings, here and in each sample above, must
   be those of the ordinary check of the whole program, which must find no fault; its interfaces must be those
   of a new store; and an edited module must have been checked again. Otherwise this ends with status 1.

--emit-c measures both trees through lowering, joining and emitting the C bundle in memory. All sampled
bundles must match fresh bytes. The untimed replay checks canonical IR after each edit and its reversal.
--profile-passes uses a separate replay to attribute check time to compiler passes. It verifies both
directions outside the profiler. With --emit-c, it also breaks and repairs each edited file off the clock.
--profile-bodies uses its own replay to count and time checker bodies by defining module.
Without --emit-c, one request ends after ModuleStore.check_modules. Process startup and explicit cyclic
collection between requests are outside the latency measurements. Instructions are user-space hardware
counts from perf_event_open for the compiler thread. If the event cannot run throughout any request, the
table omits counts for that tree and project. It shows the smallest complete count and median time with its range.

--base measures a second compiler tree on the same sources at the same path. The trees take turns, in the
other order in every second round. The ratio of times is that of the two medians of one round.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
import ctypes
from functools import partial
import gc
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import struct
import subprocess
import sys
import tempfile
import time
import tracemalloc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# These do not import the compiler: a worker takes it from the tree that it measures.
from tools.bench import benchmark_edit_reuse, benchmark_scalability, edit_stress  # noqa: E402
from tools.bench.edit_support import _emitted_bundle_sha256  # noqa: E402
from tools.profiling import map_body_trace, sort_by_trace  # noqa: E402

FORMAT = "crank.private-edits.v1"
COLD, NO_CHANGE = "cold", "no change"
KV_EDITS = {
    "main.crk": (("main.crk", "missing += 1\n", "missing += 2\n"),),
    "store.crk": (("store.crk", "if byte != 0 { return false }", "if 0 != byte { return false }"),),
    "commands.crk": (("commands.crk", "byte <= ' ' or byte == 127", "byte == 127 or byte <= ' '"),),
}
APP_EDITS = {
    "kv": KV_EDITS,
    "formatter": {"options.crk": (("options.crk", "word.len > 0 and", "word.len != 0 and"),)},
    "build_tool": {"messages.crk": (("messages.crk", "return word.len > 0", "return word.len != 0"),)},
}
# Those of edit_stress.py that change one body. The table of private-edit-design.md has the first four.
REUSE_EDITS = ("scalar-swap", "aggregate-body", "loop-constant", "local-rename", "fallible-body", "extra-statement")
PERF_EVENT_OPEN = {"x86_64": 298, "aarch64": 241}


def _application(name, folder):
    shutil.copytree(ROOT / "applications" / name, folder)
    return folder / "main.crk", APP_EDITS[name]


def _edit_reuse(folder):
    return benchmark_edit_reuse.prepare(folder), {name: edit_stress.EDITS[name][1] for name in REUSE_EDITS}


def _generated(folder):
    made = benchmark_scalability.generate_workload(folder, "private-edits", lines=5000, modules=8)
    value = (3 * 97 + benchmark_scalability.SEED) % 1009  # what the generator writes in the first row of worker3
    row = "let token_0: i32 = identity(i32, {})"
    return made.source, {"constant": (("worker3.crk", row.format(value), row.format(value + 1)),)}


PROJECTS = {name: partial(_application, name) for name in APP_EDITS}
PROJECTS.update({"edit-reuse": _edit_reuse, "generated": _generated})
DEFAULT_PROJECTS = ("kv", "edit-reuse", "generated")


def prepare(name, folder):
    """Write a project. An edit whose old text is not there exactly once is a ValueError."""
    entry, edits = PROJECTS[name](Path(folder))
    tree = {path.relative_to(entry.parent).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(entry.parent.rglob("*.crk"))}
    written = []
    for label, parts in edits.items():
        try: changed = edit_stress.apply(tree, parts)
        except (KeyError, ValueError) as error: raise ValueError(f"{name}, edit {label}: {error}") from None
        [file] = {part[0] for part in parts}
        written.append({"name": label, "file": file, "old": tree[file], "new": changed[file]})
    return {"project": name, "entry": str(entry), "edits": written}


class InstructionCounter:
    """User instructions of the compiler thread, only for fully scheduled intervals."""

    def __init__(self):
        self.fd = None
        self.unavailable = None
        number = PERF_EVENT_OPEN.get(platform.machine())
        if sys.platform != "linux" or number is None:
            self.unavailable = "perf_event_open: only on Linux, x86-64 and ARM64"
            return
        # PERF_COUNT_HW_INSTRUCTIONS, excluding kernel and hypervisor. Include
        # PERF_FORMAT_TOTAL_TIME_ENABLED and PERF_FORMAT_TOTAL_TIME_RUNNING.
        request = struct.pack("IIQQQQQ", 0, 112, 1, 0, 0, 3, 1 << 5 | 1 << 6).ljust(112, b"\0")
        opened = ctypes.CDLL(None, use_errno=True).syscall(number, ctypes.c_char_p(request), 0, -1, -1, 0)
        if opened < 0:
            self.unavailable = f"perf_event_open: {os.strerror(ctypes.get_errno())}"
        else:
            self.fd = opened

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def snapshot(self):
        if self.unavailable:
            return None
        try:
            return struct.unpack("QQQ", os.read(self.fd, 24))
        except (OSError, struct.error) as error:
            self.unavailable = f"perf_event_open read: {error}"
            return None

    def record(self, samples, before, after):
        if before is None or after is None:
            return
        count, enabled, running = (a - b for a, b in zip(after, before, strict=True))
        if enabled <= 0 or enabled != running:
            self.unavailable = "perf_event_open counter did not run throughout the request"
        elif count <= 0:
            self.unavailable = "perf_event_open counted no instructions"
        else:
            samples.append(count)


def shown(diagnostics):
    return [(d.token.file, d.issue()) for d in diagnostics]


def ordinary(entry):
    """(diagnostics, warnings) of the check of the whole program."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import compile_path
    from crank_lang.ir.ir import lower
    try:
        _, checker, diagnostics, _ = compile_path(entry)
        if not diagnostics: lower(checker)
    except Fault as fault: return shown(fault.diagnostics), []
    return shown(diagnostics), shown(checker.warnings)


@contextmanager
def _profile_bodies(project_root, compiler_root, map_checks=None, sort_checks=None):
    """Measure exclusive process CPU time in top-level body blocks."""
    from unittest.mock import patch

    from crank_lang.frontend.frontend import Checker

    original = Checker.block
    modules = {}
    nested_ns = []
    closure_specializations = set()

    def closure_body(checker, fn):
        if fn.attrs.get("closure"):
            return True  # lifted literal
        # The source checker records ref fn specializations in its instance
        # chains. Carry their identities across to the concrete checker.
        key = (fn.value, fn.token.file, fn.token.line, fn.token.col)
        if fn.value in checker.made_names:
            link = checker.chains.links.get(fn.value)
            if link is not None and link.template in checker.closure_templates:
                closure_specializations.add(key)
        return key in closure_specializations

    def defining_module(file):
        path = Path(file)
        if path.is_relative_to(project_root):
            return path.relative_to(project_root).as_posix()
        if path.is_relative_to(compiler_root):
            return "<compiler>/" + path.relative_to(compiler_root).as_posix()
        return str(file)

    def block(checker, body, iteration_root=None):
        fn = checker.current
        # The checker also calls block() for branches, loops, and speculative
        # closure inference. Only the complete declaration body counts.
        if fn is None or body is not fn.children:
            return original(checker, body, iteration_root)
        stage = "concrete" if checker._lowered else "source"
        closure = closure_body(checker, fn)
        # Snapshot outside the body clock. All checks still run, including
        # any duplicate requests and instances with identical inputs.
        instance = fn.attrs.get("specialization_identity")
        trace = (map_checks is not None and stage == "concrete" and instance is not None
                 and defining_module(fn.token.file) == "<compiler>/core/map.crk")
        if trace: before = map_body_trace.fingerprint(fn)
        nested_ns.append(0)
        start = time.process_time_ns()
        try:
            return original(checker, body, iteration_root)
        finally:
            elapsed = time.process_time_ns() - start
            exclusive = elapsed - nested_ns.pop()
            if nested_ns:
                nested_ns[-1] += elapsed
            module = defining_module(fn.token.file)
            stages = modules.setdefault(module, {})
            row = stages.setdefault(stage, dict(
                checks=0, cpu_ns=0, closure_checks=0, closure_cpu_ns=0))
            row["checks"] += 1
            row["cpu_ns"] += exclusive
            if trace:
                map_checks.append({"instance": instance, "function": fn.value, "cpu_ns": exclusive,
                                   "before": before, "after": map_body_trace.fingerprint(fn),
                                   "allocating": fn.value in checker.allocating})
            if closure:
                row["closure_checks"] += 1
                row["closure_cpu_ns"] += exclusive
                if sort_checks is not None and stage == "source" and module == "<compiler>/core/sort_by.crk":
                    sort_checks.append(dict(operation="body", function=fn.value, cpu_ns=exclusive))

    with patch.object(Checker, "block", block), sort_by_trace.observe(sort_checks, compiler_root):
        yield modules


@contextmanager
def _module_scopes(store, profiler):
    """Split the module request in the isolated pass replay of both trees.

    Install outside the request clock. Nested checks, including dependency
    visits under _current, are subtracted by CompilerProfiler.
    """
    from unittest.mock import patch

    from crank_lang.incremental.module_unit import CheckedModule

    def measured(method, label):
        def run(*args, **kwargs):
            with profiler.scope(label):
                return method(*args, **kwargs)
        return run

    with ExitStack() as stack:
        for owner, name, label in (
            (store, "_start", "module setup"),
            (store, "_read", "source and import resolution"),
            (store, "_text", "source bytes and digest"),
            (store, "_parse", "module syntax"),
            (store, "_follow", "import targets"),
            (store, "_current", "dependency validation"),
            (store, "_check", "module recheck"),
            (store.unit_type, "discover", "unit discovery"),
            (store.unit_type, "_own_names", "local declaration mentions"),
            (store.unit_type, "_take_imports", "imported declaration copies"),
            (CheckedModule, "reads_the_same", "interface comparison"),
            (CheckedModule, "check", "unit preparation"),
            (CheckedModule, "_declare", "interface declarations"),
            (CheckedModule, "_infer", "interface inference"),
            (CheckedModule, "keep", "interface retention"),
            (store, "finished", "program rules and warnings"),
        ):
            stack.enter_context(patch.object(owner, name, measured(getattr(owner, name), label)))
        yield


def _timed_request(request, store, counter):
    """Keep the original elapsed and instruction windows inside the process clock."""
    cpu_start = time.process_time_ns()
    before, began = counter.snapshot(), time.perf_counter_ns()
    found, result = request(store)
    ended, after = time.perf_counter_ns(), counter.snapshot()
    cpu_end = time.process_time_ns()
    return found, result, before, after, ended - began, cpu_end - cpu_start


def measure(config):
    """One project in this process, with the compiler that it imports."""
    from crank_lang.incremental.module_cache import differences
    from crank_lang.incremental.module_store import ModuleStore

    entry, edits, samples = Path(config["entry"]), config["edits"], config["samples"]
    requests, answers, failures = {}, {}, []

    # --collection off: a request runs as the `crank` command does, without cyclic collection.
    # --keep-lowered: the candidate keeps the lowered modules (incremental/program_join.py); the join is not in a request.
    collects = config.get("collection", "on") == "on"
    emitting = config.get("emit_c", False)
    keeping = emitting or config.get("keep_lowered", False)
    if keeping:
        from crank_lang.incremental import program_join
    if emitting:
        from crank_lang.incremental import module_c

    def new():
        store = ModuleStore(entry)
        if keeping: program_join.keep(store)
        if emitting: module_c.keep(store)
        return store

    def request(store):
        found = program_join.check_program(store) if keeping else store.check_modules()
        return found, module_c.emit(store) if emitting else None

    def write(edit, text): (entry.parent / edit["file"]).write_text(edit[text], encoding="utf-8")

    def bundle(result):
        if result is None: return None
        return _emitted_bundle_sha256(result.source, result.manifest, result.native_header,
                                      result.native_modules, result.native_entry)

    def answer(label, state, found, result):
        answers.setdefault(state, []).append((label, shown(found.diagnostics), shown(found.warnings), bundle(result)))

    def ask(store, label, state, edited=None):
        gc.collect()
        was_enabled = gc.isenabled()
        if not collects: gc.disable()
        try:
            found, result, before, after, elapsed, cpu = _timed_request(request, store, counter)
            # Reclaim cycles left by this request before re-enabling automatic collection.
            collection_start = time.perf_counter_ns()
            gc.collect()
            collected = time.perf_counter_ns() - collection_start
        finally:
            if was_enabled: gc.enable()
        row = requests.setdefault(label, {"instructions": [], "ms": [], "cpu_ms": [], "collection_ms": [],
                                          "rechecked": [], "modules": len(store.modules)})
        counter.record(row["instructions"], before, after)
        row["ms"].append(elapsed / 1e6)
        row["cpu_ms"].append(cpu / 1e6)
        row["collection_ms"].append(collected / 1e6)
        rechecked(found, label, row, edited)
        answer(label, state, found, result)

    def rechecked(found, label, row, edited):
        names = [path.relative_to(entry.parent).as_posix() if path.is_relative_to(entry.parent) else path.name for path in map(Path, found.modules)]
        if names not in row["rechecked"]: row["rechecked"].append(names)
        if edited is not None and edited not in names: failures.append(f"{label}: {edited} was not checked again")

    with closing(InstructionCounter()) as counter:
        for _ in range(samples):
            store = new()
            ask(store, COLD, "original")
        for _ in range(samples): ask(store, NO_CHANGE, "original")
        for edit in edits:
            for _ in range(samples):
                for text, state in (("new", edit["name"]), ("old", "original")):
                    write(edit, text)
                    ask(store, edit["name"], state, edit["file"])
    unavailable = counter.unavailable
    if unavailable:
        # Never compare a subset of a round with a complete round.
        for row in requests.values():
            row["instructions"].clear()

    gc.collect()
    tracemalloc.start()
    held = new()
    request(held)
    gc.collect()
    memory = {"after_cold_bytes": tracemalloc.get_traced_memory()[0]}
    if emitting:
        # Measure the high-water mark of retained data across every edit and reversal.
        retained = memory["by_edit"] = {}
        for edit in edits:
            retained[edit["name"]] = after = {}
            for text in ("new", "old"):
                write(edit, text)
                request(held)
                gc.collect()
                after[text] = tracemalloc.get_traced_memory()[0]
        memory["after_edit_bytes"] = max(value for states in retained.values() for value in states.values())
    else:
        for text in ("new", "old"):  # tracing makes a check several times slower
            write(edits[0], text)
            request(held)
        gc.collect()
        memory["after_edit_bytes"] = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()

    references = {}

    def verify(store, state, found, result, label="answers"):
        answer(label, state, found, result)
        if state not in references:
            diagnostics, warnings = ordinary(entry)
            if diagnostics: failures.append(f"{state}: the ordinary check finds {diagnostics[0][1]['code']}")
            reference_c = bundle(module_c.clean(store)) if emitting and not diagnostics else None
            references[state] = diagnostics, warnings, reference_c
        diagnostics, warnings, reference_c = references[state]
        if emitting:
            if result is None:
                failures.append(f"{state}: the module store produced no C bundle")
            else:
                ir = program_join.lowered_program(store)
                try: program_join.verify(store, ir)
                except RuntimeError as error: failures.append(f"{state}: {error}")
        # A new store keeps nothing, and numbers the copies of generic functions in its table of calls otherwise.
        failures.extend(f"{state}: {Path(path).name}, {name}: {part} differs from a new store" for path, name, part in differences(store)
                        if not (keeping and name == "calls"))
        for label, issues, checked, emitted in answers[state]:
            if issues != diagnostics:
                failures.append(f"{state}: the diagnostics of request {label} are not those of the ordinary check")
            if checked != warnings:
                failures.append(f"{state}: the warnings of request {label} are not those of the ordinary check")
            if emitting and (emitted is None or emitted != reference_c):
                failures.append(f"{state}: the C bundle of request {label} differs from a fresh compilation")

    def profile_request(edit, text, state):
        from crank_lang.support.compiler_profile import CompilerProfiler, phase

        gc.collect()
        was_enabled = gc.isenabled()
        if not collects: gc.disable()
        try:
            with CompilerProfiler() as profiler:
                with _module_scopes(store, profiler), phase("module request"):
                    found = program_join.check_program(store) if keeping else store.check_modules()
                result = None
                if emitting:
                    with phase("C emission"): result = module_c.emit(store)
        finally:
            if was_enabled: gc.enable()
        verify(store, state, found, result, label=f"pass profile {edit['name']} {text}")
        return {"direction": text, "events": profiler.events, "counters": profiler.counters}

    # Timings and retained memory are complete. Replay verification on a fresh
    # store to observe the first store.crk edit before the normal repeat profile.
    trace_first = emitting and config.get("project") == "kv" and config.get("profile_passes")
    first_store_pass = None
    if trace_first:
        store = new()
    verify(store, "original", *request(store))
    for edit in edits:
        write(edit, "new")
        if trace_first and edit["name"] == "store.crk":
            first_store_pass = profile_request(edit, "new", edit["name"])
        else:
            verify(store, edit["name"], *request(store))
        write(edit, "old")
        if emitting: verify(store, "original", *request(store))
    if not emitting: verify(store, "original", *request(store))

    phases = {}
    if config.get("profile_passes", False):
        for edit in edits:
            rows = phases[edit["name"]] = []
            for text, state in (("new", edit["name"]), ("old", "original")):
                write(edit, text)
                rows.append(profile_request(edit, text, state))

        # A failed check must suppress emission, and the next valid edit must
        # reproduce its fresh output. Keep this recovery sequence out of timings.
        if emitting:
            for edit in edits:
                name = edit["name"]
                try:
                    path = entry.parent / edit["file"]
                    path.write_text(edit["new"] + "\nfn unfinished( {\n", encoding="utf-8")
                    broken = store.check()
                    diagnostics, warnings = ordinary(entry)
                    if not diagnostics or shown(broken.diagnostics) != diagnostics or shown(broken.warnings) != warnings:
                        failures.append(f"{name}: broken source diagnostics differ from the ordinary check")
                    if module_c.emit(store) is not None:
                        failures.append(f"{name}: emitted C after a failed check")
                    write(edit, "new")
                    verify(store, name, *request(store), label="repair")
                finally:
                    write(edit, "old")
    measured = {"requests": requests, "memory": memory, "passes": phases, "counter_unavailable": unavailable}
    if first_store_pass is not None:
        measured["first_store_pass"] = first_store_pass
    if config.get("profile_bodies", False):
        from crank_lang.frontend import frontend

        body_checks = measured["body_checks"] = {}
        compiler_root = Path(frontend.__file__).resolve().parents[2]
        profiled = new()
        request(profiled)
        for edit in edits:
            rows = body_checks[edit["name"]] = []
            trace_store = emitting and config.get("project") == "kv" and edit["file"] == "store.crk"
            for direction, state in (("new", edit["name"]), ("old", "original")):
                write(edit, direction)
                gc.collect()
                was_enabled = gc.isenabled()
                if not collects: gc.disable()
                try:
                    checks = [] if trace_store else None
                    callbacks = [] if trace_store else None
                    with _profile_bodies(entry.parent, compiler_root, checks, callbacks) as modules:
                        found, result = request(profiled)
                finally:
                    if was_enabled: gc.enable()
                verify(profiled, state, found, result, label="body profile")
                if trace_store and result is not None and not found.diagnostics:
                    module = profiled.modules[entry.parent / edit["file"]]
                    measured.setdefault("map_body_trace", {})[direction] = map_body_trace.snapshot(module, checks)
                    measured.setdefault("sort_by_trace", {})[direction] = callbacks
                rows.append({"direction": direction, "file": edit["file"], "modules": dict(sorted(modules.items()))})

    return {**measured, "answers_compared": sum(map(len, answers.values())), "failures": list(dict.fromkeys(failures))}


def worker(config):
    """measure() with the compiler of config["tree"]."""
    tree = Path(config["tree"])
    sys.path.insert(0, str(tree))
    import crank_lang
    if not Path(crank_lang.__path__[0]).resolve().is_relative_to(tree): raise RuntimeError(f"the compiler does not come from {tree}")
    return measure(config)


def _launch(tree, prepared, samples, scratch, options=None):
    config, result = scratch / "config.json", scratch / "result.json"
    config.write_text(json.dumps({**prepared, **(options or {}), "tree": str(tree), "samples": samples, "result": str(result)}))
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PYTHON")}
    # Nothing is written into the trees.
    environment |= {"PYTHONHASHSEED": "0", "PYTHONPYCACHEPREFIX": str(scratch / "pyc")}
    done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker", str(config)], env=environment, cwd=scratch,
                          stderr=subprocess.PIPE, text=True)
    if done.returncode: raise RuntimeError(f"{prepared['project']} with {tree}: {done.stderr.strip()}")
    return json.loads(result.read_text())


def _commit(tree):
    done = subprocess.run(["git", "-C", str(tree), "describe", "--always", "--dirty", "--abbrev=12", "--exclude=*"], capture_output=True, text=True)
    return done.stdout.strip() or None


def run(trees, projects, samples, rounds, collection="on", keep_lowered=False, *, emit_c=False, profile_passes=False,
        profile_bodies=False):
    """Every arm sees the same files at the same path. --keep-lowered alone applies to the candidate."""
    report = {"format": FORMAT, "trees": {arm: {"path": str(tree), "commit": _commit(tree)} for arm, tree in trees.items()},
              "samples": samples, "rounds": rounds, "collection": collection, "keep_lowered": keep_lowered or emit_c,
              "emit_c": emit_c, "profile_passes": profile_passes, "python": platform.python_version(), "machine": platform.machine(),
              "load_at_start": os.getloadavg() if hasattr(os, "getloadavg") else None, "projects": {}, "failures": []}
    if profile_bodies:
        report["profile_bodies"] = True
    with tempfile.TemporaryDirectory(prefix="private-edits-") as folder:
        folder = Path(folder).resolve()
        # All of them before the first measurement: a stale edit is known at once.
        prepared = {name: prepare(name, folder / name) for name in projects}
        for name in projects:
            found = report["projects"][name] = {arm: [] for arm in trees}
            for turn in range(rounds):
                for position, arm in enumerate(list(trees)[::-1 if turn % 2 else 1], 1):
                    result = _launch(trees[arm], prepared[name], samples, folder,
                                     {"collection": collection, "keep_lowered": keep_lowered and arm == "candidate",
                                      "emit_c": emit_c, "profile_passes": profile_passes,
                                      "profile_bodies": profile_bodies})
                    result["round"] = turn + 1
                    result["position"] = position
                    found[arm].append(result)
                    report["failures"] += [f"{name}, {arm}, round {turn + 1}: {failure}" for failure in result["failures"]]
    return report


def summary(results, label):
    """One request over all rounds of one tree."""
    rows = [result["requests"][label] for result in results]
    counts, times = ([value for row in rows for value in row[key]] for key in ("instructions", "ms"))
    return {"instructions": min(counts) if len(counts) == len(times) and counts else None, "ms": median(times), "ms_range": (min(times), max(times)),
            "rechecked": max((names for row in rows for names in row["rechecked"]), key=len), "modules": rows[0]["modules"]}


def _millions(count): return "n/a" if count is None else f"{count / 1e6:,.1f}"


def _ratio(value): return f"{(value - 1) * 100:+.1f}%"


def _files(row):
    names = f": {', '.join(row['rechecked'])}" if 0 < len(row["rechecked"]) <= 3 else ""
    return f"{len(row['rechecked'])} of {row['modules']}{names}"


def describe_passes(report):
    """Show the largest costs for each direction without counting child phases twice."""
    lines = []
    for project, trees in report["projects"].items():
        for arm, runs in trees.items():
            for number, run in enumerate(runs, 1):
                for edit, profiles in run.get("passes", {}).items():
                    for profile in profiles:
                        costs = {}
                        for event in profile["events"]:
                            phase = event["phase"]
                            costs[phase] = costs.get(phase, 0) + event["exclusive_ns"]
                        if not costs:
                            continue
                        largest = sorted(costs, key=costs.get, reverse=True)[:3]
                        shown = ", ".join(f"{key} {costs[key] / 1e6:.1f}" for key in largest)
                        direction = {"new": "edit", "old": "undo"}[profile["direction"]]
                        lines.append(f"| {project} | {arm} | {number} | {edit} | {direction} | {shown} |")
    if not lines:
        return []
    return ["", "Largest exclusive phase times in the separate instrumented replay (ms).", "",
            "| Project | Tree | Round | File | Direction | Top three phases |",
            "| --- | --- | ---: | --- | --- | --- |", *lines, ""]


def _body_costs(modules, file, stage):
    local = modules.get(file, {}).get(stage, {})
    others = {name: stages[stage] for name, stages in modules.items() if name != file and stage in stages}
    checks = sum(row["checks"] for row in others.values())
    cpu = sum(row["cpu_ns"] for row in others.values())
    closures = sum(row["closure_cpu_ns"] for row in others.values())
    top = max(others, key=lambda name: others[name]["cpu_ns"], default=None)
    costliest = f"`{top}` ({others[top]['cpu_ns'] / 1e6:.3f})" if top else "—"
    return (f"{local.get('checks', 0)} | {local.get('cpu_ns', 0) / 1e6:.3f} | "
            f"{checks} | {cpu / 1e6:.3f} | {closures / 1e6:.3f} | {costliest}")


def describe_bodies(report):
    """Expose the cost of checking definitions outside the edited file, including specializations."""
    lines = []
    for project, trees in report["projects"].items():
        for arm, runs in trees.items():
            for turn, run in enumerate(runs, 1):
                for edit, profiles in run.get("body_checks", {}).items():
                    for profile in profiles:
                        # Old reports lack the file. An edit label need not be a path.
                        if "file" not in profile: continue
                        direction = {"new": "edit", "old": "undo"}[profile["direction"]]
                        for stage in ("source", "concrete"):
                            costs = _body_costs(profile["modules"], profile["file"], stage)
                            lines.append(f"| {project} | {arm} | {turn} | {edit} | {direction} | {stage} | {costs} |")
    if not lines:
        return []
    return ["", "Body checks by defining module in the separate CPU replay. Times are exclusive. "
            "Other files include libraries. Closure time is part of the other files' total.", "",
            "| Project | Tree | Round | Change | Direction | Checker | Edited checks | Edited ms | "
            "Other checks | Other ms | Other closure ms | Costliest other file (ms) |",
            "| --- | --- | ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |", *lines, ""]


def describe(report):
    arms = list(report["trees"])
    lines = [f"{arm}: {tree['path']} at {tree['commit'] or 'an unknown commit'}" for arm, tree in report["trees"].items()] + [""]
    if len(arms) == 1:
        lines += ["| Project | Request | M instructions | ms, median (range) | Modules rechecked |", "| --- | --- | ---: | ---: | --- |"]
    else:
        lines += ["| Project | Request | Base, M instructions | Candidate | Change | Base, ms | Candidate, ms | Paired change in ms (range) | Modules rechecked |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    retained = "Peak after edits and reversals" if report.get("emit_c") else "After an edit and its return"
    memory = ["", f"| Project | Tree | Held after the first check, MB | {retained}, MB |", "| --- | --- | ---: | ---: |"]
    for name, found in report["projects"].items():
        for label in found[arms[0]][0]["requests"]:
            rows = [summary(found[arm], label) for arm in arms]
            files = " / ".join(dict.fromkeys(map(_files, rows)))
            if len(rows) == 1:
                low, high = rows[0]["ms_range"]
                lines.append(f"| {name} | {label} | {_millions(rows[0]['instructions'])} | {rows[0]['ms']:.0f} ({low:.0f}-{high:.0f}) | {files} |")
                continue
            base, candidate = rows
            change = "n/a" if None in (base["instructions"], candidate["instructions"]) else _ratio(candidate["instructions"] / base["instructions"])
            paired = [median(two["requests"][label]["ms"]) / median(one["requests"][label]["ms"]) for one, two in zip(*found.values(), strict=True)]
            lines.append(f"| {name} | {label} | {_millions(base['instructions'])} | {_millions(candidate['instructions'])} | {change} | {base['ms']:.0f} "
                         f"| {candidate['ms']:.0f} | {_ratio(median(paired))} ({_ratio(min(paired))} to {_ratio(max(paired))}) | {files} |")
        for arm in arms:
            cold, edited = (max(result["memory"][key] for result in found[arm]) for key in ("after_cold_bytes", "after_edit_bytes"))
            memory.append(f"| {name} | {arm} | {cold / 1e6:.2f} | {edited / 1e6:.2f} |")
    results = [result for found in report["projects"].values() for rows in found.values() for result in rows]
    notes = [f"No instruction counts: {reason}" for reason in dict.fromkeys(result["counter_unavailable"] for result in results) if reason]
    verified = "ordinary check and fresh C emission" if report.get("emit_c") else "ordinary check"
    verdict = [f"FAILED {failure}" for failure in report["failures"]] or [
        f"Answers: all {sum(result['answers_compared'] for result in results)} match the {verified}."]
    return "\n".join([*lines, *memory, "", *notes, *verdict, *describe_passes(report), *describe_bodies(report),
                      *map_body_trace.describe(report), *sort_by_trace.describe(report)])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--projects", nargs="+", choices=PROJECTS, default=list(DEFAULT_PROJECTS))
    parser.add_argument("--samples", type=int, default=3, help="cold checks, requests without a change, and round trips of each edit (default 3)")
    parser.add_argument("--base", type=Path, help="a second compiler tree to compare with")
    parser.add_argument("--candidate", type=Path, default=ROOT, help="the compiler tree to measure (default: this one)")
    parser.add_argument("--rounds", type=int, help="processes for each tree and project (default 1, with --base 2)")
    parser.add_argument("--json", type=Path, help="write every sample to this file")
    parser.add_argument("--collection", choices=("on", "off"), default="on",
                        help="off: no cyclic collection inside a request, as the crank command checks and builds (default on)")
    parser.add_argument("--keep-lowered", action="store_true", help="the candidate keeps the lowered modules (program_join.py)")
    parser.add_argument("--emit-c", action="store_true", help="both trees keep lowered modules and emit hosted C")
    parser.add_argument("--profile-passes", action="store_true", help="record pass timings from a separate replay in the JSON report")
    parser.add_argument("--profile-bodies", action="store_true", help="record body checks by defining module and checker stage in the JSON report")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker is not None:
        config = json.loads(args.worker.read_text())
        Path(config["result"]).write_text(json.dumps(worker(config)))
        return 0
    rounds = args.rounds if args.rounds is not None else 2 if args.base else 1
    if args.samples < 1 or rounds < 1: parser.error("--samples and --rounds must be positive")
    trees = {**({"base": args.base.resolve()} if args.base else {}), "candidate": args.candidate.resolve()}
    for tree in trees.values():
        if not (tree / "crank_lang/incremental/module_store.py").is_file(): parser.error(f"{tree} has no module store")
    if args.profile_passes and args.json is None: parser.error("--profile-passes requires --json")
    if args.profile_bodies and args.json is None: parser.error("--profile-bodies requires --json")
    try:
        report = run(trees, list(dict.fromkeys(args.projects)), args.samples, rounds, args.collection, args.keep_lowered,
                     emit_c=args.emit_c, profile_passes=args.profile_passes, profile_bodies=args.profile_bodies)
    except (RuntimeError, ValueError) as error:
        print(f"benchmark_private_edits: {error}", file=sys.stderr)
        return 1
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=1) + "\n")
    print(describe(report))
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
