"""Which spawns of a program can run at the same time, and why the others cannot: the tasks of crank effects."""


def report(ir):
    """One entry per spawn, in source order: with the tasks it runs beside, or the reason that the caller runs it."""
    found = []
    for name in sorted(ir.task_functions): _block(ir.functions[name].children, name, found)
    return sorted(found, key=lambda entry: (entry["line"], entry["function"]))


def _block(body, function, found):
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
            found.append(entry)
            if "task_parallel" in node.attrs: pending[node.value] = entry
            else: entry.update(runs="caller", because=node.attrs["on_caller"])
        for key in ("body", "else"): _block(node.attrs.get(key, ()), function, found)
