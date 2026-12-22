"""Replay concrete task sites and their worker interfaces across pruning."""
from crank_lang.ir.pass_verify import _argument_type, failure, nodes


def _worker(ir, bind, call, fail):
    if call.kind != "call" or not call.children or "indirect" in call.attrs:
        fail(call, "task spawn requires a direct worker")
    callee, args = ir.call_parts(call)
    worker = ir.functions.get(callee)
    if worker is None or worker.value != callee or call.attrs.get("callee") != callee:
        fail(call, "task worker target is missing or stale")
    params = worker.attrs["params"]
    result = worker.attrs["return"]
    if len(args) != len(params) or result != call.attrs.get("resolved") or result != bind.attrs.get("resolved"):
        fail(call, "task worker signature disagrees with its handle")
    for index, (arg, param) in enumerate(zip(args, params)):
        mutable = arg.kind == "prefix" and arg.value == "mut"
        if mutable != bool(param.attrs.get("mutable")) or mutable and len(arg.children) != 1:
            fail(arg, "task worker operand has the wrong borrow mode")
        got = (arg.children[0] if mutable else arg).attrs.get("resolved")
        want = param.attrs["type"]
        injected = (mutable and want.name == "Allocator" and got is not None
                    and got.name in {"Arena", "Allocator", "NativeAllocator", "SystemAllocator"}
                    and call.attrs.get("allocator_injections", {}).get(index) == got)
        if not injected and not _argument_type(want, got):
            fail(arg, "task worker operand disagrees with the parameter type")
    # Heap specialization can replace allocator arguments with an integer
    # zero. These captures must retain their address-passing conventions.
    return callee, result, tuple((bool(p.attrs.get("readonly")), bool(p.attrs.get("ref_capture")))
                                 for p in params)


def sites(ir, name, stage, *, target=None, table=True):
    """IDs belong to a concrete function. Generic specializations can reuse them."""
    fn = ir.functions[name]

    def fail(node, reason):
        failure(stage, name, node, reason, target=target)

    spawns, moves, explicit, calls = {}, {}, [], set()
    workers = {}
    for node in nodes(fn.children):
        if node.kind == "bind" and node.children and "task_spawn" in node.children[0].attrs:
            call = node.children[0]
            meta = call.attrs["task_spawn"]
            if (not isinstance(meta, tuple) or len(meta) != 2 or meta[0] != node.value
                    or type(meta[1]) is not int or meta[1] <= 0 or meta[1] in workers):
                fail(call, "invalid or duplicate task spawn identity")
            identity = node.attrs.get("binding")
            if identity is None or identity in spawns:
                fail(node, "task spawn has no unique handle binding")
            workers[meta[1]] = identity, node.value, _worker(ir, node, call, fail)
            spawns[identity] = meta[1], node
            calls.add(id(call))
        if "task_spawn" in node.attrs and id(node) not in calls:
            fail(node, "task spawn lacks a handle binding")
        move = (node.kind == "prefix" and node.value == "move" and len(node.children) == 1
                and node.children[0].kind == "name")
        if move:
            identity = node.children[0].attrs.get("binding")
            moves.setdefault(identity, []).append(node)
            if "task_join" in node.attrs:
                explicit.append((identity, node))
        elif "task_join" in node.attrs:
            fail(node, "task join is not a handle move")
    for identity, node in explicit:
        number = node.attrs["task_join"]
        if type(number) is not int or identity not in spawns or spawns[identity][0] != number:
            fail(node, "task join names a different or missing spawn")
    for identity, (_, spawn) in spawns.items():
        if len(moves.get(identity, ())) != 1:
            fail(spawn, "task handle has missing or duplicate join")
    if table and bool(workers) != (name in ir.task_functions):
        fail(fn, "task table disagrees with live spawn sites")
    return tuple(workers.items()), tuple((key, node.attrs["task_join"]) for key, node in explicit)
