"""Expand calls to language functions in emitted Wasm code.

V8's baseline tier inlines no call, and a workload of a few milliseconds ends
before the optimising tier replaces it, so the backend expands calls itself.
Three kinds of callee are expanded:

- a leaf: at most MAX_LEAF_BYTES of code holding no call and no loop;
- a hot loop leaf: at most MAX_HOT_LOOP_BYTES of code holding no call, expanded
  only where the call sits inside a loop, or the caller calls itself or is
  called inside a loop, including one further private, single-site call.
  A private loop leaf with one site can move up to three times that many
  bytes into a repeatedly entered caller. This leaves just one copy and
  keeps an entry point for tier-up even after expansion;
- a function with exactly one call site that no export or wrapper reaches,
  whatever its size, as long as it holds no loop. Expanding it moves code
  rather than copying it, and the function becomes unreferenced.

The callee's body replaces the call verbatim inside a block: the arguments move
from the operand stack into locals, every return becomes a branch to the end of
that block and nothing else changes, so traps, evaluation order and cleanup are
those of the call. A caller whose calls are all expanded can become a leaf in
turn. A function never expands into itself, so expansion terminates.

Loops stay out of line unless the site is hot. V8 switches a function to
optimised code only when it is entered again, so a loop expanded into a
long-running caller would stay in the baseline tier for that whole activation,
while a called loop is optimised after a few calls. A call inside a loop already
runs in that long activation, and a caller that calls itself or is called
inside a loop is entered again often, so a small loop expanded there loses no
tier-up and saves a call per iteration. V8's optimising tier may not do this:
its inlining budget is a tenth of the caller's size. An argument pushed by
local.get or a constant is not copied when the callee never writes that
parameter (see _forwarded). Computed arguments that a block-free body reads
once each, first and in order, stay on the operand stack (see _stacked).

Leaf expansions in one caller never overlap, since a leaf holds no call, so
they share one pool of locals per caller and value type. A single-call-site
expansion may enclose later expansions, so it gets fresh locals.
"""
from crank_lang.backends.shared.wasm_binary import OP, VALTYPE, const, is_line_mark, local_set, uleb, unmarked_size
from crank_lang.backends.direct_wasm.wasm_code import (Unsupported, _instructions, _ONE_BYTE_ROWS, _TWO_BYTE_ROWS,
                       BLOCK, LOOP, IF, ELSE, END, RETURN, CALL,
                       BR, BR_IF, BR_TABLE, UNREACHABLE, LOCAL_GET, LOCAL_SET, LOCAL_TEE, _signed_leb, _stack_effect)

MAX_LEAF_BYTES = 256
MAX_HOT_LOOP_BYTES = 192
MAX_ROUNDS = 64
CONSTS = frozenset((0x41, 0x42))
CALL_INDIRECT = 0x11


class Function:
    """One defined function: parameter and local value types, result, code.

    decoded holds borrowed rows or a replacement list after inline_calls()."""
    __slots__ = ("params", "result", "locals", "code", "decoded")

    def __init__(self, params, result, locals_, code):
        self.params, self.result = tuple(params), result
        self.locals, self.code, self.decoded = list(locals_), code, None


class _Body:
    """A decoded callee: what an expansion needs, plus its calls."""
    __slots__ = ("types", "params", "result", "instructions", "unset", "calls", "loops", "size",
                 "written", "reads", "loop_calls")


def _body(function):
    """Decoded function, or None when it cannot be decoded or calls indirectly."""
    instructions = function.decoded
    if instructions is None:
        try:
            instructions = _instructions(function.code)
        except Unsupported:
            return None
    # A region is a block, a loop or one arm of an if. A write dominates every
    # later read inside its own region: control enters a region only at its
    # start and moves backwards only to a loop header. Any other read may see
    # the zero a fresh call frame holds, so that local is cleared on entry.
    regions, unset, calls, loops = [set(range(len(function.params)))], set(), [], False
    # Record loop calls while classifying this body. Later inlining rounds
    # only need to revisit instructions of functions whose code changed.
    loop_calls, outer_loop = set(), 0
    written, reads = set(), {}
    for op, immediate, _ in instructions:
        if op == CALL_INDIRECT:
            return None
        if op == CALL:
            calls.append(immediate)
            if outer_loop: loop_calls.add(immediate)
        elif op == BLOCK or op == LOOP or op == IF:
            regions.append(set())
            if op == LOOP:
                loops = True
                if not outer_loop: outer_loop = len(regions)
        elif op == ELSE:
            regions[-1] = set()
        elif op == END:
            if len(regions) == outer_loop: outer_loop = 0
            regions.pop()
            if not regions:
                return None
        elif op == LOCAL_SET or op == LOCAL_TEE:
            regions[-1].add(immediate)
            written.add(immediate)
        elif op == LOCAL_GET:
            reads[immediate] = reads.get(immediate, 0) + 1
            if not any(immediate in region for region in regions):
                unset.add(immediate)
    if len(regions) != 1:
        return None
    body = _Body()
    body.types = function.params + tuple(function.locals)
    body.params, body.result = len(function.params), function.result
    body.instructions, body.unset = instructions, sorted(unset)
    body.calls, body.loops, body.size = calls, loops, unmarked_size(function.code)
    body.written, body.reads, body.loop_calls = written, reads, loop_calls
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


def _stack_operator(body):
    """An operator whose operands are already on the caller's stack.

    A pair of computed arguments cannot be forwarded as local reads. If the
    leaf uses each argument once, in order, just replace the call with the
    operator. Even a trapping division then runs after both arguments. Match
    the complete body, including the optional dead tail after a final return.
    """
    args, code = body.params, body.instructions
    if args not in (2, 3) or not args < len(code) <= args + 3:
        return None
    operator = code[args]
    op = operator[0]
    if args == 3:
        if op != 0x1b: return None  # select
    elif _stack_effect(op) != (2, 1) or len(operator[2]) != 1:
        return None  # binary numeric comparisons and arithmetic only
    for index in range(args):
        if code[index][0] != LOCAL_GET or code[index][1] != index:
            return None
    if len(code) > args + 1 and code[args + 1][0] != RETURN: return None
    if len(code) > args + 2 and code[args + 2][0] != UNREACHABLE: return None
    return operator


def _forwarded(body, arguments):
    """Arguments the expansion reads directly instead of copying to a local.

    arguments holds, per parameter, the local.get or constant instruction that
    pushed it right before the call, or None. A parameter the callee never
    writes reads the caller local itself: no expanded code writes a caller
    local that an argument names, since leaf expansions hold no call,
    enclosing expansions use fresh locals, and the caller never offers a
    local.get of one of its pool locals (see inline_calls). A constant replaces
    a parameter read at most once, so the code does not grow."""
    forwarded = {}
    for index, argument in enumerate(arguments):
        if argument is None or index in body.written:
            continue
        if argument[0] == LOCAL_GET or body.reads.get(index, 0) <= 1:
            forwarded[index] = argument
    return forwarded


def _bare(instructions):
    """Whether the body needs no enclosing block: nothing branches to the
    function level except a return as its last instruction."""
    depth = 0
    for position, (op, immediate, _) in enumerate(instructions):
        if op == BLOCK or op == LOOP or op == IF:
            depth += 1
        elif op == END:
            depth -= 1
        elif op == BR_TABLE or (op == RETURN and position != len(instructions) - 1):
            return False
        elif (op == BR or op == BR_IF) and immediate >= depth:
            return False
    return True


def _stacked(body, forwarded, instructions):
    """How many leading parameters the body can take straight off the stack.

    The arguments that are not forwarded are still on the caller's operand
    stack, in order. When they are parameters 0..n-1, every forwarded one
    coming after them, and the body opens with local.get 0 .. local.get n-1
    and never reads or writes those parameters again, the local.set that
    stores each and the local.get that pushes it back cancel out: the body
    finds the same values at the same stack positions. Nothing is reordered,
    so traps and evaluation order are those of the call. Two kinds of body
    keep the ordinary form: one that ends by trapping, which returns nothing
    worth the saving, and one with a local to clear on entry, so that the
    arguments are always stored before any local is cleared."""
    count = body.params - len(forwarded)
    if count <= 0 or body.unset or len(instructions) <= count or instructions[-1][0] == UNREACHABLE:
        return 0
    for index in range(count):
        op, immediate, _ = instructions[index]
        if (op != LOCAL_GET or immediate != index or index in forwarded or index in body.written
                or body.reads.get(index) != 1):
            return 0
    return count


def _indexed(op, index):
    """Reuse the decoder's shared rows for canonical single-byte indices."""
    if index < 128:
        return _TWO_BYTE_ROWS[op][index]
    return [op, index, bytes((op,)) + uleb(index)]


def _expansion(body, mapping, forwarded, *, stack=False, debug_span=None):
    """Instruction rows replacing one call of body, given the caller locals it uses.

    forwarded maps a parameter to the instruction that replaces its reads; the
    caller has dropped the instruction that pushed that argument. A body whose
    only exit is falling off its end, or a final return, needs no block: its
    result is already on the operand stack, so the block, its branch and its
    end would only cost executed instructions. With stack set, such a body
    also leaves its leading arguments on the operand stack (see _stacked);
    an enclosing block could not reach them, and debuggers need the locals."""
    instructions = body.instructions
    if len(instructions) > 1 and instructions[-1][0] == UNREACHABLE and instructions[-2][0] == RETURN:
        instructions = instructions[:-1]  # dead code after the final return
    bare = _bare(instructions)
    if bare and instructions and instructions[-1][0] == RETURN:
        instructions = instructions[:-1]
    stacked = _stacked(body, forwarded, instructions) if stack and bare else 0
    parts = [_indexed(LOCAL_SET, mapping[index]) for index in reversed(range(stacked, body.params))
             if index not in forwarded]
    for index in body.unset:
        zero = const(0, body.types[index])
        parts.append([zero[0], None, zero])
        parts.append(_indexed(LOCAL_SET, mapping[index]))
    if not bare:
        parts.append(_TWO_BYTE_ROWS[BLOCK][VALTYPE[body.result][0] if body.result else 0x40])
    if debug_span is not None:
        debug_span.append(len(parts))
    if stacked:
        instructions = instructions[stacked:]
    depth = 0
    for row in instructions:
        op, immediate, _ = row
        if op == LOCAL_GET and immediate in forwarded:
            row = forwarded[immediate]
        elif op == LOCAL_GET or op == LOCAL_SET or op == LOCAL_TEE:
            row = _indexed(op, mapping[immediate])
        elif op == RETURN:
            row = _indexed(BR, depth)
        elif op == BLOCK or op == LOOP or op == IF:
            depth += 1
        elif op == END:
            depth -= 1
        parts.append(row)
    if debug_span is not None:
        debug_span.append(len(parts))
    if not bare:
        parts.append(_ONE_BYTE_ROWS[END])
    return parts


def _debug_expansion(body, mapping, forwarded, marks):
    """The debugger rewrites nested location markers in encoded fragments."""
    span = []
    code = [row[2] for row in _expansion(body, mapping, forwarded, debug_span=span)]
    # Only the body carries source locations. Keep argument stores, local
    # clearing and any surrounding result block outside the marked span.
    code.insert(span[1], marks[1])
    code.insert(span[0], marks[0])
    return b"".join(code)


# Cheap candidate filter only. The proof comes from the decoded calls below.
_SHIFT_GUARDS = {"i32": (32, const(32, "i32") + OP["i32.ge_u"], range(0x74, 0x79)),
                 "i64": (64, const(64, "i64") + OP["i64.ge_u"], range(0x86, 0x8b))}


_REPEAT_BYTE = 0x0101010101010101
_SPLAT = (OP["i64.extend_i32_u"], const(_REPEAT_BYTE, "i64"), OP["i64.mul"])
_SPLAT_BYTES = b"".join(_SPLAT)


def _specialize_splat(fn, instructions, param, byte):
    """Fold a private byte parameter replicated across a search word.

    bytes_find evaluates its operands into locals. Accept a copy only when
    its sole assignment is at function depth, before the use. Thus even a
    loop back edge can only observe the same byte.
    """
    copies, written = {}, set()
    depth = 0
    for at, (op, slot, _) in enumerate(instructions):
        if op in (BLOCK, IF, LOOP):
            depth += 1
        elif op == END:
            depth -= 1
        elif op in (LOCAL_SET, LOCAL_TEE):
            if (not depth and slot not in written and at and instructions[at - 1][0] == LOCAL_GET
                    and instructions[at - 1][1] == param):
                copies[slot] = at
            else:
                copies.pop(slot, None)
            written.add(slot)
    copies[param] = -1
    for at, (op, slot, _) in enumerate(instructions):
        if (op == LOCAL_GET and copies.get(slot, at) < at
                and tuple(row[2] for row in instructions[at+1:at+4]) == _SPLAT):
            word = const(byte * _REPEAT_BYTE, "i64")
            # The scalar tail also reads the byte. Reuse its unchanged
            # parameter there so ordinary dead-copy cleanup can drop the
            # snapshot. Leave any reads before the assignment untouched.
            rows = [*instructions[:at], [0x42, None, word], *instructions[at+4:]]
            if slot != param and slot >= len(fn.params):
                source = instructions[copies[slot] - 1]
                for pos in range(copies[slot] + 1, len(rows)):
                    if rows[pos][0] == LOCAL_GET and rows[pos][1] == slot:
                        rows[pos] = source
            fn.decoded = rows
            fn.code = b"".join(row[2] for row in fn.decoded)
            return


def _literal_arguments(functions, alive, keep, body):
    """Find bounded shifts and constant byte splats in private loops.

    Accept a literal immediately before the call or before a single
    local.get or constant supplying the final i64 search offset. A branch
    into this suffix would need an intervening end or loop header.
    One unknown caller invalidates the entire proof.
    """
    candidates, splats = {}, {}
    for index in alive:
        fn, decoded = functions[index], body(index)
        if decoded is None:
            return {}
        if index in keep or not decoded.loops or not fn.params:
            continue
        last = len(fn.params) - 1
        guard = _SHIFT_GUARDS.get(fn.params[last])
        if (guard and last not in decoded.written and guard[1] in fn.code
                and any(op in guard[2] for op, _, _ in decoded.instructions)):
            candidates[index] = last, guard[0]
        if _SPLAT_BYTES in fn.code:
            param = last - 1 if fn.params[last] == "i64" else last
            if param >= 0 and fn.params[param] == "i32" and param not in decoded.written:
                splats[index] = param, None
    if not candidates and not splats:
        return {}
    seen = set()
    for index in alive:
        caller = body(index)
        if not any(target in candidates or target in splats for target in caller.calls):
            continue
        before = previous = None
        for item in caller.instructions:
            op, target, _ = item
            if op == CALL and target in candidates:
                _, width = candidates[target]
                if (previous is None or previous[0] != (0x41 if width == 32 else 0x42)
                        or not 0 <= _signed_leb(previous[2]) < width):
                    del candidates[target]
                else:
                    seen.add(target)
            if op == CALL and target in splats:
                param, known = splats[target]
                literal = previous
                if param + 1 < len(functions[target].params):
                    literal = before if previous and previous[0] in (LOCAL_GET, 0x42) else None
                value = _signed_leb(literal[2]) if literal and literal[0] == 0x41 else -1
                if 0 <= value <= 255 and known in (None, value):
                    splats[target] = param, value
                else:
                    del splats[target]
            before, previous = previous, item
    for index, (param, value) in splats.items():
        if value is not None:
            _specialize_splat(functions[index], body(index).instructions, param, value)
    return {index: bound for index, bound in candidates.items() if index in seen}


def move_tail_equality(functions, alive, body, helper, budget):
    """Move the raw byte comparator into its only live caller on a hot path.

    The compiler emits calls to this helper only in language functions.
    Match a final length check returning the comparison directly, as in a
    map key lookup. On the equal-length arm no caller local is read after
    the call and no cleanup remains. The comparator can therefore use the
    pointer and length locals destructively and return from the caller.
    """
    owner = None
    for index in alive:
        caller = body(index)
        if caller is None: return False
        if helper in caller.calls:
            if owner is not None or caller.calls.count(helper) != 1: return False
            owner = index
    if owner is None or not any(owner in body(index).loop_calls for index in alive):
        return False
    rows = body(owner).instructions
    site = functions[owner]
    if site.result != "i32" or len(rows) < 11: return False
    # if (result i32); get left; get right; i32.load; get length;
    # call equal; else; i32.const 0; end; return; unreachable
    gate, left, right, load, length, invoke = rows[-11:-5]
    if (gate[2] != b"\x04\x7f" or left[0] != LOCAL_GET or right[0] != LOCAL_GET
            or load[0] != 0x28 or length[0] != LOCAL_GET or invoke[:2] != [CALL, helper]
            or b"".join(row[2] for row in rows[-5:]) != b"\x05\x41\x00\x0b\x0f\x00"):
        return False
    # Keep the right-hand load after the length test. Its value and the
    # comparator's tail offset need fresh slots. All indices must stay
    # one byte so the move never grows the combined instruction stream.
    fresh = len(site.params) + len(site.locals)
    if fresh + 1 >= 128: return False
    from crank_lang.backends.direct_wasm.direct_wasm_memory import bytes_equality_code
    code = bytes_equality_code()
    if len(code) > budget: return False
    mapping = (left[1], fresh, length[1], fresh + 1)
    parts = [row[2] for row in rows[:-10]]
    parts.extend((right[2], load[2], local_set(fresh)))
    for op, slot, raw in _instructions(code):
        if op in (LOCAL_GET, LOCAL_SET, LOCAL_TEE):
            raw = bytes((op, mapping[slot]))
        parts.append(raw)
    parts.extend(row[2] for row in rows[-5:])
    site.locals.extend(("i32", "i32"))
    site.code = b"".join(parts)
    site.decoded = None
    return True


def inline_calls(functions, keep=(), limit=MAX_LEAF_BYTES, hot_limit=MAX_HOT_LOOP_BYTES, compact=(), debug=None,
                 *, shift_bounds=None, byte_equality=None):
    """Expand calls in place in {function index: Function}.

    keep holds the functions something outside functions refers to (exports,
    wrappers); they are never treated as having a single call site. The only
    external index eligible for removal is the private byte_equality helper,
    when supplied for release builds. Returns (expanded, unreferenced):
    the functions expanded somewhere and those keep no longer reaches through
    calls, which the caller may drop from the module. A function in compact
    is expanded only at a single call site, never copied into several.
    When requested, collect shift bounds and fold constant byte splats on the final call graph."""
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
        repeated = set()
        complete = True
        for index in alive:
            caller = body(index)
            if caller is None:
                # An undecoded body can hide another site and prevent removal.
                complete = False
                continue
            repeated.update(caller.loop_calls)
            for callee in caller.calls:
                if callee in sites:
                    sites[callee] += 1
        chosen, operators = {}, {}
        for index in alive:
            decoded = body(index)
            if decoded is None or index in decoded.calls:
                continue
            if index in compact and (sites[index] != 1 or index in keep):
                continue
            if decoded.loops:
                # Hot only: see the module docstring.
                if decoded.calls: continue
                if decoded.size <= hot_limit:
                    chosen[index] = (decoded, "hot")
                elif complete and sites[index] == 1 and index not in keep and decoded.size <= 3 * hot_limit:
                    chosen[index] = (decoded, "move")
            elif sites[index] == 1 and index not in keep:
                chosen[index] = (decoded, False)
            elif not decoded.calls and decoded.size <= limit:
                chosen[index] = (decoded, True)
            # Debuggers need the expansion's parameter locations and markers.
            if not debug and index in chosen and (operator := _stack_operator(decoded)) is not None:
                operators[index] = operator
        # A per-record handler may hand parsing to a private function that
        # itself contains a loop. It cannot move into the handler, but can
        # still benefit from expanding small scanning loops. Stop at one
        # direct edge so a loop does not mark its entire call tree hot.
        inherited = set()
        for index in repeated & alive:
            handler = body(index)
            if handler is not None and index not in handler.calls:
                inherited.update(target for target in handler.calls
                                 if sites.get(target) == 1 and target not in keep)
        repeated.update(inherited)
        changed = False
        for index in alive:
            function, decoded = functions[index], body(index)
            if decoded is None: continue
            reentered = index in decoded.calls or index in repeated
            if not any(callee in chosen and callee != index
                       and (reentered or chosen[callee][1] not in ("move", "hot")
                            or (chosen[callee][1] == "hot" and callee in decoded.loop_calls))
                       for callee in decoded.calls):
                continue
            pool, shared, parts, kinds, done = pools.setdefault(index, {}), {}, [], [], False
            instructions = decoded.instructions
            line, inline_depth, call_sites = None, 0, {}
            # The pool outlives a round, so code expanded in an earlier round
            # can push a pool local right before a call that only now becomes
            # expandable, and this expansion may map its own locals onto that
            # slot. Such an argument is stored like a computed one. Slots added
            # during this round cannot occur in instructions.
            pooled = {slot for slots in pool.values() for slot in slots}
            for position, (op, immediate, raw) in enumerate(instructions):
                if op == BLOCK or op == LOOP or op == IF:
                    kinds.append(op)
                elif op == END and kinds:
                    kinds.pop()
                if debug and op == 0x42 and position + 1 < len(instructions) and is_line_mark(raw, instructions[position + 1][2]):
                    source, depth_change, call_site = debug.marker(raw)
                    if call_site is not None:
                        call_sites[position + 2] = call_site
                    inline_depth += depth_change
                    if source is not None and not inline_depth:
                        line = source
                if op == CALL and immediate in chosen and immediate != index:
                    callee, leaf = chosen[immediate]
                    if not reentered and (leaf == "move" or (leaf == "hot" and LOOP not in kinds)):
                        parts.append(instructions[position])
                        continue
                    if immediate in operators:
                        parts.append(operators[immediate])
                        expanded.add(immediate)
                        done = True
                        continue
                    site = call_sites.get(position)
                    pushed_at = position - 2 if site is not None else position
                    arguments = [None] * callee.params
                    for slot in range(callee.params):
                        start = pushed_at - callee.params + slot
                        if start < 0 or (instructions[start][0] == LOCAL_GET and instructions[start][1] in pooled):
                            continue
                        if all(instructions[at][0] == LOCAL_GET or instructions[at][0] in CONSTS
                               for at in range(start, pushed_at)):
                            arguments[slot] = instructions[start]
                    forwarded = _forwarded(callee, arguments)
                    # parts holds one item per instruction. Pushes are
                    # consecutive, so drop the forwarded ones from the end
                    # and keep the others in order.
                    if site is not None:
                        del parts[-2:]
                    if forwarded:
                        tail = parts[-callee.params:]
                        del parts[-callee.params:]
                        parts += [part for slot, part in enumerate(tail) if slot not in forwarded]
                    site = site or line
                    key = (immediate, tuple((slot, row[2]) for slot, row in forwarded.items()))
                    cached = shared.get(key) if leaf else None
                    # A repeated leaf site reuses the decoded expansion too:
                    # rows are shared and never changed in place.
                    if cached is None:
                        mapping = _slots(callee, function, pool if leaf else None)
                        code = None if debug else _expansion(callee, mapping, forwarded, stack=True)
                        if leaf:
                            shared[key] = mapping, code
                    else:
                        mapping, code = cached
                    if debug and site is not None:
                        code = _instructions(debug.expand(callee, immediate, mapping, forwarded, site, _debug_expansion))
                    elif code is None:
                        code = _expansion(callee, mapping, forwarded)
                    expanded.add(immediate)
                    done = True
                    parts += code
                else:
                    parts.append(instructions[position])
            if not done:
                continue
            function.code = b"".join([part[2] for part in parts])
            function.decoded = parts
            changed = True
        if not changed:
            break
    alive = reachable()
    unreferenced = set(functions) - alive
    if shift_bounds is not None:
        shift_bounds.clear()
        shift_bounds.update(_literal_arguments(functions, alive, keep, body))
    if (byte_equality is not None and debug is None
            and move_tail_equality(functions, alive, body, byte_equality, min(limit, 3 * hot_limit))):
        unreferenced.add(byte_equality)
    for index, (code, decoded) in bodies.items():
        if decoded is not None and code is functions[index].code:
            functions[index].decoded = decoded.instructions
    return expanded, unreferenced
