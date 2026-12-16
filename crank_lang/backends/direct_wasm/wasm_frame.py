"""Forward and remove stores to the cells of a frame whose address stays put.

A function that starts by lowering the stack pointer owns the bytes between
the new and the old pointer. When every value derived from the new pointer is
used only as the address of a load or store, or to derive another such local,
no pointer to those bytes exists outside the function's locals: a callee, a
bulk memory instruction and a store through any other address cannot touch
them. A constant stored to such a cell is then what a later load of it reads,
and a store to a cell that no load in the function can read is dead.

What the emitter guarantees, and where (checked 2026-12-16):
- The stack pointer global is read in one place, the prologue
  (direct_wasm_memory.py:943), and written by the prologue (:960), the
  epilogue (:920) and the entry wrappers, which set it to a constant
  (direct_wasm_memory.py:3205-3220, direct_wasm.py:650 and :692,
  wasm_c_exports.py:106). No code adds to a value read from it: a frame takes
  bytes below the pointer it found (wasm_abi.py:19-25), so a callee's frame,
  and the frame of a body expanded in place, lie below the caller's.
- A frame address is only made by slot() from the frame local
  (direct_wasm_memory.py:526); arguments and results that live in memory
  travel as such an address on the operand stack, which _frame() treats as
  the address leaving.
- The entry wrappers address their slots by constants at or above the pointer
  they set (direct_wasm_memory.py:3204-3219, wasm_c_exports.py:102-106), so
  above every frame taken after them, and they hold no prologue.
- wasm_inline.py copies a body with its prologue and epilogue and renames
  locals only. A body expanded without a block (_expansion, "bare") can put
  its prologue first in a caller that has no frame; its frame is given back
  before the caller ends, so _frame() takes only a frame that is given back
  right before a return or the end of the code.
"""
from collections import Counter

from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, ELSE, END, GLOBAL_GET, GLOBAL_SET, IF, LOCAL_GET,
                                                         LOCAL_SET, LOCAL_TEE, LOOP, RETURN, Unsupported, _encode_s64, _leb,
                                                         _signed_leb, _stack_effect, decode)

_I32_CONST, _I64_CONST, _I32_EQZ, _I32_EQ, _I32_NE, _I32_ADD, _I32_SUB, _I32_AND = 0x41, 0x42, 0x45, 0x46, 0x47, 0x6a, 0x6b, 0x71
_FULL_STORES = {0x36: 0x28, 0x37: 0x29}
_LOAD_WIDTH = {0x28: 4, 0x29: 8, 0x2a: 4, 0x2b: 8, 0x2c: 1, 0x2d: 1, 0x2e: 2, 0x2f: 2, 0x30: 1, 0x31: 1, 0x32: 2,
               0x33: 2, 0x34: 4, 0x35: 4}
_STORE_WIDTH = {0x36: 4, 0x37: 8, 0x38: 4, 0x39: 8, 0x3a: 1, 0x3b: 2, 0x3c: 1, 0x3d: 2, 0x3e: 4}
_CONST_BLOCK = {_I32_CONST: 0x7f, _I64_CONST: 0x7e}
# A removed store's value may hold only these: none traps or writes.
_PURE = frozenset((LOCAL_GET, _I32_CONST, _I64_CONST, _I32_ADD, _I32_SUB, _I32_AND))
# The prologue ends within this many instructions: get, tee, guard, lower, set.
# These change neither memory nor a local, so a stored constant outlives them.
_KEEPS_RECENT = _PURE | frozenset(_LOAD_WIDTH)
_PROLOGUE = 16
_ROUNDS = 4


def _memarg(raw):
    flags, position = _leb(raw, 1)
    if flags & 0x40:
        raise Unsupported('Memory index')
    return _leb(raw, position)[0]


def _address_at(instructions, index):
    """Index of the instruction that leaves the address of the store at index
    on the stack, or -1 when the value is not straight-line code."""
    at, need = index - 1, 1
    while need and at >= 0:
        effect = _stack_effect(instructions[at][0])
        if effect is None or effect[1] > need:
            return -1
        need += effect[0] - effect[1]
        at -= 1
    return -1 if need else at


def _frame(instructions):
    """(root local, {local: offset from the root}, frame size), or None when
    the function has no such frame or a frame address may leave its locals."""
    if not instructions or instructions[0][0] != GLOBAL_GET:
        return None
    pointer = instructions[0][1]
    lowered = next((at for at, item in enumerate(instructions[:_PROLOGUE])
                    if item[0] == GLOBAL_SET and item[1] == pointer), None)
    if (lowered is None or lowered < 4 or instructions[lowered - 1][0] != LOCAL_TEE
            or instructions[lowered - 2][0] != _I32_SUB or instructions[lowered - 3][0] != _I32_CONST
            or instructions[lowered - 4][0] not in (LOCAL_GET, LOCAL_TEE) or instructions[1][0] != LOCAL_TEE
            or instructions[lowered - 4][1] != instructions[1][1]):
        return None
    # The subtracted value is the stack pointer read at entry.
    if any(item[0] in (LOCAL_SET, LOCAL_TEE) and item[1] == instructions[1][1]
           for item in instructions[2:lowered - 3]):
        return None
    if any(item[0] in (LOOP, BLOCK) for item in instructions[:lowered]):
        return None
    saved = instructions[1][1]
    size = _signed_leb(instructions[lowered - 3][2])
    root = instructions[lowered - 1][1]
    writes = Counter(item[1] for item in instructions if item[0] in (LOCAL_SET, LOCAL_TEE))
    if size <= 0 or writes[root] != 1:
        return None
    count = len(instructions)
    # The frame lasts to the end of the function: after each restore of the
    # pointer only a straight-line result and the return follow.
    for at in range(lowered + 1, count):
        if (instructions[at][0] == GLOBAL_SET and instructions[at][1] == pointer
                and instructions[at - 1][0] == LOCAL_GET and instructions[at - 1][1] == saved):
            after = at + 1
            while after < count and instructions[after][0] != RETURN:
                if _stack_effect(instructions[after][0]) is None or 0x28 <= instructions[after][0] <= 0x3e:
                    return None
                after += 1

    def derived(at, offsets):
        """(local, offset) defined from the frame address left by at."""
        base = offsets[instructions[at][1]]
        if (at + 3 < count and instructions[at + 1][0] == _I32_CONST and instructions[at + 2][0] == _I32_ADD):
            constant = _signed_leb(instructions[at + 1][2])
            if constant < 0:
                return None
            base, at = base + constant, at + 2
        if at + 1 < count and instructions[at + 1][0] in (LOCAL_SET, LOCAL_TEE):
            return instructions[at + 1][1], base
        return None

    offsets = {root: 0}
    grown = True
    while grown:
        grown = False
        for at, (op, immediate, _) in enumerate(instructions):
            if op in (LOCAL_GET, LOCAL_TEE) and immediate in offsets:
                target = derived(at, offsets)
                if target is not None and target[0] not in offsets and writes[target[0]] == 1:
                    offsets[target[0]] = target[1]
                    grown = True
    addresses = set()
    for at, (op, _, raw) in enumerate(instructions):
        if op in _STORE_WIDTH:
            addresses.add(_address_at(instructions, at))
    for at, (op, immediate, raw) in enumerate(instructions):
        if op not in (LOCAL_GET, LOCAL_TEE) or immediate not in offsets:
            continue
        if at == lowered - 1 or at in addresses:
            continue
        if at + 1 < count and instructions[at + 1][0] in _LOAD_WIDTH:
            continue
        target = derived(at, offsets)
        if target is not None and offsets.get(target[0]) == target[1]:
            continue
        return None
    # Every access through a frame local lies inside the frame.
    for at, (op, _, raw) in enumerate(instructions):
        width = _LOAD_WIDTH.get(op)
        source = at - 1
        if width is None:
            width = _STORE_WIDTH.get(op)
            source = _address_at(instructions, at) if width else -1
        if width is None or source < 0:
            continue
        producer = instructions[source]
        if producer[0] in (LOCAL_GET, LOCAL_TEE) and producer[1] in offsets:
            if offsets[producer[1]] + _memarg(raw) + width > size:
                return None
    return root, offsets, {local for local, times in writes.items() if times == 1 and local not in offsets}


def _const(value):
    return [_I32_CONST, None, bytes([_I32_CONST]) + _encode_s64(value)]


def _fold(kept):
    """Fold a test of constants that ends kept. True when it did."""
    op = kept[-1][0]
    if op == _I32_EQZ and len(kept) >= 2 and kept[-2][0] == _I32_CONST:
        value = _signed_leb(kept[-2][2])
        del kept[-2:]
        kept.append(_const(int(value == 0)))
        return True
    if (op in (_I32_AND, _I32_EQ, _I32_NE) and len(kept) >= 3 and kept[-2][0] == _I32_CONST
            and kept[-3][0] == _I32_CONST):
        left, right = _signed_leb(kept[-3][2]), _signed_leb(kept[-2][2])
        del kept[-3:]
        kept.append(_const(left & right if op == _I32_AND else int((left == right) == (op == _I32_EQ))))
        return True
    return False


def _if_shape(instructions, index):
    """(index of the else or None, index of the end) of the if at index."""
    depth, other = 0, None
    for at in range(index + 1, len(instructions)):
        op = instructions[at][0]
        if op in (BLOCK, LOOP, IF):
            depth += 1
        elif op == ELSE and not depth:
            other = at
        elif op == END:
            if not depth:
                return other, at
            depth -= 1
    return None, None


def forward_frame_cells(code):
    """code with loads of frame cells that hold a known constant replaced by
    the constant, tests of constants folded, and stores to frame cells that no
    load can read removed. Unchanged unless the frame address stays in locals
    used only as load and store addresses (see the module text).

    A cell's constant is known from a full-width store of it until a store
    overlaps the cell. A loop starts with none known. A block or if ends with
    those known at its start that no store inside it overlapped, which holds
    on every path to its end. A frame local counts only after its definition
    was passed on the way, so a read before it is never taken for a cell.
    An `if` without else on a constant is dropped or becomes a block, and
    `block; const; br 0; end` becomes the constant: labels keep their depth.
    A local written once, by a constant, is read as that constant where the
    write was passed on the way, and the write goes when nothing reads it.
    A full-width load through a local reads the constant stored through the
    same local at the same offset when only constants, local reads, loads,
    pure arithmetic and stores through that local elsewhere lie between; a
    constant kept by local.tee decides an `if` as well. So a slot just
    emptied is not tested again before it is dropped.
    """
    try:
        # A removed definition can leave a block that is a constant, which the
        # next round reads.
        for _ in range(_ROUNDS):
            instructions = decode(code)
            frame = _frame(instructions)
            if frame is None:
                return code
            root, offsets, single = frame
            kept, changed = _forward(instructions, root, offsets, single)
            removed = _dead_stores(kept, offsets, single)
            if not changed and not removed:
                return code
            code = b''.join(item[2] for item in kept)
    except Unsupported:
        pass
    return code


def _forward(instructions, root, offsets, single):
    kept, changed = [], False
    # known holds the frame locals defined on the way here, and maps each
    # local written once on the way here by a constant to that constant.
    known, cells, frames = {}, {}, []
    # recent maps (local, offset) to the constant a store through that local
    # put there, while nothing passed since can have changed the bytes or the
    # local: only instructions in _KEEPS_RECENT and stores through the same
    # local elsewhere. It needs no frame: the store and the load use one
    # unchanged address with no other write between them.
    recent = {}

    def kill(start, width):
        for address in [a for a, cell in cells.items() if a < start + width and start < a + cell[0]]:
            del cells[address]
            for scope in frames:
                scope[2].add(address)

    index, count = 0, len(instructions)
    while index < count:
        instruction = instructions[index]
        op, immediate, raw = instruction
        index += 1
        teed = op == IF and len(kept) >= 2 and kept[-1][0] == LOCAL_TEE and kept[-2][0] == _I32_CONST
        if op == IF and kept and (kept[-1][0] == _I32_CONST or teed):
            other, end = _if_shape(instructions, index - 1)
            if end is not None and other is None:
                if teed:
                    # The tested constant stays in its local.
                    kept[-1] = [LOCAL_SET, kept[-1][1], bytes([LOCAL_SET]) + kept[-1][2][1:]]
                    taken = _signed_leb(kept[-2][2]) != 0
                else:
                    taken = _signed_leb(kept.pop()[2]) != 0
                changed = True
                if not taken:
                    index = end + 1
                    continue
                op = BLOCK
                instruction = [BLOCK, immediate, bytes([BLOCK]) + raw[1:]]
        kept.append(instruction)
        if op in (LOCAL_SET, LOCAL_TEE):
            for key in [key for key in recent if key[0] == immediate]:
                del recent[key]
        elif op not in _KEEPS_RECENT and op not in _STORE_WIDTH:
            recent.clear()
        if op == BLOCK or op == IF:
            frames.append([dict(known), dict(cells), set()])
        elif op == LOOP:
            kill(0, 1 << 62)
            frames.append([dict(known), {}, set()])
        elif op == ELSE:
            if not frames:
                raise Unsupported('else outside if')
            known = dict(frames[-1][0])
            cells = dict(frames[-1][1])
        elif op == END:
            if frames:
                entry_known, entry_cells, killed = frames.pop()
                known = entry_known
                cells = {address: cell for address, cell in entry_cells.items() if address not in killed}
                if (len(kept) >= 4 and kept[-2][2] == b'\x0c\x00' and kept[-4][0] == BLOCK
                        and _CONST_BLOCK.get(kept[-3][0], -1) == kept[-4][1]):
                    constant = kept[-3]
                    del kept[-4:]
                    kept.append(constant)
                    changed = True
        elif op in (LOCAL_SET, LOCAL_TEE):
            if immediate == root:
                known[root] = None
            elif immediate in single:
                if len(kept) >= 2 and kept[-2][0] in _CONST_BLOCK:
                    known[immediate] = kept[-2]
            elif immediate in offsets:
                source = kept[-2] if len(kept) >= 2 else None
                if source is not None and source[0] == _I32_ADD and len(kept) >= 4:
                    source = kept[-4]
                if source is not None and source[0] in (LOCAL_GET, LOCAL_TEE) and source[1] in known:
                    known[immediate] = None
        elif op == LOCAL_GET and immediate in single:
            if known.get(immediate) is not None:
                kept[-1] = known[immediate]
                changed = True
        elif op in _LOAD_WIDTH:
            source = kept[-2] if len(kept) >= 2 else None
            if (op in (0x28, 0x29) and source is not None and source[0] in (LOCAL_GET, LOCAL_TEE)
                    and source[1] in known):
                cell = cells.get(offsets[source[1]] + _memarg(raw))
                if cell is not None and cell[1] == op:
                    kept.pop()
                    if source[0] == LOCAL_GET:
                        kept.pop()
                    else:
                        kept[-1] = [LOCAL_SET, source[1], bytes([LOCAL_SET]) + source[2][1:]]
                    kept.append(cell[2])
                    changed = True
            if (kept[-1] is instruction and source is not None and source[0] == LOCAL_GET
                    and recent.get((source[1], _memarg(raw)), (0, 0))[1] == op):
                del kept[-2:]
                kept.append(recent[source[1], _memarg(raw)][2])
                changed = True
        elif op in _STORE_WIDTH:
            at = _address_at(kept, len(kept) - 1)
            source = kept[at] if at >= 0 else None
            if source is None or source[0] != LOCAL_GET:
                recent.clear()
            else:
                start, width = _memarg(raw), _STORE_WIDTH[op]
                recent = {key: cell for key, cell in recent.items()
                          if key[0] == source[1] and (key[1] >= start + width or start >= key[1] + cell[0])}
                if op in _FULL_STORES and at == len(kept) - 3 and kept[-2][0] in _CONST_BLOCK:
                    recent[source[1], start] = (width, _FULL_STORES[op], kept[-2])
            if source is not None and source[0] in (LOCAL_GET, LOCAL_TEE) and source[1] in offsets:
                if source[1] not in known:
                    kill(0, 1 << 62)
                else:
                    address, width = offsets[source[1]] + _memarg(raw), _STORE_WIDTH[op]
                    kill(address, width)
                    if op in _FULL_STORES and at == len(kept) - 3 and kept[-2][0] in _CONST_BLOCK:
                        cells[address] = (width, _FULL_STORES[op], kept[-2])
        elif _fold(kept):
            changed = True
    return kept, changed


def _dead_stores(kept, offsets, single=frozenset()):
    """Remove from kept the stores to frame cells no load reads. True when
    one went."""
    loaded = []
    for at, (op, _, raw) in enumerate(kept):
        if op in _LOAD_WIDTH and at and kept[at - 1][0] in (LOCAL_GET, LOCAL_TEE) and kept[at - 1][1] in offsets:
            start = offsets[kept[at - 1][1]] + _memarg(raw)
            loaded.append((start, start + _LOAD_WIDTH[op]))
    dead = []
    for at, (op, _, raw) in enumerate(kept):
        if op not in _STORE_WIDTH:
            continue
        source = _address_at(kept, at)
        if source < 0 or kept[source][0] not in (LOCAL_GET, LOCAL_TEE) or kept[source][1] not in offsets:
            continue
        start = offsets[kept[source][1]] + _memarg(raw)
        stop = start + _STORE_WIDTH[op]
        if any(low < stop and start < high for low, high in loaded):
            continue
        if all(item[0] in _PURE for item in kept[source + 1:at]):
            dead.append((source, at))
    for source, at in reversed(dead):
        if kept[source][0] == LOCAL_TEE:
            kept[source] = [LOCAL_SET, kept[source][1], bytes([LOCAL_SET]) + kept[source][2][1:]]
            source += 1
        del kept[source:at + 1]
    return bool(dead) | _dead_locals(kept, offsets, single) | _constant_blocks(kept)


def _dead_locals(kept, offsets, single):
    """Remove the definition of each frame local, and each local set once to
    a constant, that nothing reads any more."""
    removed, again = False, True
    while again:
        again = False
        uses = Counter(item[1] for item in kept if item[0] in (LOCAL_GET, LOCAL_SET, LOCAL_TEE))
        for at, (op, immediate, _) in enumerate(kept):
            if op != LOCAL_SET or uses[immediate] != 1:
                continue
            if immediate in single and at and kept[at - 1][0] in _CONST_BLOCK:
                del kept[at - 1:at + 1]
                removed = again = True
                break
            if immediate not in offsets:
                continue
            start = at - 1
            if at >= 3 and kept[at - 1][0] == _I32_ADD and kept[at - 2][0] == _I32_CONST:
                start = at - 3
            if start >= 0 and kept[start][0] == LOCAL_GET and kept[start][1] in offsets:
                del kept[start:at + 1]
                removed = again = True
                break
    return removed


def _constant_blocks(kept):
    """Replace each `block; const; br 0; end` by its constant."""
    removed, at = False, 0
    while at + 3 < len(kept):
        if (kept[at][0] == BLOCK and _CONST_BLOCK.get(kept[at + 1][0], -1) == kept[at][1]
                and kept[at + 2][2] == b'\x0c\x00' and kept[at + 3][0] == END):
            kept[at:at + 4] = [kept[at + 1]]
            removed = True
        at += 1
    return removed
