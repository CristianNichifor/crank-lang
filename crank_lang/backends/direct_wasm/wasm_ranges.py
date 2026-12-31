"""Remove the checks that the values they test already decide.

A checked operation tests its operands wherever it stands. Written code often
settles the answer beforehand: `x % 10 + 48` fits a byte, an index a loop
condition has just bounded can take one more step, and `total * weight` cannot
overflow when both factors came from bytes. Expanding calls brings a callee's
checks next to the caller's constants, which only Wasm code shows.

drop_decided_checks() walks a function once in execution order and keeps, for
each integer local, an interval of the unsigned values it can hold:
- A constant, a narrow load, a mask, a remainder, a division, a shift by a
  constant and an add, subtract or multiply that cannot wrap give an interval
  from those of their operands. Everything else gives the full range.
- A comparison that decides a branch narrows the locals it compares on each
  side of it, and a trap guard narrows them for the code behind it.
- Control flow that meets keeps the locals known on every path, with the
  union of their intervals. A loop header forgets each local the loop writes
  unless both its entry value and all writes have a known upper bound.
- A write ends what was known of a local.
- A sum that cannot wrap is at least each of its terms, which is what the
  overflow check of an unsigned add asks.
- A comparison also orders its two operands, so the same question asked again,
  or its converse, has its answer. Both must still be the same values: a write
  gives a local a new name, and a cell of memory is named by its address, its
  width and the last instruction that could write memory (a store, a call, a
  bulk operation, or the start of a loop that holds one).

A signed comparison of two values below the sign bit equals the unsigned one.
Any other narrows a second interval, of the signed numbers a value can be. It
belongs to the value's name and to the width it was compared at, not to the
local, so a write to the counter or to its bound ends it by itself, and a loop
header knows nothing of a counter the loop writes. That interval decides
whether a signed step can overflow:
- `i < end` puts i at most one below the largest end, so i + 1 is at most end.
  A larger step needs an end that is known to be small enough, and a step down
  needs the same of the smallest value. `i <= end` alone allows the largest
  value, until `i == end` has left the loop.
- The check of r = a + c is (a ^ r) & (c ^ r) < 0, and of r = a - c it is
  (a ^ c) & (a ^ r) < 0. Each is true exactly when the mathematical result
  lies outside the type. So it is false for every a whose interval, moved by
  c, stays inside, provided that r is that sum: r must be named as this very
  value plus this constant at this width.
A `for` loop and its `while` are the same code here, so both lose the check.

An if whose condition is always false goes with its
arm, or leaves its else arm. The condition goes too, except for the parts that
write a local or do something intervals do not model (a load, a call): those
run as before, in the same order, and their value is dropped. A load goes only
when the same cell was read on every path to it, so it cannot be the first to
trap. A check that can fail for some value of an interval stays, so every trap that can happen does.

Only code without debug data may use this: offsets move. Functions without a
loop are left alone, since a check outside one costs little against the time
the walk takes in the compiler.
"""
from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, IF, LOCAL_GET,
                                                       LOCAL_SET, LOCAL_TEE, LOOP, MEMORY_COPY, MEMORY_FILL, RETURN,
                                                       UNREACHABLE, GLOBAL_GET, GLOBAL_SET, Unsupported, _leb,
                                                       _remember, _signed_leb, _stack_effect, _instructions)

M32, M64 = 0xffffffff, 0xffffffffffffffff
_TOP = (0, M64)
_GUARD = b'\x04\x40\x00\x0b'  # if; unreachable; end
_DROP = [0x1a, None, b'\x1a']
_ZERO = (0, 0, (), 0, 0, (), None)
_I32_EQZ, _I64_EQZ = 0x45, 0x50
_LOADS = {0x28: M32, 0x2d: 0xff, 0x2f: 0xffff, 0x31: 0xff, 0x33: 0xffff, 0x35: M32}
_WRITES_MEMORY = frozenset((CALL, 0x40, MEMORY_COPY, MEMORY_FILL))
_MEMORY = -1  # stands among the locals a loop writes
_EFFECTS = {0x1a: (1, 0), 0x1b: (3, 1), GLOBAL_SET: (1, 0), 0x01: (0, 0), 0x3f: (0, 1), 0x40: (1, 1),
            MEMORY_COPY: (3, 0), MEMORY_FILL: (3, 0), **{0xfc00 + sub: (1, 1) for sub in range(8)}}
_EQ, _NE, _LT, _GT, _LE, _GE = range(6)
_NOT = (_NE, _EQ, _GE, _LE, _GT, _LT)
# (relation, largest value, signed) of each integer comparison.
_COMPARE = {base + at: (relation, top, signed)
            for base, top in ((0x46, M32), (0x51, M64))
            for at, (relation, signed) in enumerate((
                (_EQ, False), (_NE, False), (_LT, True), (_LT, False), (_GT, True), (_GT, False),
                (_LE, True), (_LE, False), (_GE, True), (_GE, False)))}
_ARITHMETIC = {base + at: (name, top, bits)
               for base, top, bits in ((0x6a, M32, 32), (0x7c, M64, 64))
               for at, name in ((0, 'add'), (1, 'sub'), (2, 'mul'), (4, 'div'), (6, 'rem'), (7, 'and'), (8, 'or'),
                                (9, 'xor'), (10, 'shl'), (12, 'shr'))}


# One operand is a tuple (low, high, names, start, end, parts, about): its
# interval, the names of the locals that hold it, and its code
# out[start:end]. parts holds the operands of code that only computes and is
# None for code that must run. about is what a comparison may ask of it:
#   ('above', names)     a sum that cannot wrap is at least these
#   ('below', names)     subtracting a positive amount without wrap gives less
#   ('terms', a, b)      a sum that may wrap
#   ('compare' or 'signed', relation, a, b, top), ('not', about), ('and' or 'or', about, about)
#   ('xor', a, b), ('signs', xor, xor)      what an overflow check is made of
# A name is a number for one write of one local, so a local written since does
# not match it. A negative name stands for a cell of memory or for a named
# value plus a constant.
#
# The state of a path maps a local to its interval, a cell's name to the
# interval of its value, a local's name to (origin, origin) when it was copied
# from the value named origin, and two names to how the first compares with the
# second. Every entry is a pair, so one join serves all: a name stands for one
# write, so its origin is the same on every path that made it, and _BELOW with
# _NOT_ABOVE leaves _NOT_ABOVE in front. A name with a largest value (M32 or
# M64) maps to the interval of its signed number at that width, and two names
# with one are there when the first is at most the second as signed numbers.
_BELOW, _NOT_ABOVE = 2, 1
_LOCALS = 1 << 32  # a name is where the write stands times this, plus the local
_LOW, _HIGH, _NAMES, _START, _END, _PARTS, _ABOUT = range(7)
_TESTS = ('compare', 'signed', 'not', 'and', 'or')


def _tests(about):
    return about is not None and about[0] in _TESTS


def _interval(name, top, bits, a, b):
    """(low, high, pure) of a op b over unsigned intervals within 0..top."""
    low, high, other, limit = a[_LOW], min(a[_HIGH], top), b[_LOW], min(b[_HIGH], top)
    if name == 'add':
        return (low + other, high + limit, True) if high + limit <= top else (0, top, True)
    if name == 'sub':
        return (low - limit, high - other, True) if low >= limit else (0, top, True)
    if name == 'mul':
        return (low * other, high * limit, True) if high * limit <= top else (0, top, True)
    if name == 'div':  # a zero divisor traps
        return (low // limit, high // other, True) if other else (0, high, False)
    if name == 'rem':
        if not other:
            return 0, high, False
        return (low, high, True) if high < other else (0, min(high, limit - 1), True)
    if name == 'and':
        return 0, min(high, limit), True
    if name == 'or':
        return max(low, other), (1 << max(high, limit).bit_length()) - 1, True
    if name == 'xor':
        return 0, (1 << max(high, limit).bit_length()) - 1, True
    if other != limit or limit >= bits:
        return 0, high if name == 'shr' else top, True
    if name == 'shr':
        return low >> other, high >> other, True
    return (low << other, high << other, True) if high << other <= top else (0, top, True)


def _decided(relation, a, b, top):
    """1 or 0 when a relation b holds for all or for no values, else None."""
    low, high, other, limit = a[_LOW], min(a[_HIGH], top), b[_LOW], min(b[_HIGH], top)
    if relation in (_NE, _GE, _LE):
        opposite = _decided(_NOT[relation], a, b, top)
        return None if opposite is None else 1 - opposite
    if relation == _EQ:
        if high < other or limit < low:
            return 0
        return 1 if low == high == other == limit else None
    if relation == _GT:
        low, high, other, limit, a, b = other, limit, low, high, b, a
    if high < other:
        return 1
    if low >= limit:
        return 0
    about = a[_ABOUT]
    if about is not None and about[0] == 'above' and any(name in b[_NAMES] for name in about[1]):
        return 0
    return None


def _root(state, names):
    """The name every copy of a value shares, or None."""
    for name in names:
        if name > 0 and name in state:
            return state[name][0]
    return names[-1] if names else None


def _related(state, relation, a, b):
    """1 or 0 when an earlier comparison of the same two values decides this one."""
    first, second = _root(state, a[_NAMES]), _root(state, b[_NAMES])
    if first is None or second is None:
        return None
    if relation == _GT or relation == _LE:
        a, b = b, a
        first, second, relation = second, first, _LT if relation == _GT else _GE
    if relation != _LT and relation != _GE:
        return None
    if state.get((first, second), _TOP)[0] == _BELOW:
        return int(relation == _LT)
    # A previous element is in bounds if i <= length and i - k < i.
    # This proof belongs to this subtraction, never to the same offset
    # computed on another path where it might wrap.
    about = a[_ABOUT]
    if about is not None and about[0] == 'below':
        original = _root(state, about[1])
        if original == second or state.get((original, second), _TOP)[0]:
            return int(relation == _LT)
    return int(relation == _GE) if state.get((second, first), _TOP)[0] else None


def _signed(state, value, top):
    """(low, high) of the signed number that value is at the width of top."""
    low, high, half = value[_LOW], min(value[_HIGH], top), top >> 1
    if low > half:
        low, high = low - top - 1, high - top - 1
    elif high > half:
        low, high = -half - 1, half
    known = state.get((_root(state, value[_NAMES]), top))
    return (max(low, known[0]), min(high, known[1])) if known else (low, high)


def _order(state, a, b, top, less):
    """Narrow the signed numbers a and b by a < b, or by a <= b."""
    low, high = _signed(state, a, top)
    other, limit = _signed(state, b, top)
    for value, least, most in ((a, low, min(high, limit - less)), (b, max(other, low + less), limit)):
        if value[_NAMES] and least <= most:  # an empty interval is a path that never runs
            state[_root(state, value[_NAMES]), top] = least, most


def _step_fits(state, sums, about, top):
    """Whether about is the overflow check, at the width of top, of a step that
    cannot overflow."""
    (_, a, b), (_, c, d) = about[1:]
    # a + step: (a ^ sum) & (step ^ sum). a - step: (a ^ step) & (a ^ sum).
    step, total, back = (b, d, True) if b[_LOW] == b[_HIGH] else (c, d, False)
    if step[_LOW] != step[_HIGH] or not a[_NAMES] or not total[_NAMES]:
        return False
    root, name = _root(state, a[_NAMES]), _root(state, total[_NAMES])
    if _root(state, (c if back else b)[_NAMES]) != (root if back else name):
        return False
    offset, half = step[_LOW], top >> 1
    if sums.get(name) != (root, -offset & top if back else offset, top):
        return False
    if offset > half:
        offset -= top + 1
    if back:
        offset = -offset
    low, high = _signed(state, a, top)
    return low + offset >= -half - 1 and high + offset <= half


def _narrow(state, current, names, low, high):
    for name in names:
        local = name if name < 0 else name % _LOCALS
        if name in state if name < 0 else name in current[local]:
            known_low, known_high = state.get(local, _TOP)
            known_low, known_high = max(low, known_low), min(high, known_high)
            if known_low <= known_high:  # an empty interval is a path that never runs
                state[local] = known_low, known_high


def _assume(state, current, test, holds):
    """Narrow state by test being true or false."""
    kind = test[0] if test is not None else None
    if kind == 'not':
        _assume(state, current, test[1], not holds)
        return
    if kind == 'or' or kind == 'and':
        if holds == (kind == 'and'):
            _assume(state, current, test[1], holds)
            _assume(state, current, test[2], holds)
        return
    if kind != 'compare' and kind != 'signed':
        return
    _, relation, a, b, top = test
    if not holds:
        relation = _NOT[relation]
    if kind == 'signed':
        if relation == _GT or relation == _GE:
            a, b = b, a
        less = relation == _LT or relation == _GT
        _order(state, a, b, top, less)
        if not less and a[_NAMES] and b[_NAMES]:
            state[_root(state, a[_NAMES]), _root(state, b[_NAMES]), top] = _NOT_ABOVE, _NOT_ABOVE
        return
    low, high, other, limit = a[_LOW], min(a[_HIGH], top), b[_LOW], min(b[_HIGH], top)
    if relation == _GT or relation == _LE:
        low, high, other, limit, a, b = other, limit, low, high, b, a
        relation = _LT if relation == _GT else _GE
    if relation == _LT or relation == _GE:
        first, second = _root(state, a[_NAMES]), _root(state, b[_NAMES])
        if first is not None and second is not None:
            if relation == _LT:
                state[first, second] = _BELOW, _BELOW
            elif (second, first) not in state:
                state[second, first] = _NOT_ABOVE, _NOT_ABOVE
    if relation == _LT:
        _narrow(state, current, a[_NAMES], low, min(high, limit - 1))
        _narrow(state, current, b[_NAMES], max(other, low + 1), limit)
    elif relation == _GE:
        about = a[_ABOUT]
        if about is not None and about[0] == 'terms':
            _, first, second = about
            if any(name in b[_NAMES] for name in first[_NAMES]):
                # The sum is no less than its first term, so it did not wrap.
                low = max(low, first[_LOW] + second[_LOW])
                limit = min(limit, top - second[_LOW])
        _narrow(state, current, a[_NAMES], max(low, other), high)
        _narrow(state, current, b[_NAMES], other, min(limit, high))
    elif relation == _EQ:
        _narrow(state, current, a[_NAMES] + b[_NAMES], max(low, other), min(high, limit))
    else:
        if a[_NAMES] and b[_NAMES]:
            first, second = _root(state, a[_NAMES]), _root(state, b[_NAMES])
            if (first, second, top) in state:
                _order(state, a, b, top, True)
            if (second, first, top) in state:
                _order(state, b, a, top, True)
        for value, only, least, most in ((a, b, low, high), (b, a, other, limit)):
            if only[_LOW] == only[_HIGH]:
                _narrow(state, current, value[_NAMES], least + (least == only[_LOW]), most - (most == only[_LOW]))


def _join(known, state):
    """What holds on both of two paths; known is None before the first."""
    if known is None:
        return dict(state)
    joined = {}
    for local, (low, high) in known.items():
        other = state.get(local)
        if other is not None:
            joined[local] = (low if low < other[0] else other[0], high if high > other[1] else other[1])
    return joined


def _loop_writes(instructions, remainders=None):
    """Locals written in each loop, optionally bounding writes across all loops.

    A value immediately stored after unsigned remainder by a positive literal
    is below that literal. Any other loop write disqualifies the local, even
    a write inside a nested loop, conditional arm or a different loop.
    """
    writes, regions, loops = {}, [], []
    for at, (op, local, _) in enumerate(instructions):
        if op == LOCAL_SET or op == LOCAL_TEE:
            if loops:
                loops[-1].add(local)
                if remainders is not None and remainders.get(local) != M64:
                    limit = M64
                    operation = instructions[at - 1][0]
                    if at >= 2 and operation in (0x70, 0x82) and instructions[at - 2][0] in (0x41, 0x42):
                        divisor = _signed_leb(instructions[at - 2][2])
                        if divisor > 0:
                            limit = divisor - 1
                    remainders[local] = max(remainders.get(local, 0), limit)
        elif 0x36 <= op <= 0x3e or op in _WRITES_MEMORY:
            if loops:
                loops[-1].add(_MEMORY)
        elif op == BLOCK or op == IF:
            regions.append(False)
        elif op == LOOP:
            written = writes[at] = set()
            loops.append(written)
            regions.append(True)
        elif op == END and regions and regions.pop():
            written = loops.pop()
            if loops:
                loops[-1] |= written
    return writes


def _discard(out, value):
    """The code of value without the instructions that only compute it."""
    _, _, _, position, end, parts, _ = value
    if parts is None:
        return out[position:end] + [_DROP]
    last = out[end - 1]
    if last[0] == LOCAL_TEE:
        return out[position:end - 1] + [[LOCAL_SET, last[1], bytes((LOCAL_SET,)) + last[2][1:]]]
    kept = []
    for part in parts:
        kept += out[position:part[_START]]
        kept += _discard(out, part)
        position = part[_END]
    return kept + out[position:end - 1]


def _discard_condition(out, condition):
    # The condition can wait on the stack across unrelated loads or
    # writes before its consumer. Only replace its own instruction span.
    out[condition[_START]:condition[_END]] = _discard(out, condition)


def _skip_arm(instructions, at):
    """Index of the else or end that closes the region at runs in."""
    depth = 0
    while True:
        op = instructions[at][0]
        if op == BLOCK or op == LOOP or op == IF:
            depth += 1
        elif op == END:
            if not depth:
                return at
            depth -= 1
        elif op == ELSE and not depth:
            return at
        at += 1


class _Frame:
    """An open region: the operands below it, where its value starts, what
    every branch to its end agreed on, and the state an else starts with."""
    __slots__ = ('op', 'height', 'result', 'start', 'live', 'known', 'low', 'high', 'opener', 'condition', 'otherwise')

    def __init__(self, op, height, result, start, live):
        self.op, self.height, self.result, self.start, self.live = op, height, result, start, live
        self.known = self.condition = self.otherwise = None
        self.low, self.high, self.opener = M64, 0, -1


def _labels(raw):
    count, position = _leb(raw, 1)
    labels = set()
    for _ in range(count + 1):
        label, position = _leb(raw, position)
        labels.add(label)
    return labels


def _walk(instructions, arity, shift_bound=None, remainders=None):
    """(instructions, whether a check went), or None when an instruction has
    an unknown stack effect."""
    writes, count = _loop_writes(instructions, remainders), len(instructions)
    out, stack, frames, changed = [], [], [], False
    # live is False behind a region no path leaves at its end: what is known
    # there is nothing, and it must not weaken a region it cannot reach.
    state, current, live, at = {}, {}, True, 0
    if shift_bound is not None:
        # The inliner saw every call to this private function. Keep just
        # the count interval, with the usual invalidation on any write.
        parameter, width = shift_bound
        state[parameter] = 0, width - 1
    push, pop, emit = stack.append, stack.pop, out.append
    # memory is where memory may last have changed; cells were read since then.
    # sums maps the name of a value plus a constant to the two and their width.
    tokens, sums, cells, memory = {}, {}, [], 0

    def token(*key):
        """The name of the value that key computes."""
        return tokens.setdefault(key, -1 - len(tokens))

    def moved(value, offset, top):
        """The name of value plus offset, which wraps at top."""
        root = _root(state, value[_NAMES])
        name = token(root, offset) if top == M32 else token(root, offset, top)
        sums[name] = root, offset, top
        return name,

    def forget_memory():
        for name in cells:
            state.pop(name, None)
        cells.clear()

    def leave(label):
        """Record what a branch to label, or falling to its end, knows."""
        if live and label < len(frames):
            frame = frames[-1 - label]
            if frame.op != LOOP:
                frame.known = _join(frame.known, state)
                if frame.result:
                    low, high, *_ = stack[-1]
                    frame.low, frame.high = min(frame.low, low), max(frame.high, high)

    while at < count:
        item = instructions[at]
        op, immediate, raw = item
        at += 1
        here = len(out)
        if op == LOCAL_GET:
            names = current.get(immediate)
            if names is None:
                names = current[immediate] = (_LOCALS + immediate,)
            low, high = state.get(immediate, _TOP)
            push((low, high, names, here, here + 1, (), None))
            emit(item)
        elif op == LOCAL_SET or op == LOCAL_TEE:
            value = pop()
            low, high, names, start, _, _, about = value
            name = current[immediate] = (at * _LOCALS + immediate,)
            emit(item)
            if low or high != M64:
                state[immediate] = low, high
            else:
                state.pop(immediate, None)
            if names:
                root = _root(state, names)
                state[name[0]] = root, root
            if op == LOCAL_TEE:
                push((low, high, name + names[:1], start, here + 1, (value,), about))
        elif op == 0x41 or op == 0x42:
            number = _signed_leb(raw) & (M32 if op == 0x41 else M64)
            push((number, number, (), here, here + 1, (), None))
            emit(item)
        elif 0x28 <= op <= 0x35:
            address = pop()
            names, parts, known = (), None, None
            if address[_NAMES]:
                name = token(_root(state, address[_NAMES]), raw, memory)
                names, known = (name,), state.get(name)
                if known is None:
                    known = state[name] = 0, _LOADS.get(op, M64)
                    cells.append(name)
                else:
                    parts = (address,)  # it was read on every path to here
            low, high = known or (0, _LOADS.get(op, M64))
            push((low, high, names, address[_START], here + 1, parts, None))
            emit(item)
        elif 0x36 <= op <= 0x3e:
            pop()
            pop()
            emit(item)
            memory = at
            forget_memory()
        elif op in _ARITHMETIC:
            name, top, bits = _ARITHMETIC[op]
            b, a = pop(), pop()
            low, high, pure = _interval(name, top, bits, a, b)
            about, names = None, ()
            if name == 'add':
                if a[_NAMES] and b[_LOW] == b[_HIGH]:
                    names = moved(a, b[_LOW], top)
                if min(a[_HIGH], top) + min(b[_HIGH], top) <= top:
                    about = 'above', a[_NAMES] + b[_NAMES]
                else:
                    about = 'terms', a, b
            elif name == 'sub':
                if a[_NAMES] and b[_LOW] == b[_HIGH]:
                    names = moved(a, -b[_LOW] & top, top)
                    if 0 < b[_LOW] <= a[_LOW]:
                        about = 'below', a[_NAMES]
            elif name == 'xor':
                about = name, a, b
            elif (name == 'or' or name == 'and') and a[_ABOUT] is not None and b[_ABOUT] is not None:
                if _tests(a[_ABOUT]) and _tests(b[_ABOUT]):
                    about = name, a[_ABOUT], b[_ABOUT]
                elif name == 'and' and a[_ABOUT][0] == 'xor' == b[_ABOUT][0]:
                    about = 'signs', a[_ABOUT], b[_ABOUT]
            push((low, high, names, a[_START], here + 1, (a, b) if pure else None, about))
            emit(item)
        elif op in _COMPARE:
            b, a = pop(), pop()
            relation, top, signed = _COMPARE[op]
            answer = about = None
            if not signed or a[_HIGH] <= top >> 1 and b[_HIGH] <= top >> 1:
                answer, about = _decided(relation, a, b, top), ('compare', relation, a, b, top)
                if answer is None and a[_NAMES] and b[_NAMES]:
                    answer = _related(state, relation, a, b)
            elif relation == _LT and not b[_HIGH] and a[_ABOUT] is not None and a[_ABOUT][0] == 'signs':
                if _step_fits(state, sums, a[_ABOUT], top):
                    answer = 0
            else:
                about = 'signed', relation, a, b, top
                answer = _decided(relation, _signed(state, a, top) + _ZERO[_NAMES:],
                                  _signed(state, b, top) + _ZERO[_NAMES:], top)
            push((answer or 0, 1 if answer is None else answer, (), a[_START], here + 1, (a, b), about))
            emit(item)
        elif op == _I32_EQZ or op == _I64_EQZ:
            a, top = pop(), M32 if op == _I32_EQZ else M64
            answer = _decided(_EQ, a, _ZERO, top)
            about = ('not', a[_ABOUT]) if _tests(a[_ABOUT]) else ('compare', _EQ, a, _ZERO, top)
            push((answer or 0, 1 if answer is None else answer, (), a[_START], here + 1, (a,), about))
            emit(item)
        elif op == IF:
            condition = pop()
            if immediate is None:
                return None
            start = condition[_START]
            if not condition[_HIGH]:
                # The arm never runs. Its else, if any, always does.
                other = _skip_arm(instructions, at)
                _discard_condition(out, condition)
                changed = True
                at = other + 1
                if instructions[other][0] == ELSE:
                    frames.append(_Frame(BLOCK, len(stack), immediate != 0x40, len(out), live))
                    emit([BLOCK, immediate, bytes((BLOCK, immediate))])
                continue
            emit(item)
            if instructions[at][0] == UNREACHABLE and instructions[at + 1][0] == END:
                out += instructions[at:at + 2]
                at += 2
                _assume(state, current, condition[_ABOUT], False)
                continue
            frame = _Frame(IF, len(stack), immediate != 0x40, start, live)
            frame.opener, frame.condition, frame.otherwise = here, condition, dict(state)
            _assume(frame.otherwise, current, condition[_ABOUT], False)
            _assume(state, current, condition[_ABOUT], True)
            frames.append(frame)
        elif op == BLOCK or op == LOOP:
            if immediate is None:
                return None
            if op == LOOP:
                for local in writes[at - 1]:
                    if local == _MEMORY:
                        memory = at
                        forget_memory()
                    else:
                        entry = state.pop(local, None)
                        if entry is not None and remainders is not None and remainders[local] < M64:
                            state[local] = 0, max(entry[1], remainders[local])
                        current[local] = (at * _LOCALS + local,)
            frames.append(_Frame(op, len(stack), immediate != 0x40, here, live))
            emit(item)
        elif op == ELSE:
            frame = frames[-1]
            leave(0)
            del stack[frame.height:]
            emit(item)
            state, live, frame.otherwise = frame.otherwise, frame.live, None
        elif op == END:
            leave(0)
            frame = frames.pop()
            del stack[frame.height:]
            if frame.op != LOOP:
                if frame.otherwise is not None and frame.live:
                    frame.known = _join(frame.known, frame.otherwise)
                live = frame.known is not None
                state = frame.known if live else {}
                if frame.otherwise is not None and frame.opener == here - 1:
                    # Nothing is left of the arm.
                    out.pop()
                    _discard_condition(out, frame.condition)
                    changed = True
                    continue
            elif not live:
                state = {}
            emit(item)
            if frame.result:
                low, high = (frame.low, frame.high) if live and frame.op != LOOP else _TOP
                push((low, high, (), frame.start, len(out), None, None))
        elif op == BR_IF:
            condition = pop()
            if not condition[_HIGH]:
                _discard_condition(out, condition)
                changed = True
                continue
            leave(immediate)
            _assume(state, current, condition[_ABOUT], False)
            emit(item)
        elif op == BR or op == BR_TABLE or op == RETURN or op == UNREACHABLE:
            if op == BR_TABLE:
                pop()
                for label in _labels(raw):
                    leave(label)
            elif op == BR:
                leave(immediate)
            emit(item)
            if not frames:
                break
            # Nothing runs before the else or end that closes the region.
            at, live = _skip_arm(instructions, at), False
        else:
            effect = arity(immediate) if op == CALL else _EFFECTS.get(op) or _stack_effect(op)
            if effect is None:
                return None
            if op in _WRITES_MEMORY:
                memory = at
                forget_memory()
            pops, pushes = effect
            start = here
            for _ in range(pops):
                value = pop()
                start = value[_START]
            emit(item)
            if not pushes:
                continue
            if op == 0xad or op == 0xa7 and value[_HIGH] <= M32 or op == 0xac and value[_HIGH] <= M32 >> 1:
                # The same number at the other width, so still in those locals.
                low, high, names, _, _, _, about = value
                push((low, min(high, M32), names, start, here + 1, (value,),
                      about if about is not None and about[0] == 'above' else None))
            else:
                push((0, M64, (), start, here + 1, () if op == GLOBAL_GET else None, None))
    out += instructions[at:]
    return out, changed


def _drop_dead_temporaries(instructions):
    """instructions without the writes of a local that no read can see, and
    with each other write that is read at once made a local.tee.

    A local whose every read follows a write in the same straight stretch
    carries no value from one stretch to the next, so a write with no read
    before the next write or the end of its stretch is dead. A trap guard
    does not end a stretch: its arm goes nowhere."""
    crossing, unread, written, dead, kept = set(), {}, set(), [], []
    boundaries, emit, before = (BLOCK, LOOP, IF, ELSE, END), kept.append, _DROP
    for at, item in enumerate(instructions):
        op, local, raw = item
        if op == LOCAL_GET:
            if local in written:
                unread.pop(local, None)
            else:
                crossing.add(local)
            if before[0] == LOCAL_SET and before[1] == local:
                item = kept[-1] = [LOCAL_TEE, local, bytes((LOCAL_TEE,)) + raw[1:]]
                # The tee leaves the value for this read, so its write may be dead.
                unread[local] = len(kept) - 1
                before = item
                continue
        elif op == LOCAL_SET or op == LOCAL_TEE:
            if local in unread:
                dead.append((unread[local], local))
            unread[local] = len(kept)
            written.add(local)
        elif op in boundaries and not (op == IF and instructions[at + 1][0] == UNREACHABLE
                                       or op == END and before[0] == UNREACHABLE and kept[-2][0] == IF):
            dead += [(where, local) for local, where in unread.items()]
            unread.clear()
            written.clear()
        emit(item)
        before = item
    dead += [(where, local) for local, where in unread.items()]
    for where, local in dead:
        if local not in crossing:
            kept[where] = _DROP if kept[where][0] == LOCAL_SET else None
    return [item for item in kept if item is not None]


def drop_decided_checks(code, arity, *, shift_bound=None):
    """code without the checks and branches its own values decide; see the
    module comment. arity(index) is what a call pops and pushes."""
    if _GUARD not in code or b'\x03\x40' not in code:
        return code
    try:
        instructions = _instructions(code)
    except Unsupported:
        return code
    # Only track remainder bounds if the code may store one directly.
    rem = {} if any(pair in code for pair in (b'\x70\x21', b'\x70\x22', b'\x82\x21', b'\x82\x22')) else None
    walked = _walk(instructions, arity, shift_bound, rem)
    if walked is None or not walked[1]:
        return code
    kept = _drop_dead_temporaries(walked[0])
    code = b''.join([item[2] for item in kept])
    _remember(code, kept)
    return code
