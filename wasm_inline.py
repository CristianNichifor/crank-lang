"""Expand calls to language functions in emitted Wasm code.

V8's baseline tier inlines no call, and a workload of a few milliseconds ends
before the optimising tier replaces it, so the backend expands calls itself.
Two kinds of callee are expanded:

- a leaf: at most MAX_LEAF_BYTES of code holding no call and no loop;
- a function with exactly one call site that no export or wrapper reaches,
  whatever its size, as long as it holds no loop. Expanding it moves code
  rather than copying it, and the function becomes unreferenced.

The callee's body replaces the call verbatim inside a block: the arguments move
from the operand stack into locals, every return becomes a branch to the end of
that block and nothing else changes, so traps, evaluation order and cleanup are
those of the call. A caller whose calls are all expanded can become a leaf in
turn. A function never expands into itself, so expansion terminates.

Loops stay out of line on purpose. V8 switches a function to optimised code
only when it is entered again, so a loop expanded into a long-running caller
would stay in the baseline tier for that whole activation, while a called loop
is optimised after a few calls.

Leaf expansions in one caller never overlap, since a leaf holds no call, so
they share one pool of locals per caller and value type. A single-call-site
expansion may enclose later expansions, so it gets fresh locals.
"""
from wasm_binary import OP, VALTYPE, const, local_set, uleb
from wasm_code import (Unsupported, decode, BLOCK, LOOP, IF, ELSE, END, RETURN, CALL,
                       LOCAL_GET, LOCAL_SET, LOCAL_TEE)

MAX_LEAF_BYTES = 256
MAX_ROUNDS = 64
CALL_INDIRECT = 0x11


class Function:
    """One defined function: parameter and local value types, result, code."""
    __slots__ = ("params", "result", "locals", "code")

    def __init__(self, params, result, locals_, code):
        self.params, self.result = tuple(params), result
        self.locals, self.code = list(locals_), code


class _Body:
    """A decoded callee: what an expansion needs, plus its calls."""
    __slots__ = ("types", "params", "result", "instructions", "unset", "calls", "loops", "size")


def _body(function):
    """Decoded function, or None when it cannot be decoded or calls indirectly."""
    try:
        instructions = decode(function.code)
    except Unsupported:
        return None
    # A region is a block, a loop or one arm of an if. A write dominates every
    # later read inside its own region: control enters a region only at its
    # start and moves backwards only to a loop header. Any other read may see
    # the zero a fresh call frame holds, so that local is cleared on entry.
    regions, unset, calls, loops = [set(range(len(function.params)))], set(), [], False
    for op, immediate, _ in instructions:
        if op == CALL_INDIRECT:
            return None
        if op == CALL:
            calls.append(immediate)
        elif op == BLOCK or op == LOOP or op == IF:
            loops = loops or op == LOOP
            regions.append(set())
        elif op == ELSE:
            regions[-1] = set()
        elif op == END:
            regions.pop()
            if not regions:
                return None
        elif op == LOCAL_SET or op == LOCAL_TEE:
            regions[-1].add(immediate)
        elif op == LOCAL_GET and not any(immediate in region for region in regions):
            unset.add(immediate)
    if len(regions) != 1:
        return None
    body = _Body()
    body.types = function.params + tuple(function.locals)
    body.params, body.result = len(function.params), function.result
    body.instructions, body.unset = instructions, sorted(unset)
    body.calls, body.loops, body.size = calls, loops, len(function.code)
    return body


def _slots(body, caller, pool):
    """Caller locals for the callee's parameters and locals; pool None means fresh."""
    used, mapping = {}, []
    for valtype in body.types:
        if pool is None:
            mapping.append(len(caller.params) + len(caller.locals))
            caller.locals.append(valtype)
            continue
        slots = pool.setdefault(valtype, [])
        position = used.get(valtype, 0)
        used[valtype] = position + 1
        if position == len(slots):
            slots.append(len(caller.params) + len(caller.locals))
            caller.locals.append(valtype)
        mapping.append(slots[position])
    return mapping


def _expansion(body, mapping):
    """Code replacing one call of body, given the caller locals it uses."""
    parts = [local_set(mapping[index]) for index in reversed(range(body.params))]
    parts += [const(0, body.types[index]) + local_set(mapping[index]) for index in body.unset]
    parts.append(OP["block"] + (VALTYPE[body.result] if body.result else b"\x40"))
    depth = 0
    for op, immediate, raw in body.instructions:
        if op == LOCAL_GET or op == LOCAL_SET or op == LOCAL_TEE:
            raw = bytes((op,)) + uleb(mapping[immediate])
        elif op == RETURN:
            raw = OP["br"] + uleb(depth)
        elif op == BLOCK or op == LOOP or op == IF:
            depth += 1
        elif op == END:
            depth -= 1
        parts.append(raw)
    parts.append(OP["end"])
    return b"".join(parts)


def inline_calls(functions, keep=(), limit=MAX_LEAF_BYTES):
    """Expand calls in place in {function index: Function}.

    keep holds the functions something outside functions refers to (exports,
    wrappers); they are never treated as having a single call site. Calls to
    indices outside functions are left alone. Returns (expanded, unreferenced):
    the functions expanded somewhere and those keep no longer reaches through
    calls, which the caller may drop from the module."""
    keep = set(keep) & set(functions)
    bodies, pools, expanded = {}, {}, set()

    def body(index):
        function = functions[index]
        cached = bodies.get(index)
        if cached is None or cached[0] is not function.code:
            cached = bodies[index] = (function.code, _body(function))
        return cached[1]

    def reachable():
        alive, work = set(keep), list(keep)
        while work:
            decoded = body(work.pop())
            if decoded is None:
                return set(functions)
            for callee in decoded.calls:
                if callee in functions and callee not in alive:
                    alive.add(callee)
                    work.append(callee)
        return alive

    for _ in range(MAX_ROUNDS):
        alive = reachable()
        sites = dict.fromkeys(alive, 0)
        for index in alive:
            for callee in body(index).calls if body(index) else ():
                if callee in sites:
                    sites[callee] += 1
        chosen = {}
        for index in alive:
            decoded = body(index)
            if decoded is None or decoded.loops or index in decoded.calls:
                continue
            if sites[index] == 1 and index not in keep:
                chosen[index] = (decoded, False)
            elif not decoded.calls and decoded.size <= limit:
                chosen[index] = (decoded, True)
        changed = False
        for index in alive:
            function, decoded = functions[index], body(index)
            if decoded is None or not any(callee in chosen and callee != index for callee in decoded.calls):
                continue
            pool, shared, parts = pools.setdefault(index, {}), {}, []
            for op, immediate, raw in decoded.instructions:
                if op == CALL and immediate in chosen and immediate != index:
                    callee, leaf = chosen[immediate]
                    if not leaf:
                        raw = _expansion(callee, _slots(callee, function, None))
                    else:
                        if immediate not in shared:
                            shared[immediate] = _expansion(callee, _slots(callee, function, pool))
                        raw = shared[immediate]
                    expanded.add(immediate)
                parts.append(raw)
            function.code = b"".join(parts)
            changed = True
        if not changed:
            break
    return expanded, set(functions) - reachable()
