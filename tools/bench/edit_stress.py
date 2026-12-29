"""Differential stress for the legacy and module compilers on the edit-reuse workload.

A seed gives one schedule of edits: private bodies, interface changes, invalid
programs with their recovery, unchanged requests and random token edits. The
schedule holds complete file contents, so ``schedule.json`` replays a run.

Each worker process applies that schedule to the same source path, one worker
at a time:

* ``fresh`` compiles every state without a session. It is the reference.
* ``session`` and ``session+bundle`` keep one session for the whole schedule.
* ``module`` keeps a module store and records actual module reuse and fallback.
* ``cold`` starts a process for one state and makes one legacy session request.
* ``--scalar-exports`` adds a scalar C export to the entry for every arm and
  enables module support for it. The saved schedule retains both choices.
* ``--verify-module-compile`` also replays the schedule once with the inspectable
  module compiler and verifies joined IR against clean lowering. This separate
  worker contributes no timing or memory samples to the comparison.

A request must give the reference C bundle or diagnostic. A failed request
must leave the published state in place. The legacy bundle arm reuses a bundle
exactly when the sources equal the last successful request.
Workers never see each other's results, so a latency or memory reading holds
one compiler only. Latency covers compile plus C emission inside a warmed
process; it excludes process start, native compilation and linking.

    python3 tools/bench/edit_stress.py --output-dir outputs/edit-stress --seed 1 --steps 80
    python3 tools/bench/edit_stress.py --output-dir outputs/again --replay outputs/edit-stress/schedule.json
    python3 tools/bench/edit_stress.py --output-dir outputs/diamond --diamond
    python3 tools/bench/edit_stress.py --output-dir outputs/exports --scalar-exports --verify-module-compile

The fixed diamond schedule includes inspectable module verification. It
renames a public field with a same-size, same-time edit, repairs each caller
in turn, changes the shared layout and restores the original program.

The exit status is 1 when a check fails. The bundles of a mismatch are kept.
``--plant-stale STEP`` hides one edit from the sessions to show such a failure.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.bench import benchmark_edit_reuse as reuse

ROOT = Path(__file__).resolve().parents[2]
FORMAT = "crank.edit-stress.v1"
LEGACY_ARMS = reuse.ARMS
MODULE = "module"
MODULE_COMPILE = "module-compile"
ARMS = (*LEGACY_ARMS, MODULE)
FRESH = "fresh"
WRITE_MODES = ("in-place", "replace", "keep-times")
# name -> (kind, ((file, old, new), ...)). Every edit is a switch: any set of
# them is a valid program, so old texts are unique and never overlap. An old
# text of None creates the file.
EDITS = {
    "scalar-swap": ("private", (
        ("graph/parser.crk", "{ return byte == 32 or byte == 9 }",
         "{ return byte == 9 or byte == 32 }"),)),
    "aggregate-body": ("private", (
        ("report.crk", "Outcome.Scalar(value) { return value + 2 }",
         "Outcome.Scalar(value) { return value + 3 }"),)),
    "loop-constant": ("private", (
        ("pipeline/evaluator.crk", "mut digest: u64 = 17", "mut digest: u64 = 19"),)),
    "local-rename": ("private", (
        ("graph/analysis.crk", "let discarded = try buffer.pop(mut frames)",
         "let removed = try buffer.pop(mut frames)"),)),
    "fallible-body": ("private", (
        ("pipeline/driver.crk", "return (try evaluate(nodes)) + 4", "return (try evaluate(nodes)) + 5"),)),
    "extra-statement": ("private", (
        ("syntax/run.crk", "if result.ok { digest += 500000 }",
         "if result.ok { digest += 500000 }\n    digest += 0"),)),
    "moved-lines": ("private", (
        ("report.crk", "// Aggregate leaf module:", "//\n//\n// Aggregate leaf module:"),)),
    "comment-only": ("private", (
        ("syntax/lexer.crk", "// Scan bounded ASCII source", "// Scan  limited ASCII source"),)),
    "new-helper": ("private", (
        ("report.crk", "fn boxed(value: u64) -> u64 {",
         "fn wrapped(value: u64) -> u64 { return value % 1021 }\n\nfn boxed(value: u64) -> u64 {"),
        ("report.crk", "Outcome.Pair(sample) { return sample.id + sample",
         "Outcome.Pair(sample) { return wrapped(sample.id) + sample"))),
    "parameter": ("interface", (
        ("report.crk", "export fn weigh(outcome: Outcome) -> u64 {",
         "export fn weigh(outcome: Outcome, bias: u64) -> u64 {"),
        ("report.crk", "Outcome.Empty { return 1 }", "Outcome.Empty { return 1 + bias }"),
        ("report.crk", "weigh(move outcome)", "weigh(move outcome, 7)"),
        ("main.crk", "weigh(move first)", "weigh(move first, 7)"))),
    "record-field": ("interface", (
        ("report.crk", "pub type Sample { id: u64, weight: u64 }",
         "pub type Sample { id: u64, weight: u64, scale: u64 }"),
        ("report.crk", "Sample { id: value, weight: value % 7 }",
         "Sample { id: value, weight: value % 7, scale: 2 }"),
        ("report.crk", ".weight * 3", ".weight * 3 * sample.scale"))),
    "enum-variant": ("interface", (
        ("report.crk", "Bytes(Buffer(u8)) }", "Bytes(Buffer(u8)), Twice(u64) }"),
        ("report.crk", "Outcome.Bytes(bytes) { return bytes.len as u64 + 5 }",
         "Outcome.Bytes(bytes) { return bytes.len as u64 + 5 }\n"
         "        Outcome.Twice(value) { return value * 2 }"))),
    "generic-body": ("interface", (
        ("report.crk", "export fn identity(comptime T: Type, value: T) -> T { return value }",
         "export fn identity(comptime T: Type, value: T) -> T {\n"
         "    let copy = value\n    return copy\n}"),)),
    "error-text": ("interface", (
        ("pipeline/evaluator.crk", '"duplicate symbol"', '"symbol declared twice"'),)),
    "error-variant": ("interface", (
        ("report.crk", "pub error ReportError { include mem.Error }",
         'pub error ReportError { include mem.Error, Unused = "unused" }'),)),
    "renamed-export": ("interface", (
        ("graph/model.crk", "export fn node_count(", "export fn vertex_count("),
        ("graph/run.crk", "import model.{node_count,", "import model.{vertex_count,"),
        ("graph/run.crk", "= node_count(graph)", "= vertex_count(graph)"))),
    "new-module": ("interface", (
        ("extra.crk", None,
         "module workload.extra\nexport fn extra_digest(seed: u64) -> u64 { return seed % 97 }\n"),
        ("main.crk", "module workload.main\n",
         "module workload.main\nimport extra.{extra_digest}\n"),
        ("main.crk", "fixture(0)", "fixture(0) + extra_digest(graph)"))),
}
# name -> (expected code, edits). They apply on top of any set of EDITS. A new
# text of None deletes the file. No code means a source that is not UTF-8.
INVALID = {
    "syntax": ("E002", (("main.crk", "fn main() -> void {", "fn main( -> void {"),)),
    "initializer-type": ("E103", (("report.crk", "mut total: u64 = 0", "mut total: u64 = true"),)),
    "unknown-name": ("E101", (("main.crk", "(graph + syntax", "(graph + sintax"),)),
    "arity": ("E108", (("main.crk", "summarize(64)", "summarize()"),)),
    "missing-file": ("E202", (("graph/analysis.crk", "", None),)),
    "missing-export": ("E204", (("graph/run.crk", "{has_cycle,", "{has_loop,"),)),
    "moved-twice": ("E160", (
        ("pipeline/driver.crk", "    let nodes = try parse_owned(move tokens)\n",
         "    let nodes = try parse_owned(move tokens)\n"
         "    let again = try parse_owned(move tokens)\n"),)),
    "live-borrow": ("E172", (
        ("report.crk", "export fn summarize(",
         "fn conflicted() -> u64 {\n    mut table = [2]u64 { 1, 2 }\n"
         "    let part: []u64 = table[0..1]\n    table[0] = 9\n    return part[0]\n}\n\n"
         "export fn summarize("),)),
    "missing-arm": ("E192", (
        ("report.crk", "        Outcome.Empty { return 1", "        // { return 1"),)),
    "ignored-error": ("E103", (("main.crk", "= try graph_digest()", "= graph_digest()"),)),
    "duplicate": ("E104", (
        ("graph/analysis.crk", "fn none() -> usize {", "fn none() -> usize { return 0 }\nfn none() -> usize {"),)),
    "missing-method": ("E222", (
        ("report.crk", "export fn summarize(",
         "trait Weighted { fn weight(self: ref Self) -> u64 }\nimpl Weighted for Sample {}\n\n"
         "export fn summarize("),)),
    # The checker collects this one with its note; the other notes come from parsing and lowering.
    "rebound-view": ("E245", (
        ("report.crk", "export fn summarize(",
         "type Window { items: []u64 }\nfn rebound() -> u64 {\n    let one = [1]u64 { 1 }\n"
         "    let two = [1]u64 { 2 }\n    mut window = Window { items: one[0..] }\n"
         "    window = Window { items: two[0..] }\n    return window.items[0]\n}\n\n"
         "export fn summarize("),)),
    "not-utf8": (None, (("syntax/run.crk", "module workload.syntax.run", "// \udcff\nmodule workload.syntax.run"),)),
}
TOKEN = re.compile(r'"[^"\n]*"|//[^\n]*|[A-Za-z_]\w*|\d+|[-=!<>+*/]=|->|\S')


def _encoded(text):
    return text.encode("utf-8", "surrogateescape")


def base_tree():
    if reuse.workload_sha256() != reuse.WORKLOAD_SHA256:
        raise ValueError("Edit-reuse workload differs from its pinned inventory")
    return {name: (reuse.WORKLOAD / name).read_text(encoding="utf-8")
            for name in reuse.inventory(reuse.WORKLOAD)}


def apply(tree, edits):
    tree = dict(tree)
    for name, old, new in edits:
        if old is None:
            if name in tree:
                raise ValueError(f"edit creates an existing file: {name}")
            tree[name] = new
        elif new is None:
            del tree[name]
        else:
            if tree[name].count(old) != 1:
                raise ValueError(f"edit anchor is not unique in {name}: {old!r}")
            tree[name] = tree[name].replace(old, new)
    return tree


def render(base, chosen):
    """The valid program with exactly the chosen EDITS applied."""
    for name in EDITS:
        if name in chosen:
            base = apply(base, EDITS[name][1])
    return base


def token_edit(rng, tree):
    """One random edit of a token; the reference decides whether it is valid."""
    name = rng.choice(sorted(tree))
    text = tree[name]
    tokens = [match for match in TOKEN.finditer(text) if not match.group().startswith("//")]
    at = rng.randrange(len(tokens) - 1)
    first, second = tokens[at], tokens[at + 1]
    start, end, old = first.start(), first.end(), first.group()
    action = rng.choice(("delete", "repeat", "swap", "number", "name", "name"))
    if action == "number":
        numbers = [token for token in tokens if token.group().isdigit()]
        action = "number" if numbers else "delete"
        if numbers:
            first = rng.choice(numbers)
            start, end, old = first.start(), first.end(), first.group()
            new = str(rng.choice((0, 1, int(old) + 1, int(old) * 2, 2 ** 64)))
    if action == "name":
        names = [token for token in tokens if re.match(r"[A-Za-z_]", token.group())]
        first = rng.choice(names)
        start, end, old = first.start(), first.end(), first.group()
        new = rng.choice(names).group()
    elif action == "delete":
        new = ""
    elif action == "repeat":
        new = f"{old} {old}"
    elif action == "swap":
        end = second.end()
        new = second.group() + text[first.end():second.start()] + old
    line = text.count("\n", 0, start) + 1
    return {**tree, name: text[:start] + new + text[end:]}, f"{action} {name}:{line} {old!r}"


def diamond_plan():
    """Two sibling callers import the same record. The root sees only their scalar API."""
    model = """pub type Sample { value: i32 }
pub fn make_sample() -> Sample { return Sample { value: 17 } }
"""
    north = """import model.{Sample, make_sample}
pub fn north_total() -> i32 {
    let point: Sample = make_sample()
    return point.value + 1
}
"""
    south = north.replace("north_total", "south_total").replace("+ 1", "+ 2")
    main = """import north.{north_total}
import south.{south_total}
import fixed.{fixed_total}
fn main() { print(north_total() + south_total() + fixed_total()) }
"""
    original = {"model.crk": model, "north.crk": north, "south.crk": south, "main.crk": main,
                "fixed.crk": "pub fn fixed_total() -> i32 { return 3 }\n"}
    edited = model.replace("17", "19")
    renamed = edited.replace("value", "count")
    wider = renamed.replace("{ count: i32", "{ tag: i64, count: i32").replace("{ count: 19", "{ tag: 9, count: 19")
    events = []

    def step(kind, name, files, *, mode="replace", fault=None, same_as=None, differs_from=None):
        event = {"kind": kind, "name": name, "files": files, "write": mode,
                 "expect": "fault" if fault else "ok", "code": fault}
        if fault is None:
            event["require_module"] = True
            event["require_reuse"] = kind != "cold"
        if same_as is not None:
            event["same_as"] = same_as
        if differs_from is not None:
            event["differs_from"] = differs_from
        events.append(event)
        return len(events) - 1

    initial = step("cold", "diamond", original)
    step("unchanged", "repeat", {}, same_as=initial)
    step("private", "shared body", {"model.crk": edited},
         mode="keep-times", differs_from=initial)
    step("invalid", "rename public field", {"model.crk": renamed}, mode="keep-times", fault="E107")
    step("invalid", "repair north only", {"north.crk": north.replace(".value", ".count")}, fault="E107")
    repaired = step("recovery", "repair south", {"south.crk": south.replace(".value", ".count")})
    expanded = step("interface", "expand record", {"model.crk": wider}, differs_from=repaired)
    step("invalid", "remove shared dependency", {"model.crk": None}, fault="E202")
    step("recovery", "restore shared dependency", {"model.crk": wider}, same_as=expanded)
    step("interface", "restore narrow record", {"model.crk": renamed}, same_as=repaired)
    restored = {name: original[name] for name in ("model.crk", "north.crk", "south.crk")}
    step("recovery", "reverse field migration", restored, same_as=initial)
    return {"format": FORMAT, "workload": "diamond", "seed": 0, "steps": events}


def plan(seed, steps):
    """Every edit and every invalid program once in a random order, then a random mix."""
    if type(steps) is not int or steps < 1:
        raise ValueError("steps must be a positive integer")
    rng = random.Random(seed)
    base = base_tree()
    chosen, records, previous = set(), [], {}

    def step(kind, name, tree, expect="ok", code=None):
        nonlocal previous
        writes = {path: tree.get(path) for path in sorted({*tree, *previous})
                  if tree.get(path) != previous.get(path)}
        if kind == "rewritten":
            path = rng.choice(sorted(tree))
            writes = {path: tree[path]}
        records.append({"kind": kind, "name": name, "expect": expect, "code": code,
                        "write": rng.choice(WRITE_MODES), "files": writes})
        previous = tree

    def toggle(name, prefix=""):
        chosen.symmetric_difference_update({name})
        step(prefix or EDITS[name][0], f"{name} {'on' if name in chosen else 'off'}",
             render(base, chosen))

    def invalid(name):
        code, edits = INVALID[name]
        step("invalid", name, apply(render(base, chosen), edits), "fault", code)

    def recover():
        # Half of the recoveries undo the edit; the others also change the program.
        if rng.random() < 0.5:
            step("recovery", "undo", render(base, chosen))
        else:
            toggle(rng.choice(sorted(EDITS)), "recovery")

    step("cold", "first request", base)
    step("unchanged", "same sources", base)
    queue = [("edit", name) for name in EDITS] + [("invalid", name) for name in INVALID]
    rng.shuffle(queue)
    while len(records) < steps:
        if queue:
            action, name = queue.pop()
        else:
            action = rng.choices(("edit", "invalid", "token", "unchanged", "rewritten"),
                                 (40, 15, 30, 8, 7))[0]
            name = rng.choice(sorted(EDITS if action == "edit" else INVALID))
        if action == "edit":
            toggle(name)
        elif action == "invalid":
            invalid(name)
            while rng.random() < 0.25:
                invalid(rng.choice(sorted(INVALID)))
            recover()
        elif action == "token":
            tree, name = token_edit(rng, render(base, chosen))
            step("token", name, tree, "any")
            recover()
        else:
            step(action, "same sources", previous)
    return {"format": FORMAT, "seed": seed, "steps": records[:steps]}


def with_scalar_export(schedule):
    """Add the same public ABI to all arms, including after entry rewrites."""
    if schedule.get("scalar_exports"):
        return schedule  # A replay already contains the full edited sources.
    export = '\nexport extern "C" fn stress_scalar_adjust(value: i32) -> i32 { return value + 1 }\n'
    steps = []
    for step in schedule["steps"]:
        files = step["files"].copy()
        if files.get("main.crk") is not None:
            files["main.crk"] += export
        steps.append({**step, "files": files})
    if not steps or steps[0]["files"].get("main.crk") is None:
        raise ValueError("--scalar-exports needs an initial main.crk")
    steps[0]["require_module"] = True
    return {**schedule, "steps": steps, "scalar_exports": True}


def write_step(root, step):
    """Apply one step as an editor could: in place, by rename, or with old times."""
    for name, text in step["files"].items():
        path = Path(root) / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        times = path.stat() if path.exists() else None
        if step["write"] == "replace":
            staged = path.with_name(path.name + ".new")
            staged.write_bytes(_encoded(text))
            os.replace(staged, path)
        else:
            path.write_bytes(_encoded(text))
            if step["write"] == "keep-times" and times is not None:
                os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


def _resident_kib():
    try:
        pages = int(Path("/proc/self/statm").read_text().split()[1])
    except OSError:
        return None  # Only Linux reports the current size this way.
    return pages * os.sysconf("SC_PAGE_SIZE") // 1024


def _diagnostic(fault):
    diagnostic = fault.diagnostic
    return {"file": diagnostic.token.file, **diagnostic.issue()}


def run_worker(config):
    from crank_lang.incremental.compiler_bootstrap import require_runtime
    require_runtime("Worker requires the strict source bootstrap")
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import ModuleLoader
    from crank_lang.ir.ir import lower
    from tools.bench.benchmark_semantic_session import _emitted_bundle_sha256, _worker_peak_rss

    root, bundles = Path(config["tree"]), Path(config["bundles"])
    entry = root / "main.crk"
    arm = config["arm"]
    session = None
    module = arm in (MODULE, MODULE_COMPILE)
    if module:
        from tools.bench.module_edit import ModuleEditSession
        session = ModuleEditSession(scalar_exports=True) if config.get("scalar_exports") else ModuleEditSession()
    elif arm in LEGACY_ARMS:
        from crank_lang.backends.c.emitted_c import CEmissionSession
        session = CEmissionSession(reuse_unchanged_bundle=LEGACY_ARMS[arm])
    elif arm != FRESH:
        raise ValueError(f"Unknown edit-stress arm: {arm}")

    def fresh():
        # The public loader keeps the notes of a diagnostic; so does this.
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
        if diagnostics:
            first = diagnostics[0]
            raise Fault(first.code, first.message, first.token, first.hint, notes=first.notes)
        backend = CBackend(lower(checker, stable_bindings=True), profile="hosted")
        source, manifest = backend.generate()
        return (source, manifest, backend.native_header, backend.native_modules,
                backend.native_entry), False

    def reused():
        if arm == MODULE_COMPILE:
            emission = session.compile(entry)
            if session.stats["fallback"] is None:
                session.verify_ir(emission.ir)
                record["ir_verified"] = True
                store, _, _ = session.published()
                record["rechecked"] = list(store.rechecked)
                record["body_hits"] = emission.body_hits
                record["eligible_bodies_emitted"] = emission.eligible_bodies_emitted
        else:
            emission = session.emit(entry)
        return (emission.source, emission.manifest, emission.native_header,
                emission.native_modules, emission.native_entry), emission.bundle_reused

    def published():
        # Compared by identity: a failed request may not replace any of these.
        if module:
            return session.published()
        return (session._functions._entries, session._bodies, session._environment,
                session._fragments, session._fragment_environment, session._bundle)

    request = fresh if session is None else reused
    records, final, planted = [], len(config["steps"]) - 1, config["plant_stale"]
    try:
        for index, step in enumerate(config["steps"]):
            stale = session is not None and index == planted
            if not stale:
                write_step(root, step)
            if config["only_last"] and index != final:
                continue
            before = None if session is None else published()
            record = {"bundle_reused": False}
            parts = None
            started = time.perf_counter_ns()
            try:
                parts, record["bundle_reused"] = request()
                record["latency_ns"] = time.perf_counter_ns() - started
            except Fault as fault:
                record["latency_ns"] = time.perf_counter_ns() - started
                record.update(outcome="fault", diagnostic=_diagnostic(fault))
            except Exception as error:
                record["latency_ns"] = time.perf_counter_ns() - started
                record.update(outcome="error", diagnostic={
                    "code": type(error).__name__, "message": str(error)})
            if arm == MODULE_COMPILE:
                # The verifier can run a second compiler per request.
                del record["latency_ns"]
            else:
                record["resident_kib"] = _resident_kib()
            if module:
                record["module"] = dict(session.stats)
            if parts is None or (module and session.stats["fallback"] is not None):
                after = () if before is None else published()
                record["published_kept"] = before is None or (
                    len(before) == len(after) and all(old is new for old, new in zip(before, after)))
                del after
            if parts is not None:
                digest = _emitted_bundle_sha256(*parts)
                record.update(outcome="ok", bundle=digest)
                saved = bundles / f"{digest}.json.gz"
                if not saved.exists():
                    with gzip.open(saved, "wt", encoding="utf-8", compresslevel=1) as stream:
                        json.dump(parts, stream)
                # The caller owns its result: spoiling it must not reach the session.
                parts[1].clear()
                parts[3].clear()
            parts = before = None
            if stale:
                write_step(root, step)
            records.append(record)
    finally:
        if session is not None:
            session.close()
    result = {"arm": arm, "records": records}
    if arm != MODULE_COMPILE:
        result["peak_kib"] = _worker_peak_rss("whole worker process")["value"]
    return result


def _launch(destination, label, arm, steps, *, only_last=False, plant_stale=None, scalar_exports=False):
    tree = destination / "tree" / "workload"  # Bundles hold source paths, so all share one.
    shutil.rmtree(tree, ignore_errors=True)
    tree.mkdir(parents=True)
    work = destination / "workers"
    work.mkdir(exist_ok=True)
    (destination / "bundles").mkdir(exist_ok=True)
    config, result = work / f"{label}.config.json", work / f"{label}.result.json"
    config.write_text(json.dumps({
        "tree": str(tree), "bundles": str(destination / "bundles"), "arm": arm, "steps": steps,
        "only_last": only_last, "plant_stale": plant_stale, "result": str(result),
        "scalar_exports": scalar_exports}))
    started = time.perf_counter_ns()
    subprocess.run([sys.executable, "-I", "-S",
                    str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                    str(Path(__file__).resolve()), "--worker", str(config)], cwd=ROOT, check=True)
    elapsed = time.perf_counter_ns() - started
    config.unlink()  # The schedule already holds these sources.
    return {**json.loads(result.read_text()), "process_ns": elapsed}


def _summary(record):
    if record["outcome"] == "ok":
        return f"bundle {record['bundle'][:12]}"
    diagnostic = record["diagnostic"]
    where = f" at {Path(diagnostic['file']).name}:{diagnostic['line']}" if diagnostic.get("file") else ""
    return f"{record['outcome']} {diagnostic['code']}{where}: {diagnostic['message']}"


def check_reference(steps, records):
    """The schedule must do what it says, and the compiler must not crash."""
    failures = []
    for index, (step, record) in enumerate(zip(steps, records, strict=True)):
        outcome = record["outcome"]
        if step["expect"] == "any":
            wrong = outcome == "error"
        elif step["expect"] == "fault" and step["code"] is None:
            wrong = outcome == "ok"
        elif step["expect"] == "fault":
            wrong = outcome != "fault" or record["diagnostic"]["code"] != step["code"]
        else:
            wrong = outcome != "ok"
        if not wrong and outcome == "ok":
            for key, equal in (("same_as", True), ("differs_from", False)):
                if key not in step:
                    continue
                prior = step[key]
                if (type(prior) is not int or not 0 <= prior < index or records[prior]["outcome"] != "ok"
                        or (record["bundle"] == records[prior]["bundle"]) != equal):
                    failure = {"check": "bundle-transition", "arm": FRESH, "step": index,
                               "detail": f"expected {key} step {prior}"}
                    if type(prior) is int and 0 <= prior < index:
                        failure["prior"] = prior
                    failures.append(failure)
        if wrong:
            check = "compiler-crash" if outcome == "error" else "schedule"
            expected = step["code"] or step["expect"]
            failures.append({"check": check, "arm": FRESH, "step": index,
                             "detail": f"expected {expected}, got {_summary(record)}"})
    return failures


def _bundle_difference(bundles, expected, actual):
    """Name the first differing ordered bundle component without loading compiler modules."""
    def read(digest):
        with gzip.open(bundles / f"{digest}.json.gz", "rt", encoding="utf-8") as stream:
            return json.load(stream)

    names = ("source", "manifest", "native header", "native modules", "native entry")
    for name, left, right in zip(names, read(expected), read(actual), strict=True):
        if isinstance(left, dict):
            if list(left) != list(right):
                return f"{name} keys or order"
            for key in left:
                if left[key] != right[key]:
                    return f"{name} [{key}]"
        elif left != right:
            return name
    return "bundle serialization"


def compare(expected, actual, *, bundles=None):
    """(check, detail) of the first difference between two results, or None."""
    if expected["outcome"] != actual["outcome"] or expected.get("bundle") != actual.get("bundle"):
        detail = f"expected {_summary(expected)}, got {_summary(actual)}"
        if bundles is not None and expected["outcome"] == actual["outcome"] == "ok":
            detail += ", first difference in " + _bundle_difference(bundles, expected["bundle"], actual["bundle"])
        return "result", detail
    if expected["outcome"] == "ok":
        return None
    left, right = dict(expected["diagnostic"]), dict(actual["diagnostic"])
    notes = left.pop("notes", []), right.pop("notes", [])
    if left != right:
        return "diagnostic", f"expected {json.dumps(left)}, got {json.dumps(right)}"
    if notes[0] != notes[1]:
        return "diagnostic-notes", (f"{left['code']}: expected {json.dumps(notes[0])}, "
                                    f"got {json.dumps(notes[1])}")
    return None


def check_session(arm, steps, reference, records, *, bundles=None):
    """Compare one arm with the reference, step by step."""
    failures, tree, served = [], {}, None

    def fail(check, detail):
        failures.append({"check": check, "arm": arm, "step": index, "detail": detail})

    for index, (step, expected, actual) in enumerate(zip(steps, reference, records, strict=True)):
        for name, text in step["files"].items():
            if text is None:
                tree.pop(name)
            else:
                tree[name] = text
        difference = compare(expected, actual, bundles=bundles)
        if difference is not None:
            fail(*difference)
        if arm in (MODULE, MODULE_COMPILE) and step.get("require_module") and actual["outcome"] == "ok":
            if actual["module"]["fallback"] is not None:
                fail("module-required", f"unexpected fallback: {actual['module']['fallback']}")
            elif step.get("require_reuse") and not actual["module"]["reused"]:
                fail("module-reuse", "warm edit reused no checked module")
        if arm == MODULE_COMPILE:
            joined = actual["outcome"] == "ok" and actual["module"]["fallback"] is None
            if actual.get("ir_verified", False) is not joined:
                fail("joined-ir", "clean lowering check missing or claimed for a non-module result")
            if joined and any(type(actual.get(field)) is not int or actual[field] < 0
                              for field in ("body_hits", "eligible_bodies_emitted")):
                fail("body-counts", "missing or invalid verified emission counters")
        if not actual.get("published_kept", True):
            fail("transaction", "a failed or fallback request changed the published session state")
        may_reuse = LEGACY_ARMS.get(arm, False) and served == tree
        if arm in LEGACY_ARMS and actual["bundle_reused"] != may_reuse:
            fail("bundle-reuse", f"bundle_reused is {actual['bundle_reused']}, "
                                 f"but the sources {'equal' if may_reuse else 'differ from'} "
                                 "the last successful request")
        if actual["outcome"] == "ok":
            served = dict(tree)
    return failures


def distribution(values):
    """Nearest-rank percentiles, so every figure is one that was measured."""
    ordered = sorted(values)

    def rank(percent):
        return ordered[max(0, -(-len(ordered) * percent // 100) - 1)]
    return {"count": len(ordered), "min": ordered[0], "p50": rank(50), "p90": rank(90),
            "p99": rank(99), "max": ordered[-1]}


def _latencies(steps, workers):
    groups = {}
    for worker in workers:
        for step, record in zip(steps, worker["records"], strict=True):
            kind = step["kind"]
            if kind == "token":
                kind = "token, valid" if record["outcome"] == "ok" else "token, rejected"
            groups.setdefault(kind, []).append(record["latency_ns"])
            if kind != "cold":
                groups.setdefault("all warm", []).append(record["latency_ns"])
    return {kind: distribution(values) for kind, values in groups.items()}


def _memory(workers):
    rows = []
    for worker in workers:
        sizes = [record["resident_kib"] for record in worker["records"]]
        row = {"peak_kib": worker["peak_kib"]}
        if None not in sizes:
            half = len(sizes) // 2
            row.update(first_kib=sizes[0], last_kib=sizes[-1], resident=distribution(sizes),
                       # Growth that continues over the second half suggests a leak.
                       second_half_growth_kib=max(sizes[half:]) - max(sizes[:half] or sizes))
        rows.append(row)
    return rows


def _module_reuse(workers):
    rows = []
    for worker in workers:
        row = {"checked": 0, "reused": 0, "reuse_requests": 0, "fallbacks": {}}
        for record in worker["records"]:
            stats = record["module"]
            if stats["fallback"] is not None:
                reason = stats["fallback"]
                row["fallbacks"][reason] = row["fallbacks"].get(reason, 0) + 1
            else:
                row["checked"] += stats["checked"]
                row["reused"] += stats["reused"]
                row["reuse_requests"] += stats["reused"] > 0
        rows.append(row)
    return rows


def _check_compile_replay(destination, planned, reference, emitted, worker):
    records = worker["records"]
    failures = check_session(MODULE_COMPILE, planned, reference, records, bundles=destination / "bundles")
    for index, (artifact, compiled) in enumerate(zip(emitted, records, strict=True)):
        if artifact["outcome"] != "ok" or compiled["outcome"] != "ok":
            continue  # Both are compared independently with the fresh result.
        if artifact["module"] != compiled["module"]:
            failures.append({"check": "module-coverage", "arm": MODULE_COMPILE, "step": index,
                             "detail": f"emit {artifact['module']} and compile {compiled['module']} disagree"})
    coverage = _module_reuse([worker])[0]
    verified = [row for row in records if row.get("ir_verified") is True and row["outcome"] == "ok"
                and row["module"]["fallback"] is None]
    coverage["verified_ir"] = len(verified)
    for counter in ("body_hits", "eligible_bodies_emitted"):
        coverage[counter] = sum(row[counter] for row in verified if type(row.get(counter)) is int and row[counter] >= 0)
    coverage["fallback_bundles"] = sum(row["outcome"] == "ok" and row["module"]["fallback"] is not None
                                       for row in records)
    return failures, coverage


def run(destination, *, seed=1, steps=80, rounds=1, cold=5, replay=None, plant_stale=None,
        verify_module_compile=False, diamond=False, scalar_exports=False):
    destination = Path(destination).resolve()
    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"Output directory must be absent or empty: {destination}")
    if diamond and replay is not None:
        raise ValueError("Choose either --diamond or --replay")
    if replay is not None:
        schedule = json.loads(Path(replay).read_text())
    else:
        schedule = diamond_plan() if diamond else plan(seed, steps)
    diamond = schedule.get("workload") == "diamond"
    if schedule.get("format") != FORMAT:
        raise ValueError(f"Not an edit-stress schedule: {replay}")
    if type(schedule.get("scalar_exports", False)) is not bool:
        raise ValueError("Invalid scalar_exports schedule flag")
    if scalar_exports:
        schedule = with_scalar_export(schedule)
    scalar_exports = schedule.get("scalar_exports", False)
    destination.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(schedule, sort_keys=True) + "\n"
    (destination / "schedule.json").write_text(encoded)
    planned = schedule["steps"]
    if plant_stale is not None and not 0 <= plant_stale < len(planned):
        raise ValueError("--plant-stale names no step")

    def git(*arguments):
        return subprocess.run(["git", *arguments], cwd=ROOT, capture_output=True, text=True).stdout.strip()

    failures, workers, reference = [], {arm: [] for arm in (FRESH, *ARMS)}, None
    for index in range(rounds):
        # Rounds alternate the arm order so no arm always runs on a warmer host.
        for arm in (tuple(workers) if index % 2 == 0 else tuple(reversed(workers))):
            workers[arm].append(_launch(destination, f"{arm}-{index}", arm, planned,
                                        plant_stale=plant_stale, scalar_exports=scalar_exports and arm == MODULE))
        if reference is None:
            reference = workers[FRESH][0]["records"]
            failures += check_reference(planned, reference)
        else:
            # Hash seeds differ between processes, so this also checks determinism.
            for number, (one, two) in enumerate(zip(reference, workers[FRESH][-1]["records"], strict=True)):
                difference = compare(one, two, bundles=destination / "bundles")
                if difference is not None:
                    failures.append({"check": "determinism", "arm": FRESH, "step": number,
                                     "detail": difference[1]})
        for arm in ARMS:
            failures += [{**failure, "round": index} for failure in check_session(
                arm, planned, reference, workers[arm][-1]["records"], bundles=destination / "bundles")]
    # Evenly spaced states, each compiled by the first request of its own process.
    count = min(cold, len(planned))
    samples = sorted({len(planned) * (2 * n + 1) // (2 * count) for n in range(count)}) if count else []
    cold_rows, cold_bundles = [], set()
    for number in samples:
        worker = _launch(destination, f"cold-{number}", "session+bundle", planned[:number + 1],
                         only_last=True)
        record = worker["records"][0]
        difference = compare(reference[number], record, bundles=destination / "bundles")
        if difference is not None:
            cold_bundles.add(record.get("bundle"))
            failures.append({"check": difference[0], "arm": "cold", "step": number,
                             "detail": difference[1]})
        cold_rows.append({"step": number, "outcome": record["outcome"],
                          "latency_ns": record["latency_ns"], "process_ns": worker["process_ns"],
                          "peak_kib": worker["peak_kib"]})
    verification = None
    if verify_module_compile or diamond:
        verification = _launch(destination, MODULE_COMPILE, MODULE_COMPILE, planned,
                               plant_stale=plant_stale, scalar_exports=scalar_exports)
        differences, coverage = _check_compile_replay(
            destination, planned, reference, workers[MODULE][0]["records"], verification)
        failures.extend(differences)
    failing = {failure["step"] for failure in failures
               if failure["check"] in ("result", "determinism", "bundle-transition")}
    failing.update(failure["prior"] for failure in failures if "prior" in failure)
    kept = {record.get("bundle") for group in workers.values() for worker in group
            for step, record in enumerate(worker["records"]) if step in failing}
    kept.update(cold_bundles)
    if verification:
        kept.update(verification["records"][step].get("bundle") for step in failing)
    for path in (destination / "bundles").iterdir():
        if path.name.split(".")[0] not in kept:
            path.unlink()
    shutil.rmtree(destination / "tree")
    outcomes = {}
    for step, record in zip(planned, reference, strict=True):
        row = outcomes.setdefault(step["kind"], {"ok": 0, "fault": 0, "error": 0})
        row[record["outcome"]] += 1
    report = {
        "format": FORMAT, "revision": git("rev-parse", "HEAD"),
        "git_status": git("status", "--porcelain=v1"), "python": sys.version.split()[0],
        "platform": sys.platform, "workload_sha256": reuse.WORKLOAD_SHA256,
        "schedule_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
        "seed": schedule["seed"], "steps": len(planned), "rounds": rounds,
        "plant_stale": plant_stale, "outcomes": outcomes, "scalar_exports": scalar_exports,
        "distinct_bundles": len({record["bundle"] for record in reference if "bundle" in record}),
        "codes": sorted({record["diagnostic"]["code"] for record in reference
                         if "diagnostic" in record}),
        "bundles_reused": {arm: sum(record["bundle_reused"] for record in workers[arm][0]["records"])
                           for arm in LEGACY_ARMS},
        "module_reuse": _module_reuse(workers[MODULE]),
        "not_covered": sorted({*EDITS, *INVALID} - {step["name"].split()[0] for step in planned}),
        "latency_ns": {arm: _latencies(planned, group) for arm, group in workers.items()},
        "memory": {arm: _memory(group) for arm, group in workers.items()},
        "cold_processes": cold_rows,
        "failures": [{"name": planned[failure["step"]]["name"], **failure} for failure in failures]}
    if diamond or scalar_exports:
        inventory = {name: hashlib.sha256(_encoded(text)).hexdigest() for name, text in planned[0]["files"].items()}
        encoded_inventory = json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
        report["workload_sha256"] = hashlib.sha256(encoded_inventory).hexdigest()
    if diamond:
        report["workload"] = "diamond"
        reached = {step["name"] for step in planned}
        report["not_covered"] = [step["name"] for step in diamond_plan()["steps"] if step["name"] not in reached]
    if verification:
        report["module_compile_verification"] = coverage
    (destination / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    (destination / "report.md").write_text(describe(report))
    return report


def describe(report):
    def ms(value):
        return f"{value / 1e6:.1f}"

    def mib(value):
        return "n/a" if value is None else f"{value / 1024:.1f}"

    lines = ["# Edit stress", "",
             f"Revision `{report['revision']}`{' (dirty checkout)' if report['git_status'] else ''}, "
             f"seed {report['seed']}, {report['steps']} steps, {report['rounds']} rounds, schedule "
             f"`{report['schedule_sha256'][:12]}`.",
             f"The reference gave {report['distinct_bundles']} distinct bundles and the codes "
             f"{', '.join(report['codes']) or 'none'}.", ""]
    if report.get("workload") == "diamond":
        lines += ["Fixed diamond imports with a shared record, sibling repairs and layout reversal.", ""]
    if report["plant_stale"] is not None:
        lines += [f"The sessions did not see the edit of step {report['plant_stale']}: "
                  "this run must fail.", ""]
    if report["not_covered"]:
        lines += [f"Not reached in this many steps: {', '.join(report['not_covered'])}.", ""]
    lines += [f"## Failures: {len(report['failures'])}", ""]
    for failure in report["failures"]:
        lines.append(f"- step {failure['step']} ({failure['name']}), {failure['arm']}, "
                     f"{failure['check']}: {failure['detail']}")
    lines += ["", "## Requests", "", "| Kind | Bundles | Diagnostics | Other exceptions |",
              "| --- | ---: | ---: | ---: |"]
    lines += [f"| {kind} | {row['ok']} | {row['fault']} | {row['error']} |"
              for kind, row in report["outcomes"].items()]
    mode = "enabled" if report.get("scalar_exports") else "disabled"
    lines += ["", "## Module reuse", "", f"Entry scalar C exports are {mode} for module workers.", "",
              "| Round | Checked modules | Reused modules | Requests with reuse | Fallbacks |",
              "| ---: | ---: | ---: | ---: | --- |"]
    for index, row in enumerate(report["module_reuse"], 1):
        reasons = ", ".join(f"{reason} ({count})" for reason, count in sorted(row["fallbacks"].items()))
        lines.append(f"| {index} | {row['checked']} | {row['reused']} | "
                     f"{row['reuse_requests']} | {reasons or 'none'} |")
    if "module_compile_verification" in report:
        coverage = report["module_compile_verification"]
        lines += ["", "## Inspectable module compilation", "",
                  f"One separate replay checked {coverage['verified_ir']} joined IR results against clean lowering. "
                  f"{coverage['fallback_bundles']} successful bundles used whole-program fallback. "
                  f"{coverage['reuse_requests']} requests reused checked modules. "
                  f"The verified requests reused {coverage['body_hits']} C bodies and "
                  f"emitted {coverage['eligible_bodies_emitted']} eligible bodies. "
                  "Timing and memory tables exclude this replay."]
    lines += ["", "## Latency, ms", "", "| Arm | Kind | Requests | Min | p50 | p90 | p99 | Max |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm, kinds in report["latency_ns"].items():
        for kind, row in kinds.items():
            cells = " | ".join(ms(row[name]) for name in ("min", "p50", "p90", "p99", "max"))
            lines.append(f"| {arm} | {kind} | {row['count']} | {cells} |")
    lines += ["", "## Memory of the worker process, MiB", "",
              "| Arm | After first | p50 | Max after a request | Last | Second-half growth | Peak |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm, rows in report["memory"].items():
        for row in rows:
            resident = row.get("resident", {})
            cells = " | ".join(mib(value) for value in (
                row.get("first_kib"), resident.get("p50"), resident.get("max"), row.get("last_kib"),
                row.get("second_half_growth_kib"), row["peak_kib"]))
            lines.append(f"| {arm} | {cells} |")
    lines += ["", "## Cold processes", "",
              "| Step | Outcome | Request ms | Whole process ms | Peak MiB |",
              "| ---: | --- | ---: | ---: | ---: |"]
    lines += [f"| {row['step']} | {row['outcome']} | {ms(row['latency_ns'])} | "
              f"{ms(row['process_ns'])} | {mib(row['peak_kib'])} |" for row in report["cold_processes"]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--steps", type=int, default=80)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--cold", type=int, default=5, help="states to compile in their own process")
    schedule = parser.add_mutually_exclusive_group()
    schedule.add_argument("--replay", type=Path, help="a schedule.json; it replaces --seed and --steps")
    schedule.add_argument("--diamond", action="store_true",
                          help="fixed shared-record migration and reversal, including inspectable module checks")
    parser.add_argument("--scalar-exports", action="store_true",
                        help="add a scalar C export to the entry and enable it for module workers")
    parser.add_argument("--verify-module-compile", action="store_true",
                        help="also check inspectable module compilation and clean lowering once per schedule")
    parser.add_argument("--plant-stale", type=int, metavar="STEP",
                        help="hide the edit of one step from the sessions")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker is not None:
        config = json.loads(args.worker.read_text())
        Path(config["result"]).write_text(json.dumps(run_worker(config)) + "\n")
        return 0
    if args.output_dir is None or args.steps < 1 or args.rounds < 1 or args.cold < 0:
        parser.error("--output-dir is required, --steps and --rounds must be positive "
                     "and --cold must not be negative")
    report = run(args.output_dir, seed=args.seed, steps=args.steps, rounds=args.rounds,
                 cold=args.cold, replay=args.replay, plant_stale=args.plant_stale,
                 verify_module_compile=args.verify_module_compile, diamond=args.diamond,
                 scalar_exports=args.scalar_exports)
    print(describe(report))
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
