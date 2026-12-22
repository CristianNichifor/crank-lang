"""Which spawns of a program can run at the same time, and why the others cannot: the tasks of crank effects."""

from crank_lang.frontend.frontend import core_module_path
from crank_lang.semantics.task_file_candidates import (
    bundled_read, file_group_body_exclusion, mut_name_binding, native_file_read_groups, read_parameters,
)


def report(ir, *, experimental_file_pairs=False, explain_file_pairs=False, deadline_group=None, write_groups=False,
           io_groups=False, windows_files=False):
    """One entry per spawn, in source order: with the tasks it runs beside, or the reason that the caller runs it."""
    found = []
    for name in sorted(ir.task_functions):
        body = ir.functions[name].children
        companions = {}
        if explain_file_pairs or (experimental_file_pairs and not write_groups and not io_groups):
            companions = _file_companions(body, ir, deadline_group)
        if explain_file_pairs or write_groups:
            from crank_lang.semantics.task_file_writes import native_file_write_groups
            for group in native_file_write_groups(body, ir).values():
                for write in group[1:]:
                    peers = [peer for peer in group[1:] if peer is not write]
                    companions[write.attrs["binding"]] = ("write", False, peers)
        candidates = _io_candidates(body, ir, windows_files) if io_groups or explain_file_pairs else {}
        _block(body, name, found, ir, companions, explain_file_pairs, candidates, windows_files)
    return sorted(found, key=lambda entry: (entry["line"], entry["function"]))


def _file_condition(flag, rights, windows_files, *, require_worker=True):
    hosts = "Linux, macOS or Windows"
    identity = "device and inode"
    win_identity = "volume serial and 128-bit file ID on exclusive stable synchronous local binary files"
    if windows_files:
        hosts, identity = "Windows", win_identity
    else:
        identity += " or, on Windows, " + win_identity
    return (f"{flag}, hosted {hosts} with at least two threads, enabled executor, no memory limit, "
            f"{rights}, distinct regular held files verified by {identity}" + (", available worker" if require_worker else ""))


def _io_candidates(body, ir, windows_files):
    """Describe full groups using the same checked spawns as native lowering."""
    from crank_lang.semantics.task_io import NETWORK_GRANT_SUSPENDING, native_io_operation, native_io_groups, native_pipe_steps, native_fiber_wait
    candidates = {}
    for group in native_io_groups(body, ir, windows_files=windows_files).values():
        spawns = group[1:]
        operations = [native_io_operation(node, ir) for node in spawns]
        parks = bool(native_fiber_wait(operations) or native_pipe_steps(operations) or NETWORK_GRANT_SUSPENDING.intersection(operations))
        condition = _file_condition("--parallel-io", "required rights on each handle", windows_files,
                                    require_worker=not parks)
        transfers = sum(op.startswith("net.") for op in operations)
        if transfers:
            if all(op.startswith("net.") or op == "compute" for op in operations):
                hosts = "Windows" if windows_files else "Linux, macOS or Windows"
                condition = (f"--parallel-io, hosted {hosts} with at least two threads, "
                             "enabled executor, no memory limit")
                if not parks: condition += ", available worker"
            if parks:
                condition += ", pending transfers release their execution slot"
            else:
                condition += ", first stream transfer on the caller"
                if transfers > 1:
                    condition += ", additional transfers use available task threads"
        if any(op in ("write", "sync", "user_file") for op in operations):
            condition += ", exclusive files, independent storage budgets, unobservable inter-file order"
        for spawn, op in zip(spawns, operations):
            candidates[spawn.attrs["binding"]] = {
                "kind": "guarded_io_pair" if len(spawns) == 2 else "guarded_io_group",
                "operation": op,
                "companions": [{"task": peer.value, "line": peer.token.line} for peer in spawns if peer is not spawn],
                "condition": condition,
                "fallback": "caller in spawn order",
            }
    return candidates


def _file_companions(body, ir, deadline_group):
    companions = {}
    for group in native_file_read_groups(body, ir, deadline_group=deadline_group).values():
        # The optional native deadline query returns the same spawns with
        # a clock and error mapping. Ordinary read groups are bare tuples.
        deadline = not isinstance(group, tuple)
        reads = (group.group if deadline else group)[1:]
        # Handles are scoped, so different groups may reuse the same names.
        for read in reads:
            peers = [peer for peer in reads if peer is not read]
            companions[read.attrs["binding"]] = ("read", deadline, peers)
    return companions


def _block(body, function, found, ir, companions, explain_file_pairs, candidates, windows_files):
    pending = {}  # handle -> its entry
    for node in body:
        waited = [handle for handle in node.attrs.get("task_wait", ()) if handle in pending]
        for handle in waited:
            others = [other for other in waited if other != handle]
            if others: pending[handle].update(runs="pool", beside=others)
            else:
                pending[handle].update(runs="caller", because=f"line {node.token.line} waits for it, and no other task is spawned before that")
        for handle in waited: del pending[handle]
        spawned = node.children[0].attrs.get("task_spawn") if node.kind == "bind" else None
        if spawned:
            entry = {"function": function, "line": node.token.line, "task": spawned[0]}
            reads = _file_read(node.children[0], ir)
            if reads is not None: entry["file_read"] = reads
            if companions and node.attrs.get("binding") in companions:
                action, deadline, peers = companions[node.attrs["binding"]]
                if len(peers) == 1:
                    candidate = {"kind": f"guarded_file_{action}_pair", "companion": peers[0].value,
                                 "companion_line": peers[0].token.line}
                    handles = "both"
                else:
                    candidate = {"kind": f"guarded_file_{action}_group",
                                 "companions": [{"task": peer.value, "line": peer.token.line} for peer in peers]}
                    handles = "all"
                candidate["condition"] = _file_condition(
                    f"--parallel-file-{action}s", f"{action} rights on {handles} handles", windows_files)
                if action == "write":
                    candidate["condition"] += ", exclusive files, independent storage budgets, unobservable inter-file order"
                if deadline:
                    candidate["deadline"] = True
                    candidate["condition"] += ", --file-read-deadlines and no observed expiry before dispatch"
                entry["conditional"] = candidate
                if explain_file_pairs:
                    entry["conditional"]["fallback"] = "caller in spawn order"
            elif explain_file_pairs:
                exclusion = _file_exclusion(node.children[0], reads, body, ir)
                if exclusion: entry["file_pair_excluded"] = exclusion
            if candidates and node.attrs.get("binding") in candidates:
                key = "io_candidate" if explain_file_pairs else "conditional"
                entry[key] = candidates[node.attrs["binding"]]
            found.append(entry)
            if "task_parallel" in node.attrs: pending[node.value] = entry
            else: entry.update(runs="caller", because=node.attrs["on_caller"])
        for key in ("body", "else"):
            _block(node.attrs.get(key, ()), function, found, ir, companions, explain_file_pairs, candidates, windows_files)


def _file_exclusion(call, reads, body, ir):
    """Diagnose only known reads, without inferring anything about live descriptors."""
    if call.kind != "call" or "indirect" in call.attrs: return None
    target, args = ir.call_parts(call)
    function = ir.functions.get(target)
    if function is None or not bundled_read(function, len(args)):
        return "the spawn forwards a read instead of calling the bundled read directly" if reads else None
    if not reads:
        return "the read requires named mutable file and buffer arguments and a literal or named offset"
    return file_group_body_exclusion(body, ir) or "the enclosing control flow or file representation is unsupported"


def _file_read(call, ir):
    """Recognize a bare read or exact forwarding chain, with simple spawn arguments.

    Only the resolved bundled read functions are trusted. A forwarding function
    must have nothing to execute except the call and return, with the same
    parameters and ownership modes. Missing facts leave this entry unclassified.
    This says nothing about the identity or kind of the open file.
    """
    if call.kind != "call" or "indirect" in call.attrs: return None
    target, actuals = ir.call_parts(call)
    if len(actuals) not in (2, 3): return None
    file_slot, buffer_slot = map(mut_name_binding, actuals[:2])
    if file_slot is None or buffer_slot is None or file_slot == buffer_slot: return None
    if len(actuals) == 3 and actuals[2].kind not in {"name", "literal"}: return None

    seen = set()
    while target in ir.functions and target not in seen:
        seen.add(target)
        function = ir.functions[target]
        params = read_parameters(function, len(actuals), ir)
        if params is None: return None
        if core_module_path(function.token) == "fs":
            operation = bundled_read(function, len(params))
            if operation is not None:
                return {"operation": operation, "file_argument": 0, "buffer_argument": 1}
            return None

        # A single returned direct call, with all parameters forwarded unchanged.
        if len(function.children) != 1: return None
        returned = function.children[0]
        if returned.kind != "return" or len(returned.children) != 1: return None
        forwarded = returned.children[0]
        if forwarded.kind != "call" or "indirect" in forwarded.attrs: return None
        target, args = ir.call_parts(forwarded)
        if len(args) != len(params): return None
        bindings = [param.attrs.get("binding") for param in params]
        if None in bindings: return None
        if [mut_name_binding(arg) for arg in args[:2]] != bindings[:2]:
            return None
        if len(args) == 3 and (args[2].kind != "name" or args[2].attrs.get("binding") != bindings[2]):
            return None
        callee = ir.functions.get(target)
        if callee is None or callee.attrs.get("return") != function.attrs.get("return"): return None
    return None
