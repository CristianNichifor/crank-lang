"""Measure proposed interpreter test selection after every case actually ran."""
from collections import deque
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile

from crank_lang.frontend.frontend import Node, StaticTable, Ty
from crank_lang.incremental.module_cache import compiler_digest
from crank_lang.semantics.host_uses import HostUses
from crank_lang.tooling.run_tests import failure_line


FORMAT = "crank.test-selection-shadow.v1"


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value):
    return sha256(_encode(value)).hexdigest()


def _closure_functions(ir):
    # The escaping-closure pass emits either a code/environment pair or
    # an enum with buffer variants. Both use the same helper families.
    # Retain callers of every family, including narrowed dispatchers whose
    # indirect fallback might reach another literal of the same signature.
    signatures = {name for name, node in ir.records.items() if node.attrs.get("closure_value")}
    table = ir.closure_environments
    if not isinstance(table, dict) or signatures != table.keys():
        raise ValueError("incomplete closure signature table")
    seen = set()
    for signature, environments in table.items():
        if (not isinstance(signature, str) or not signature.startswith("ClosureFn_") or not signature.removeprefix("ClosureFn_").isdecimal()
                or ir.records[signature].kind not in ("type", "enum") or not isinstance(environments, tuple)):
            raise ValueError("unrecognized closure signature")
        # A signature can be declared without any value being constructed.
        for env in environments:
            if (not isinstance(env, str) or not env.startswith("ClosureEnv_")
                    or not env.removeprefix("ClosureEnv_").isdecimal() or env in seen
                    or env not in ir.records or ir.records[env].kind != "type"):
                raise ValueError("unrecognized closure environment")
            seen.add(env)
    if seen != {name for name in ir.records if name.startswith("ClosureEnv_")}:
        raise ValueError("incomplete closure environment table")
    if not table: return set()
    functions = {name for name in ir.functions
                 if name.startswith(("closure_make_", "closure_entry_", "closure_body_", "closure_call_"))}
    for env in seen:
        index = env.removeprefix("ClosureEnv_")
        if f"closure_make_{index}" not in functions or f"closure_body_{index}" not in functions:
            raise ValueError("unresolved closure helpers")
    return functions


def _context(ir, steps, memory_limit):
    # compiler_digest covers the Python interpreter implementation as well
    # as the compiler. This mode never invokes the C or JS runtime.
    driver = Path(__file__).resolve().parents[2] / "crank.py"
    return _digest({
        "compiler": compiler_digest(), "driver": sha256(driver.read_bytes()).hexdigest(),
        "platform": sys.platform, "backend": "interpreter", "steps": steps, "memory_limit": memory_limit,
        "lock": getattr(ir, "lock_sha256", None), "modules": ir.module_names,
        "closures": ir.closure_environments,
        "records": {name: n.dump() for name, n in ir.records.items()},
        "contexts": {name: n.dump() for name, n in ir.contexts.items()},
    })


def _table(table):
    """A digest of everything the interpreter reads from a constant, or None."""
    if (not isinstance(table.name, str) or not isinstance(table.ty, Ty) or type(table.values) is not tuple
            or table.key is not None and not isinstance(table.key, str)):
        return None
    # Folding produces only these types (constant_values.py). JSON keeps them
    # distinct, including true and 1. Anything else is not understood here.
    pending = [table.values]
    while pending:
        for value in pending.pop():
            kind = type(value)
            if kind is tuple: pending.append(value)
            elif kind not in (int, bool, str, type(None)): return None
    return _digest([table.name, table.key, table.symbol, str(table.ty), table.values])


def _tables(function, known):
    """Digests of all static table reads in a fixed order. None marks an unreadable table."""
    found, pending = [], [function]
    while pending:
        value = pending.pop()
        if isinstance(value, StaticTable):
            if id(value) not in known: known[id(value)] = _table(value)
            found.append(known[id(value)])
        elif isinstance(value, Node):
            pending.extend((value.attrs, value.children, value.value))
        elif isinstance(value, dict):
            pending.extend(value[key] for key in sorted(value))
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    return found


def _body(function, known):
    # Inspect the dump too. HostUses handles calls, references and implicit
    # destruction, but indirect dispatch has no complete static edge set.
    # A static table's dump contains a symbol with a short checksum rather
    # than its values, so the values are fingerprinted separately.
    body = function.dump()
    reasons = set()
    reads = 0
    pending = [body]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if value.get("indirect"): reasons.add("indirect")
            # Spawns are direct worker calls after lowering. The owner
            # table is authoritative, but retain the marker independently.
            if "task_spawn" in value or "task_parallel" in value: reasons.add("task")
            if "static_table" in value or value.get("kind") == "static_table": reads += 1
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    shape = _unlocated(body)
    if not reads: return _digest(body), reasons, _digest(shape)
    tables = _tables(function, known)
    # Each read in the dump needs one understood table. A missing, extra or
    # unreadable one keeps the caller selected.
    if len(tables) != reads or None in tables: reasons.add("static-table")
    return _digest([body, tables]), reasons, _digest([shape, tables])


_POSITION = ("line", "column", "start", "end")


def _unlocated(value):
    """A node dump without positions. The file name and all other content stay.

    This only labels a difference that already selects the test. It never
    decides selection, because traps and failure lines report positions.
    """
    if isinstance(value, dict):
        node = "kind" in value and all(key in value for key in _POSITION)
        return {key: _unlocated(item) for key, item in value.items() if not (node and key in _POSITION)}
    if isinstance(value, list):
        return [_unlocated(item) for item in value]
    return value


def _dependencies(graph, roots):
    """Propagate test membership through shared callees in bounded groups."""
    # A bit is local to one group. Even with many unrelated tests a function
    # only needs a small mask. Queue all roots first so siblings reaching the
    # same helper send their bits through its outgoing edges together.
    for start in range(0, len(roots), 64):
        group = roots[start:start + 64]
        if len(group) == 1:
            yield sorted(graph.reachable(group))
            continue
        reached = {}
        for index, name in enumerate(group):
            reached[name] = reached.get(name, 0) | (1 << index)
        pending = deque(reached)
        queued = set(reached)
        while pending:
            name = pending.popleft()
            queued.remove(name)
            mask = reached[name]
            for edge in graph.direct(name)[1]:
                target = edge.target
                old = reached.get(target, 0)
                combined = old | mask
                if combined == old: continue
                reached[target] = combined
                # A longer path or a cycle can add tests after a visit.
                if target not in queued:
                    queued.add(target)
                    pending.append(target)
        rows = [[] for _ in group]
        for name in sorted(reached):
            mask = reached[name]
            while mask:
                bit = mask & -mask
                rows[bit.bit_length() - 1].append(name)
                mask ^= bit
        yield from rows


def _dependency_parts(name, function, tables, reuse):
    digest, reasons, shape = _body(function, tables)
    if reuse:
        return _encode((name, digest)), reasons, _encode((name, shape))
    return (name, digest), reasons, (name, shape)


def _dependency_digest(parts):
    # Joining pre-encoded elements with the compact JSON separators produces
    # exactly the prior v1 digest, including escaped and non-ASCII names.
    result = sha256(b"[")
    result.update(b",".join(parts))
    result.update(b"]")
    return result.hexdigest()


def _cases(ir, selected):
    graph, bodies, tables, rows = HostUses(ir), {}, {}, []
    closures = _closure_functions(ir)
    roots = [ir.tests[case.index].value for case in selected]
    if any(root not in ir.functions for root in roots): raise ValueError("unresolved test function")
    # Every name is a function. More memberships than functions guarantees
    # sharing. Encode each element once across all groups then. Keep ordinary
    # whole-row encoding for isolated tests and small dependency sets.
    dependencies = list(_dependencies(graph, roots))
    reuse = sum(map(len, dependencies)) > len(ir.functions)
    row_digest = _dependency_digest if reuse else _digest
    for case, names in zip(selected, dependencies, strict=True):
        reasons, digests, shapes = set(), [], []
        for name in names:
            if name not in bodies:
                bodies[name] = _dependency_parts(name, ir.functions[name], tables, reuse)
                # Record external effects once per function, including
                # workers and closures reached via cleanup or references.
                always = bodies[name][1]
                always.update(graph.direct(name)[0])
                if name in ir.task_functions: always.add("task")
                if name in closures: always.add("closure")
            digest, always, shape = bodies[name]
            reasons.update(always)
            digests.append(digest)
            shapes.append(shape)
        rows.append({"index": case.index, "name": case.name, "dependencies": names,
                     "digest": row_digest(digests), "shape": row_digest(shapes),
                     "always": sorted(reasons)})
    return rows


def _snapshot(ir, selected, steps, memory_limit):
    if ir.foreign_functions or ir.native_providers or getattr(ir, "c_inputs", ()):
        return None, [], "foreign"
    if ir.imported or any(name not in ir.functions for name in ir.task_functions):
        return None, [], "unsupported"
    try:
        return _context(ir, steps, memory_limit), _cases(ir, selected), None
    except (TypeError, ValueError, KeyError, RecursionError, OverflowError):
        # New IR shapes or values without a deterministic encoding must
        # never be mistaken for an unchanged dependency.
        return None, [], "unsupported"


def _read_report(path):
    exists = path.exists()
    if path.is_symlink() or (exists and not path.is_file()):
        raise ValueError(f"Expected a regular selection report file: {path}")
    return path.read_bytes() if exists else None


def _previous(path, entry, raw):
    if raw is None: return None
    try:
        prior = json.loads(raw.decode("utf-8"))
        if (isinstance(prior, dict) and prior.get("format") == FORMAT and prior.get("entry") == entry
                and prior.get("backend") == "interpreter" and "context" in prior
                and isinstance(prior.get("failed"), list) and isinstance(prior.get("executed"), list)
                and isinstance(prior.get("tests"), list) and len(prior["tests"]) == len(prior["executed"])
                and all(isinstance(row, dict) and row.get("index") == i and row.get("name") == prior["executed"][i]
                        and "digest" in row and isinstance(row.get("always"), list)
                        for i, row in enumerate(prior["tests"]))
                and prior.pop("report_digest", None) == _digest(prior)):
            return prior
    except (ValueError, RecursionError):
        pass
    raise ValueError(f"Refusing to overwrite an unrelated or invalid selection report: {path}")


def _publish(path, report, original):
    report["report_digest"] = _digest(report)
    out = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(out.name)
    try:
        with out:
            json.dump(report, out, sort_keys=True, indent=2)
            out.write("\n")
        if original is None:
            # Never replace a file created since the first observation.
            os.link(temporary, path)
        else:
            # Compare the exact bytes we validated, including edits that
            # preserve the decoded JSON. Do not parse and hash it twice.
            if _read_report(path) != original:
                raise ValueError(f"Selection report changed during this comparison: {path}")
            os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def record(path, typed, name, selected, failed, *, memory_limit=None, steps=None):
    """Report one completed interpreter run. The report never controls execution."""
    try:
        path, entry = Path(path), str(Path(name).resolve())
        target = str(path.resolve())
        if target == entry or target in getattr(typed, "source_inputs", {}):
            raise ValueError(f"A selection report cannot replace source input: {path}")
        original = _read_report(path)
        report = _compare(entry, typed, selected, failed, steps, memory_limit, _previous(path, entry, original))
        _publish(path, report, original)
        return report
    except OSError as error:
        raise ValueError(f"Could not record selection shadow at {path}: {error}") from error


def _compare(entry, typed, selected, failed, steps, memory_limit, previous):
    names = [case.name for case in selected]
    if len(selected) != len(typed.tests) or any(c.index != i for i, c in enumerate(selected)):
        raise ValueError("Selection shadow requires an unfiltered test run")
    context, rows, reason = _snapshot(typed, selected, steps, memory_limit)
    if reason is None:
        if previous is None: reason = "cold"
        elif previous["failed"]: reason = "previous-failure"
        elif previous["context"] != context: reason = "context"
        elif previous["executed"] != names: reason = "inventory"
        else: reason = "compare"
    if not rows:
        rows = [{"index": c.index, "name": c.name, "dependencies": [], "digest": None, "always": [reason]}
                for c in selected]
    predicted, prefixes = [], []
    for row, case in zip(rows, selected, strict=True):
        why = reason
        if reason == "compare":
            old = previous["tests"][case.index]
            if row["always"] or old["always"]: why = "external"
            elif row["digest"] != old["digest"]:
                why = "changed"
                # Both outcomes stay selected. A report written before
                # shapes existed gives no basis for the distinction.
                if isinstance(old.get("shape"), str):
                    row["change"] = "moved" if row["shape"] == old["shape"] else "edited"
            else: why = "unchanged"
        row["reason"] = why
        if why != "unchanged":
            predicted.append(case.name)
            prefixes.append(failure_line(case, "", "interpreter"))
    report = {"format": FORMAT, "entry": entry, "backend": "interpreter", "context": context,
              "mode": "affected" if reason == "compare" else "all", "reason": reason,
              "selected": predicted, "executed": names, "failed": list(failed), "tests": rows,
              "missed_failures": [line for line in failed if not line.startswith(tuple(prefixes))]}
    return report
