"""Which spawns of a program can run at the same time, and why the others cannot: the tasks of crank effects."""

from crank_lang.frontend.frontend import Ty, core_module_path
from crank_lang.frontend.traits import source_name


def report(ir):
    """One entry per spawn, in source order: with the tasks it runs beside, or the reason that the caller runs it."""
    found = []
    for name in sorted(ir.task_functions): _block(ir.functions[name].children, name, found, ir)
    return sorted(found, key=lambda entry: (entry["line"], entry["function"]))


def _block(body, function, found, ir):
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
            found.append(entry)
            if "task_parallel" in node.attrs: pending[node.value] = entry
            else: entry.update(runs="caller", because=node.attrs["on_caller"])
        for key in ("body", "else"): _block(node.attrs.get(key, ()), function, found, ir)


def _mut_name(node):
    if node.kind == "prefix" and node.value == "mut" and node.children[0].kind == "name":
        return node.children[0].attrs.get("binding")
    return None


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
    file_slot, buffer_slot = map(_mut_name, actuals[:2])
    if file_slot is None or buffer_slot is None or file_slot == buffer_slot: return None
    if len(actuals) == 3 and actuals[2].kind not in {"name", "literal"}: return None

    seen = set()
    while target in ir.functions and target not in seen:
        seen.add(target)
        function = ir.functions[target]
        params = function.attrs.get("params", ())
        if len(params) != len(actuals) or function.attrs.get("using"): return None
        file, into = params[:2]
        file_type = file.attrs["type"]
        record = ir.records.get(file_type.name)
        if (record is None or core_module_path(record.token) != "host"
                or source_name(record.value) != "FileAccess" or not file.attrs.get("mutable")
                or into.attrs["type"] != Ty("slice", Ty("u8")) or not into.attrs.get("mutable")):
            return None
        if len(params) == 3:
            position = params[2]
            if position.attrs["type"] != Ty("u64") or position.attrs.get("mutable") or position.attrs.get("readonly"):
                return None
        if core_module_path(function.token) == "fs":
            operation = source_name(target)
            if (operation, len(params)) in {("read", 2), ("read_at", 3)}:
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
        if [_mut_name(arg) for arg in args[:2]] != bindings[:2]:
            return None
        if len(args) == 3 and (args[2].kind != "name" or args[2].attrs.get("binding") != bindings[2]):
            return None
        callee = ir.functions.get(target)
        if callee is None or callee.attrs.get("return") != function.attrs.get("return"): return None
    return None
