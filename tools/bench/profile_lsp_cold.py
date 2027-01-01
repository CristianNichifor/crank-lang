"""Attribute the formatter's first edit, definition and references in a separate server.

Replay the paired workload without warming navigation. The in-process profile
excludes transport. A literal edit also gets two separate stdio replays to measure
the overlap of idle work with the first request, once per navigation order.
The instrumented replays contribute no latency samples.
The stdio replays also attribute each document's didOpen, and the idle pass
after it, to discovery, module checks, indexing and collection by method.
Discovery separates source reads, lexing, parsing and following imports.
Implicit modules parsed later remain charged to their enclosing check.
Each open entry lists reused modules and exclusive check time per module.
Cold means no previous module in this store. Other checks distinguish changed
source, changed import targets and invalidation below an unchanged module.
Each opening also splits its BufferStore._check time by module and by subphase
(parse, load, declare, check, capture, lower, infer, keep, other) under "checks". Both
splits are exclusive and sum to that method's time in "module checks".
"details" splits a subphase in turn, lower by ownership, liveness and its other
compiler phases, and sums to that subphase. "call_graphs" records how many
function bodies supplied edges during specialization and liveness. A body
can supply an empty set. "arena_work" counts the function and loop passes
inside completed fixed points, by module. These are counts, separate from
the timed phases. "body_checks" records the exclusive time and invocation count
of outer function blocks by source location and consuming module. A shared
location can include different specializations and does not prove redundancy.
"""
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from crank_lang.tooling.lsp_server import read_message
from crank_lang.tooling.lsp_store import BufferStore
from tools.bench.benchmark_lsp import NAVIGATION, ROOT, active_diagnostics, remember_diagnostics
from tools.bench.profile_lsp_navigation import NavigationServer


def _module_name(path, workload):
    if path.is_relative_to(workload): return path.relative_to(workload).as_posix()
    if path.is_relative_to(ROOT): return "<compiler>/" + path.relative_to(ROOT).as_posix()
    return "<external>/" + path.name


@contextmanager
def trace_checks(workload):
    """Trace only the edit. A cold module is distinct from an invalidated one."""
    stores = {}
    start, check, run = BufferStore._start, BufferStore._check, BufferStore.check_modules
    stack = []

    def record(store):
        entry = store.entry.relative_to(workload).as_posix()
        return stores.setdefault(entry, {"discovery_ms": 0.0, "checks": []})

    def discover(store):
        row = record(store)
        begin = perf_counter_ns()
        try:
            return start(store)
        finally:
            row["discovery_ms"] += (perf_counter_ns() - begin) / 1e6

    def checked(store, path):
        known = store.modules.get(path)
        if known is None: reason = "cold"
        elif known.source != store.texts[path]: reason = "source"
        elif known.targets != store.targets[path][1]: reason = "imports"
        else: reason = "dependency"
        # A check may itself request a dependency. Charge only exclusive
        # time to each module, retaining the caller in the report.
        row = {"module": _module_name(path, workload), "reason": reason}
        if stack: row["caller"] = stack[-1][0]
        record(store)["checks"].append(row)
        stack.append([row["module"], 0])
        begin = perf_counter_ns()
        try:
            return check(store, path)
        finally:
            elapsed = perf_counter_ns() - begin
            row["ms"] = (elapsed - stack.pop()[1]) / 1e6
            if stack: stack[-1][1] += elapsed

    def completed(store):
        result = run(store)
        rechecked = set(store.rechecked)
        record(store)["reused"] = sorted(_module_name(path, workload) for path in store.done
                                          if str(path) not in rechecked)
        return result

    with (patch.object(BufferStore, "_start", discover), patch.object(BufferStore, "_check", checked),
          patch.object(BufferStore, "check_modules", completed)):
        yield stores


def profile(workload, initialize, entry, imported, moved, navigation, expected):
    server = NavigationServer(workload)
    server.handle({"method": "initialize", "params": initialize})
    for document in (entry, imported):
        server.handle({"method": "textDocument/didOpen", "params": document})

    # Only the change may satisfy the diagnostic check below.
    server.output.seek(0)
    server.output.truncate()
    original = server._update_diagnostics
    entries = {}

    def timed(path, *args, **kwargs):
        name = Path(path).relative_to(workload).as_posix()
        start = perf_counter_ns()
        original(path, *args, **kwargs)
        entries[name] = entries.get(name, 0) + (perf_counter_ns() - start) / 1e6

    uri = imported["textDocument"]["uri"]
    with trace_checks(workload) as stores, patch.object(server, "_update_diagnostics", timed):
        edit = server.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": [{"text": moved}],
        })
    edit["entry_ms"] = entries
    edit["stores"] = stores
    diagnostics, answers = expected
    server.output.seek(0)
    published = {}
    for message in iter(lambda: read_message(server.output), None):
        remember_diagnostics(message, published)
    if uri not in published or active_diagnostics(published) != diagnostics:
        raise AssertionError("cold formatter diagnostics differ from fresh analysis")
    report = {"edit": edit}
    for method in NAVIGATION:
        result, timing = server.measure(method, navigation)
        if result != answers[method]:
            raise AssertionError(f"cold formatter {method} differs from fresh analysis")
        report[method.split("/")[-1]] = timing
    return report


def breakdown(report):
    """Disjoint intervals within each stage. The other counters can overlap."""
    # The opening rows come from the stdio replay, the rest from the in-process one.
    for number, opening in enumerate(report.get("stdio", {}).get("opens", ()), 1):
        for window in ("notification", "idle"):
            for phase, methods in opening.get(window, {}).get("phases", {}).items():
                yield (f"Open {number} (stdio) — {opening['document']} — {window} — {phase}",
                       sum(row["ms"] for row in methods.values()))
    edit = report["edit"]
    label = "Literal edit" if report.get("edit_kind") == "literal" else "Edit"
    for path, elapsed in sorted(edit["entry_ms"].items()):
        store = edit.get("stores", {}).get(path)
        if not store:
            yield f"{label} — {path}", elapsed
            continue
        phases = {"discovery": store["discovery_ms"]}
        for check in store["checks"]:
            reason = check["reason"]
            if reason == "cold":
                module = check["module"]
                group = "entry" if module == path else "library" if module.startswith("<") else "project imports"
                reason = "cold " + group
            phases[reason] = phases.get(reason, 0) + check["ms"]
        phases["other"] = elapsed - sum(phases.values())
        for phase, ms in phases.items():
            yield f"{label} — {path} — {phase}", ms
    yield f"{label} — other", edit["total_ms"] - sum(edit["entry_ms"].values())
    for method in ("definition", "references"):
        row = report[method]
        for label, elapsed in (
            ("open analysis", row["analysis"]["outside_workspace"]["ms"]),
            ("workspace analysis", row["analysis"]["workspace"]["ms"]),
            ("importer store", row["module_analysis"]["ms"]),
            ("workspace scan", row["workspace_scan_ms"]),
            ("lookup", row["lookup_ms"]),
        ):
            yield f"{method.capitalize()} — {label}", elapsed


def _check_subphases():
    """What one module check calls, in its order. The rest of a check is "other"."""
    from crank_lang.incremental import module_unit
    from crank_lang.tooling import lsp_index

    # _ReferenceUnit wraps ModuleUnit.check. Only time outside the nested
    # compiler check belongs to capture, including header snapshots.
    capture = (("capture", lsp_index._ReferenceUnit, "check"),) if hasattr(lsp_index, "_ReferenceUnit") else ()
    return (*capture, ("parse", BufferStore, "_parse"), ("load", module_unit.ModuleUnit, "discover"),
            ("declare", module_unit.CheckedModule, "_declare"), ("check", module_unit.ModuleUnit, "check"),
            ("lower", module_unit, "_lower_owned_fresh"), ("infer", module_unit.CheckedModule, "_infer"),
            ("keep", module_unit.CheckedModule, "keep"))


# Calls inside one subphase that the compiler marks with no phase: subphase, part, module, name.
_DETAILS = (("load", "resolve module", "crank_lang.frontend.modules", "ModuleLoader.visit"),
            ("load", "resolve traits", "crank_lang.frontend.modules", "ModuleLoader._resolve_traits"),
            ("capture", "project headers", "crank_lang.tooling.lsp_index", "_Sink.forms"),
            ("capture", "detach headers", "crank_lang.tooling.lsp_index", "_detach_headers"),
            ("check", "early headers", "crank_lang.tooling.lsp_index", "_Sink.declared"),
            ("load", "declaration reach", "crank_lang.incremental.module_unit", "ModuleUnit._reached"),
            ("load", "import copies", "crank_lang.incremental.module_unit", "ModuleUnit._take_imports"),
            ("check", "function blocks", "crank_lang.frontend.frontend", "Checker.block"),
            ("lower", "function blocks", "crank_lang.frontend.frontend", "Checker.block"),
            ("check", "generic data", "crank_lang.frontend.generic_data", "GenericData.run"),
            ("check", "traits", "crank_lang.frontend.traits", "index"),
            ("lower", "mutual recursion", "crank_lang.semantics.self_recursion", "mutual_recursion"),
            ("lower", "module observer", "crank_lang.incremental.module_unit", "CheckedModule._observe"))


def _check_details():
    """The calls of _DETAILS that this revision has. A base revision may lack some."""
    from importlib import import_module

    found = []
    for parent, label, module, name in _DETAILS:
        try:
            owner = import_module(module)
            *owners, name = name.split(".")
            for inner in owners: owner = getattr(owner, inner)
            if callable(getattr(owner, name)): found.append((parent, label, owner, name))
        except (ImportError, AttributeError):
            pass
    return tuple(found)


def check_breakdown(report):
    """BufferStore._check of each opening by subphase, then by module, largest first.

    Either list alone sums to that method's exclusive time, so never add both.
    These rows explain a row of breakdown() and are not part of it. The parts of
    a subphase follow, and sum to that subphase, so never add them to it either.
    """
    for number, opening in enumerate(report.get("stdio", {}).get("opens", ()), 1):
        for window, found in opening.get("checks", {}).items():
            label = f"Open {number} (stdio) — {opening['document']} — {window} — module checks"
            for kind, rows in (("subphase", found["subphases"]),
                               ("module", {name: row["ms"] for name, row in found["modules"].items()})):
                for name, ms in sorted(rows.items(), key=lambda row: -row[1]):
                    yield f"{label} — {kind} {name}", ms
            for parent, parts in found.get("details", {}).items():
                for name, ms in sorted(parts.items(), key=lambda row: -row[1]):
                    yield f"{label} — subphase {parent} — {name}", ms


def comparison(base, candidate):
    profiles = [replay["projects"]["formatter"]["cold_profile"] for replay in (base, candidate)]
    if profiles[0].get("edit_kind", "comment") != profiles[1].get("edit_kind", "comment"):
        raise ValueError("cold formatter profiles need matching edit kinds")
    old, new = (dict(breakdown(report)) for report in profiles)
    for label in dict.fromkeys((*old, *new)):
        yield label, old.get(label, 0), new.get(label, 0)


@contextmanager
def trace_stdio(workload):
    """Trace the real server loop from didChange through its first navigation request.

    The reader thread can be blocked during collection, so arrival in Inbox is
    too late to start the client's clock. Keep server timestamps until the
    parent aligns them to the client request on the same monotonic clock.
    """
    from crank_lang.tooling import lsp_server
    from crank_lang.tooling.lsp_index import IndexStore

    events = []
    phase = None
    handle = lsp_server.Server.handle

    def request(server, message):
        nonlocal phase
        method = message.get("method")
        if method == "textDocument/didChange":
            phase = "edit"
        elif phase == "idle" and method in NAVIGATION:
            phase = method.split("/")[-1]
        else:
            return handle(server, message)
        begin = perf_counter_ns()
        try:
            return handle(server, message)
        finally:
            events.append((phase, "handle", None, begin, perf_counter_ns()))
            phase = "idle" if phase == "edit" else None

    def trace(owner, name, path_index=None):
        original = getattr(owner, name)

        def measured(*args, **kwargs):
            if phase is None:
                return original(*args, **kwargs)
            begin = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                end = perf_counter_ns()
                path = _module_name(Path(args[path_index]), workload) if path_index is not None else None
                events.append((phase, name, path, begin, end))

        return patch.object(owner, name, measured)

    with (patch.object(lsp_server.Server, "handle", request),
          trace(lsp_server, "_idle"), trace(lsp_server.Server, "finish_analyses"),
          trace(lsp_server.gc, "collect"), trace(lsp_server.Server, "_analyse", 1),
          trace(BufferStore, "_check", 1), trace(IndexStore, "_recheck", 2),
          trace(lsp_server.Server, "_workspace_analyses"), trace(lsp_server.Server, "_importer_references", 1),
          trace(IndexStore, "entry_definition"), trace(IndexStore, "index")):
        yield events


@contextmanager
def trace_opens(workload):
    """Attribute each didOpen and the idle pass after it to exclusive phases.

    Diagnostics can reach the client before the notification handler returns.
    Its next message then waits for the rest of the handler and the idle pass,
    so work after the entry opening can delay the import opening. Idle "other"
    includes the quiet wait. The server disables automatic collection for the
    session, so its explicit gc.collect calls account for collection time.

    A module check can request a dependency's check while it loads imports.
    "checks" charges each module and each subphase only its own time, less any
    traced call below it, so the parts of a check sum to its exclusive time.
    A subphase outside a module check is not timed and reads no clock.

    "details" splits a subphase by the phases the compiler marks inside it, such as
    ownership, liveness and origins inside lower, and by the calls of _DETAILS. Each
    part is exclusive, and with "other" the parts sum to their subphase, whose own
    total is the one it had without them. A subphase with no timed part has no entry.
    """
    from inspect import getattr_static
    from crank_lang.tooling import lsp_server
    from crank_lang.tooling.lsp_index import IndexStore
    from crank_lang.semantics.arena_provenance import ArenaProvenance

    opens, stack = [], []
    modules = []
    converge = ArenaProvenance.converge

    def fixed_point(analysis, *args, **kwargs):
        # Both full provenance and allocation-free module summaries enter
        # converge. Counting only at the observer would miss the latter.
        if not modules:
            return converge(analysis, *args, **kwargs)
        before = analysis.function_runs, analysis.passes, analysis.replays
        result = converge(analysis, *args, **kwargs)
        module = _module_name(Path(modules[-1]), workload)
        row = active.setdefault("arena_work", {}).setdefault(module, {
            "fixed_points": 0, "function_runs": 0, "passes": 0, "comparisons": 0, "summary_updates": 0})
        row["fixed_points"] += 1
        row["function_runs"] += analysis.function_runs - before[0]
        row["passes"] += analysis.passes - before[1]
        # replays counts passes that needed a state comparison. An equal
        # result stops the iteration without starting another pass.
        row["comparisons"] += analysis.replays - before[2]
        row["summary_updates"] += analysis.ir.analysis_stats["owner_summary_updates"]
        return result

    active, opened, place = None, False, None
    handle, idle = lsp_server.Server.handle, lsp_server._idle
    # checking: subphase time of each module check in progress, innermost last.
    # below: elapsed time of the timed calls under each timed call in progress.
    # scopes: the subphases in progress of each of those checks, innermost last.
    checking, below, scopes = [], [], []
    try:
        from crank_lang.support import compiler_profile
        phase = compiler_profile.phase
    except (ImportError, AttributeError):  # a base revision without the phase marks
        compiler_profile = None

    def checked(path, own, other, subphases):
        opening, window = place
        found = opening.setdefault("checks", {}).setdefault(
            window, {"calls": 0, "ms": 0.0, "subphases": {}, "modules": {}})
        module = found["modules"].setdefault(_module_name(Path(path), workload),
                                             {"calls": 0, "ms": 0.0, "subphases": {}})
        subphases["other"] = other
        # A subphase keeps the total it had before its parts were timed: they fold back into it.
        details = {}
        for key in [key for key in subphases if isinstance(key, tuple)]:
            details.setdefault(key[0], {})[key[1]] = subphases.pop(key)
        for label, parts in details.items():
            parts["other"] = subphases.get(label, 0)
            subphases[label] = sum(parts.values())
        for row in (found, module):
            row["calls"] += 1
            row["ms"] += own / 1e6
            for label, parts in details.items():
                kept = row.setdefault("details", {}).setdefault(label, {})
                for name, spent in parts.items():
                    # Earlier calls without marks count as "other" when the first marks arrive.
                    previous = row["subphases"].get(label, 0.0) if name == "other" else 0.0
                    kept[name] = kept.get(name, previous) + spent / 1e6
            for label, spent in subphases.items():
                row["subphases"][label] = row["subphases"].get(label, 0.0) + spent / 1e6
                if label not in details and label in row.get("details", {}):
                    row["details"][label]["other"] += spent / 1e6

    def subphase(label, owner, name):
        original = getattr(owner, name)

        def measured(*args, **kwargs):
            if not checking:
                return original(*args, **kwargs)
            row, scope = checking[-1], scopes[-1]
            below.append(0)
            scope.append(label)
            begin = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - begin
                scope.pop()
                row[label] = row.get(label, 0) + elapsed - below.pop()
                below[-1] += elapsed

        return patch.object(owner, name, measured)

    def part(name, parent=None):
        """Where a call inside a subphase of the innermost module check is charged, if it is timed."""
        if not checking or not scopes[-1]: return None
        label = scopes[-1][-1]
        # The compiler marks all of lowering as "lower": that is the subphase, not a part of it.
        if name == label or parent not in (None, label): return None
        return checking[-1], (label, name)

    def charge(found, begin):
        row, key = found
        elapsed = perf_counter_ns() - begin
        own = elapsed - below.pop()
        row[key] = row.get(key, 0) + own
        below[-1] += elapsed
        return own

    class Marked:
        """One compiler phase mark, timed around the mark the compiler asked for."""
        def __init__(self, name, inner):
            self.name, self.inner, self.found = name, inner, None

        def __enter__(self):
            self.found = part(self.name)
            if self.found is not None:
                below.append(0)
                self.begin = perf_counter_ns()
            return self.inner.__enter__()

        def __exit__(self, *fault):
            try:
                return self.inner.__exit__(*fault)
            finally:
                if self.found is not None: charge(self.found, self.begin)

    def marked(name):
        inner = phase(name)
        return Marked(name, inner) if checking else inner

    def count_graph(key, functions, captured):
        counters = active.setdefault("call_graphs", {}).setdefault(key, {"bodies": 0, "captured": 0})
        counters["bodies"] += len(functions)
        counters["captured"] += len(captured) if captured is not None else 0

    def detail(parent, name, owner, attribute):
        original = getattr(owner, attribute)

        def measured(*args, **kwargs):
            found = part(name, parent)
            if found is None:
                return original(*args, **kwargs)
            body = None
            if attribute == "block":
                # Nested blocks belong to the enclosing function. A new
                # function checked recursively gets its own exclusive time.
                body = getattr(args[0], "current", None)
                if body is None or body.children is not (args[1] if len(args) > 1 else kwargs.get("body")):
                    return original(*args, **kwargs)
            if attribute == "mutual_recursion":
                count_graph("recursion", args[0], kwargs.get("settled_calls"))
            elif attribute == "_observe":
                ir = args[1]
                count_graph("runtime", ir.functions, getattr(ir, "_summary_callees", None))
            below.append(0)
            begin = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                own = charge(found, begin)
                if body is not None:
                    token = body.token
                    source = _module_name(Path(token.file), workload) if token.file else "<generated>"
                    location = f"{source}:{token.line}:{token.col}"
                    consumer = _module_name(Path(modules[-1]), workload)
                    phase = found[1][0]
                    stage = active.setdefault("body_checks", {}).setdefault(phase, {})
                    row = stage.setdefault(location, {}).setdefault(consumer, {"calls": 0, "ms": 0.0})
                    row["calls"] += 1
                    row["ms"] += own / 1e6

        return patch.object(owner, attribute, measured)

    def observe(window, name, call, *args):
        nonlocal active, place
        place = opens[-1], window
        active = opens[-1][window] = {"total_ms": 0.0, "phases": {}}
        stack.append(0)
        begin = perf_counter_ns()
        try:
            return call(*args)
        finally:
            elapsed = perf_counter_ns() - begin
            active["total_ms"] = elapsed / 1e6
            active["phases"]["other"] = {name: {"calls": 1, "ms": (elapsed - stack.pop()) / 1e6}}
            active = None

    def request(server, message):
        nonlocal opened
        opened = message.get("method") == "textDocument/didOpen"
        if not opened:
            return handle(server, message)
        path = Path(lsp_server.path_from_uri(message["params"]["textDocument"]["uri"]))
        opens.append({"document": _module_name(path, workload)})
        return observe("notification", "Server.handle", handle, server, message)

    def rest(server, inbox):
        if not opened:
            return idle(server, inbox)
        return observe("idle", "_idle", idle, server, inbox)

    discovery_depth = 0

    def trace(phase, owner, name, *, discovery_only=False):
        original = getattr(owner, name)
        module_check = owner is BufferStore and name == "_check"
        discover = phase == "discovery" and not discovery_only

        def measured(*args, **kwargs):
            nonlocal discovery_depth
            if active is None or discovery_only and (not discovery_depth or checking):
                return original(*args, **kwargs)
            if discover: discovery_depth += 1
            stack.append(0)
            below.append(0)
            if module_check:
                modules.append(args[1])
                checking.append({})
                scopes.append([])
            begin = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - begin
                if discover: discovery_depth -= 1
                own = elapsed - stack.pop()
                stack[-1] += elapsed
                inner = below.pop()
                if below: below[-1] += elapsed
                row = active["phases"].setdefault(phase, {}).setdefault(
                    f"{owner.__name__}.{name}", {"calls": 0, "ms": 0.0})
                row["calls"] += 1
                row["ms"] += own / 1e6
                # The same two clock readings serve the phase and the module.
                if module_check:
                    modules.pop()
                    scopes.pop()
                    checked(args[1], own, elapsed - inner, checking.pop())

        static = isinstance(getattr_static(owner, name), staticmethod)
        return patch.object(owner, name, staticmethod(measured) if static else measured)

    from contextlib import ExitStack

    with (ExitStack() as hooks,
          patch.object(ArenaProvenance, "converge", fixed_point),
          patch.object(lsp_server.Server, "handle", request), patch.object(lsp_server, "_idle", rest),
          trace("discovery", BufferStore, "_start"), trace("discovery", lsp_server.OverlayLoader, "discover"),
          trace("module checks", BufferStore, "_check"), trace("module checks", lsp_server.OverlayLoader, "check"),
          trace("indexing", IndexStore, "index"), trace("indexing", IndexStore, "_recheck"),
          trace("indexing", lsp_server.Server, "_index_declarations"),
          trace("indexing", lsp_server.Server, "_index_imports"),
          trace("gc", lsp_server.gc, "collect")):
        from crank_lang.frontend import frontend
        for owner, name in ((BufferStore, "_text"), (BufferStore, "_follow"),
                            (frontend, "lex"), (frontend.Parser, "program")):
            if hasattr(owner, name):
                hooks.enter_context(trace("discovery", owner, name, discovery_only=True))
        for hook in _check_subphases():
            hooks.enter_context(subphase(*hook))
        for hook in _check_details():
            hooks.enter_context(detail(*hook))
        # The compiler imports phase where it marks one, so its marks arrive here.
        if compiler_profile is not None:
            hooks.enter_context(patch.object(compiler_profile, "phase", marked))
        yield opens


def stdio_report(events, begin, end, *, references_first=False):
    """Inclusive timers overlap. Only the handle and idle windows are disjoint."""
    first = "references" if references_first else "definition"
    stages = {"edit": {}, "idle": {}, first: {}}
    passes = {}
    for phase, name, path, start, stop in events:
        if phase not in stages:
            raise AssertionError(f"expected {first} first, observed {phase}")
        row = stages[phase].setdefault(name, {"calls": 0, "ms": 0, "during_request_ms": 0})
        row["calls"] += 1
        row["ms"] += (stop - start) / 1e6
        row["during_request_ms"] += max(0, min(stop, end) - max(start, begin)) / 1e6
        if path is not None:
            counts = row.setdefault("by_module", {})
            counts[path] = counts.get(path, 0) + 1
            if name in ("_check", "_recheck"):
                passes[path] = passes.get(path, 0) + 1
    if any(stages[phase].get("handle", {}).get("calls") != 1 for phase in ("edit", first)):
        raise AssertionError(f"expected one edit and {first} in the stdio trace")
    accounted = sum(stage.get(key, {}).get("during_request_ms", 0)
                    for stage, key in ((stages["edit"], "handle"), (stages["idle"], "_idle"),
                                       (stages[first], "handle")))
    total = (end - begin) / 1e6
    # Count actual passes per file across diagnostics, idle indexing and the
    # query. Different importers can legitimately check the same file.
    return {f"{first}_ms": total, "outside_handlers_and_idle_ms": total - accounted, "inclusive": stages,
            "module_passes": sum(passes.values()), "repeat_passes": sum(passes.values()) - len(passes),
            "repeated_modules": {path: count for path, count in passes.items() if count > 1}}


def profile_stdio(workload, initialize, entry, imported, text, navigation, answers, timeout, *, references_first=False):
    """Separate semantic replay with stdio and the production idle loop."""
    import json
    import sys
    import tempfile
    from tools.bench.benchmark_lsp import Client, edit_before_navigation

    window = []

    class ProfileClient(Client):
        def __init__(self, **options):
            super().__init__(command=[sys.executable, "-m", "tools.bench.profile_lsp_cold",
                                      str(workload), str(output)], **options)

        def request(self, method, params):
            if method != NAVIGATION[1 if references_first else 0]:
                return super().request(method, params)
            window.append(perf_counter_ns())
            answer = super().request(method, params)
            window.append(perf_counter_ns())
            return answer

    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "trace.json"
        edit_before_navigation(initialize, entry, imported, text, navigation, answers, timeout,
                               client_factory=ProfileClient, references_first=references_first)
        trace = json.loads(output.read_text())
        # Openings are objects, timed events are arrays.
        report = stdio_report([row for row in trace if not isinstance(row, dict)], *window,
                              references_first=references_first)
        report["opens"] = [row for row in trace if isinstance(row, dict)]
        return report


if __name__ == "__main__":
    import json
    import sys
    from crank_lang.tooling.lsp_server import serve

    with trace_opens(Path(sys.argv[1])) as opens, trace_stdio(Path(sys.argv[1])) as events:
        status = serve()
    Path(sys.argv[2]).write_text(json.dumps([*opens, *events]))
    raise SystemExit(status)
