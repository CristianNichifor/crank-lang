#!/usr/bin/env python3
"""Private edits against a module store that stays in memory: instructions, ms, memory, and the answers.

    python3 tools/bench/benchmark_private_edits.py
    python3 tools/bench/benchmark_private_edits.py --base ../other-tree --projects kv --json outputs/private-edits.json

A private edit changes function bodies of one module and nothing that an importer can see. The projects are
applications/kv, benchmarks/edit-reuse/workload and a generated one of 5,000 lines (benchmark_scalability.py).
Each has a process of its own, which does this:

1. cold: new stores check the project. The first one also fills the tables of the process.
2. no change: the last of these stores checks the same files again.
3. Each edit and its way back, --samples times.
4. Memory, by tracemalloc: what a new store holds after its first check, and after the first edit and its return.
5. Answers, not timed: the store takes every edit once more. Its warnings, here and in each sample above, must
   be those of the ordinary check of the whole program, which must find no fault; its interfaces must be those
   of a new store; and an edited module must have been checked again. Otherwise this ends with status 1.

One request is ModuleStore.check_modules: it reads, checks, lowers and analyses. It emits no C, and process
start is not in it. Instructions are those of the process in user space, from perf_event_open; without it there
are only times. The table shows the smallest count, and the median time with its range. Counts are the evidence;
times depend on the machine and its load.

--base measures a second compiler tree on the same sources at the same path. The trees take turns, in the
other order in every second round. The ratio of times is that of the two medians of one round.
"""
from __future__ import annotations

import argparse
import ctypes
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

FORMAT = "crank.private-edits.v1"
COLD, NO_CHANGE = "cold", "no change"
KV_EDITS = {
    "main.crk": (("main.crk", "missing += 1\n", "missing += 2\n"),),
    "store.crk": (("store.crk", "if byte != 0 { return false }", "if 0 != byte { return false }"),),
    "commands.crk": (("commands.crk", "byte <= ' ' or byte == 127", "byte == 127 or byte <= ' '"),),
}
# Those of edit_stress.py that change one body. The table of private-edit-design.md has the first four.
REUSE_EDITS = ("scalar-swap", "aggregate-body", "loop-constant", "local-rename", "fallible-body", "extra-statement")
PERF_EVENT_OPEN = {"x86_64": 298, "aarch64": 241}


def _kv(folder):
    shutil.copytree(ROOT / "applications/kv", folder)
    return folder / "main.crk", KV_EDITS


def _edit_reuse(folder):
    return benchmark_edit_reuse.prepare(folder), {name: edit_stress.EDITS[name][1] for name in REUSE_EDITS}


def _generated(folder):
    made = benchmark_scalability.generate_workload(folder, "private-edits", lines=5000, modules=8)
    value = (3 * 97 + benchmark_scalability.SEED) % 1009  # what the generator writes in the first row of worker3
    row = "let token_0: i32 = identity(i32, {})"
    return made.source, {"constant": (("worker3.crk", row.format(value), row.format(value + 1)),)}


PROJECTS = {"kv": _kv, "edit-reuse": _edit_reuse, "generated": _generated}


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


def counter():
    """(read, None), where read() is the user-space instructions of this thread; or (None, the reason)."""
    number = PERF_EVENT_OPEN.get(platform.machine())
    if sys.platform != "linux" or number is None: return None, "perf_event_open: only on Linux, x86-64 and ARM64"
    # Instructions of the hardware, without the kernel and the hypervisor.
    request = struct.pack("IIQQQQQ", 0, 112, 1, 0, 0, 0, 1 << 5 | 1 << 6).ljust(112, b"\0")
    opened = ctypes.CDLL(None, use_errno=True).syscall(number, ctypes.c_char_p(request), 0, -1, -1, 0)
    if opened < 0: return None, f"perf_event_open: {os.strerror(ctypes.get_errno())}"
    def read(): return struct.unpack("Q", os.read(opened, 8))[0]
    if read() == 0: return None, "perf_event_open counted no instructions"
    return read, None


def shown(diagnostics):
    return [[d.code, d.message, d.token.file, d.token.line, d.token.col, d.hint] for d in diagnostics]


def ordinary(entry):
    """(diagnostics, warnings) of the check of the whole program."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import compile_path
    from crank_lang.ir.ir import lower
    try:
        _, checker, diagnostics, _ = compile_path(entry)
        if not diagnostics: lower(checker)
    except Fault as fault: return shown([fault.diagnostic]), []
    return shown(diagnostics), shown(checker.warnings)


def measure(config):
    """One project in this process, with the compiler that it imports."""
    from crank_lang.incremental.module_cache import differences
    from crank_lang.incremental.module_store import ModuleStore

    entry, edits, samples = Path(config["entry"]), config["edits"], config["samples"]
    read, unavailable = counter()
    requests, answers, failures = {}, {}, []  # answers: state of the files -> [(request, warnings), ...]

    # --collection off: a request runs as the `crank` command does, without cyclic collection.
    # --keep-lowered: the candidate keeps the lowered modules (incremental/program_join.py); the join is not in a request.
    collects, keeping = config.get("collection", "on") == "on", config.get("keep_lowered", False)
    if keeping: from crank_lang.incremental import program_join

    def new(): return program_join.keep(ModuleStore(entry)) if keeping else ModuleStore(entry)
    def request(store): return program_join.check_program(store) if keeping else store.check_modules()
    def write(edit, text): (entry.parent / edit["file"]).write_text(edit[text], encoding="utf-8")

    def ask(store, label, state, edited=None):
        gc.collect()
        if not collects: gc.disable()
        try:
            before, began = read and read(), time.perf_counter_ns()
            found = request(store)
            ended, after = time.perf_counter_ns(), read and read()
        finally: gc.enable()
        row = requests.setdefault(label, {"instructions": [], "ms": [], "rechecked": [], "modules": len(store.modules)})
        if read: row["instructions"].append(after - before)
        row["ms"].append((ended - began) / 1e6)
        rechecked(found, label, row, edited)
        answers.setdefault(state, []).append((label, shown(found.warnings)))

    def rechecked(found, label, row, edited):
        names = [path.relative_to(entry.parent).as_posix() if path.is_relative_to(entry.parent) else path.name for path in map(Path, found.modules)]
        if names not in row["rechecked"]: row["rechecked"].append(names)
        if edited is not None and edited not in names: failures.append(f"{label}: {edited} was not checked again")

    for _ in range(samples):
        store = new()
        ask(store, COLD, "original")
    for _ in range(samples): ask(store, NO_CHANGE, "original")
    for edit in edits:
        for _ in range(samples):
            for text, state in (("new", edit["name"]), ("old", "original")):
                write(edit, text)
                ask(store, edit["name"], state, edit["file"])

    gc.collect()
    tracemalloc.start()
    held = new()
    request(held)
    gc.collect()
    memory = {"after_cold_bytes": tracemalloc.get_traced_memory()[0]}
    for text in ("new", "old"):  # one edit: tracing makes a check several times slower
        write(edits[0], text)
        request(held)
    gc.collect()
    memory["after_edit_bytes"] = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()

    def verify(state):
        answers.setdefault(state, []).append(("answers", shown(request(store).warnings)))
        diagnostics, warnings = ordinary(entry)
        if diagnostics: failures.append(f"{state}: the ordinary check finds {diagnostics[0][:2]}")
        for label in sorted({label for label, found in answers[state] if found != warnings}):
            failures.append(f"{state}: the warnings of request {label} are not those of the ordinary check")
        # A new store keeps nothing, and numbers the copies of generic functions in its table of calls otherwise.
        failures.extend(f"{state}: {Path(path).name}, {name}: {part} differs from a new store" for path, name, part in differences(store)
                        if not (keeping and name == "calls"))

    verify("original")
    for edit in edits:
        write(edit, "new")
        verify(edit["name"])
        write(edit, "old")
    verify("original")
    return {"requests": requests, "memory": memory, "counter_unavailable": unavailable,
            "answers_compared": sum(map(len, answers.values())), "failures": list(dict.fromkeys(failures))}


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


def run(trees, projects, samples, rounds, collection="on", keep_lowered=False):
    """trees: {arm: folder}. Every arm sees the same files at the same path. keep_lowered holds for the candidate alone."""
    report = {"format": FORMAT, "trees": {arm: {"path": str(tree), "commit": _commit(tree)} for arm, tree in trees.items()},
              "samples": samples, "rounds": rounds, "collection": collection, "keep_lowered": keep_lowered, "python": platform.python_version(), "machine": platform.machine(),
              "load_at_start": os.getloadavg() if hasattr(os, "getloadavg") else None, "projects": {}, "failures": []}
    with tempfile.TemporaryDirectory(prefix="private-edits-") as folder:
        folder = Path(folder).resolve()
        # All of them before the first measurement: a stale edit is known at once.
        prepared = {name: prepare(name, folder / name) for name in projects}
        for name in projects:
            found = report["projects"][name] = {arm: [] for arm in trees}
            for turn in range(rounds):
                for arm in list(trees)[::-1 if turn % 2 else 1]:
                    result = _launch(trees[arm], prepared[name], samples, folder,
                                     {"collection": collection, "keep_lowered": keep_lowered and arm == "candidate"})
                    found[arm].append(result)
                    report["failures"] += [f"{name}, {arm}, round {turn + 1}: {failure}" for failure in result["failures"]]
    return report


def summary(results, label):
    """One request over all rounds of one tree."""
    rows = [result["requests"][label] for result in results]
    counts, times = ([value for row in rows for value in row[key]] for key in ("instructions", "ms"))
    return {"instructions": min(counts) if counts else None, "ms": median(times), "ms_range": (min(times), max(times)),
            "rechecked": max((names for row in rows for names in row["rechecked"]), key=len), "modules": rows[0]["modules"]}


def _millions(count): return "n/a" if count is None else f"{count / 1e6:,.1f}"


def _ratio(value): return f"{(value - 1) * 100:+.1f}%"


def _files(row):
    names = f": {', '.join(row['rechecked'])}" if 0 < len(row["rechecked"]) <= 3 else ""
    return f"{len(row['rechecked'])} of {row['modules']}{names}"


def describe(report):
    arms = list(report["trees"])
    lines = [f"{arm}: {tree['path']} at {tree['commit'] or 'an unknown commit'}" for arm, tree in report["trees"].items()] + [""]
    if len(arms) == 1:
        lines += ["| Project | Request | M instructions | ms, median (range) | Modules rechecked |", "| --- | --- | ---: | ---: | --- |"]
    else:
        lines += ["| Project | Request | Base, M instructions | Candidate | Change | Base, ms | Candidate, ms | Paired change in ms (range) | Modules rechecked |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    memory = ["", "| Project | Tree | Held after the first check, MB | After an edit and its return, MB |", "| --- | --- | ---: | ---: |"]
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
    verdict = [f"FAILED {failure}" for failure in report["failures"]] or [
        f"Answers: all {sum(result['answers_compared'] for result in results)} are those of the ordinary check."]
    return "\n".join([*lines, *memory, "", *notes, *verdict])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--projects", nargs="+", choices=PROJECTS, default=list(PROJECTS))
    parser.add_argument("--samples", type=int, default=3, help="cold checks, requests without a change, and round trips of each edit (default 3)")
    parser.add_argument("--base", type=Path, help="a second compiler tree to compare with")
    parser.add_argument("--candidate", type=Path, default=ROOT, help="the compiler tree to measure (default: this one)")
    parser.add_argument("--rounds", type=int, help="processes for each tree and project (default 1, with --base 2)")
    parser.add_argument("--json", type=Path, help="write every sample to this file")
    parser.add_argument("--collection", choices=("on", "off"), default="on",
                        help="off: no cyclic collection inside a request, as the crank command checks and builds (default on)")
    parser.add_argument("--keep-lowered", action="store_true", help="the candidate keeps the lowered modules (program_join.py)")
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
    try: report = run(trees, list(dict.fromkeys(args.projects)), args.samples, rounds, args.collection, args.keep_lowered)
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
