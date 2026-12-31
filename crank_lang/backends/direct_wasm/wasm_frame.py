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

from crank_lang.backends.shared.wasm_binary import is_line_mark
from crank_lang.backends.shared.wasm_binary import const as _const_code, local_get as _get_code, local_set as _set_code

from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, ELSE, END, GLOBAL_GET, GLOBAL_SET, IF, LOCAL_GET,
                                                         LOCAL_SET, LOCAL_TEE, LOOP, RETURN, Unsupported, _encode_s64, _leb,
                                                         _instructions, _remember, _signed_leb, _stack_effect)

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
    # Each store's address is looked up once, for both checks below.
    store_address = {at: _address_at(instructions, at)
                     for at, item in enumerate(instructions) if item[0] in _STORE_WIDTH}
    addresses = set(store_address.values())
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
            source = store_address[at] if width else -1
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
    if not code or code[0] != GLOBAL_GET:
        return code
    # settled is what the last finished round kept. A round reads it as it is:
    # its bytes would decode to the same opcodes, local and block immediates
    # and raw bytes, which is all this module reads of an instruction, so the
    # code is decoded once and joined once. A round that stops part way
    # changes only its own list.
    settled = None
    try:
        instructions = _instructions(code)
        # A removed definition can leave a block that is a constant, which the
        # next round reads.
        for _ in range(_ROUNDS):
            frame = _frame(instructions)
            if frame is None:
                break
            root, offsets, single = frame
            kept, changed = _forward(instructions, root, offsets, single)
            removed = _dead_stores(kept, offsets, single)
            if not changed and not removed:
                break
            settled = instructions = kept
    except Unsupported:
        pass
    return code if settled is None else _frame_code(settled)


def _edited(instructions, edits):
    """Make only the new sequence. The first round borrows its input from the cache."""
    return [item for at, old in enumerate(instructions) for item in edits.get(at, (old,))]


def _frame_code(instructions):
    """Hand the finished frame edits to the next pass as well as their bytes."""
    code = b''.join([item[2] for item in instructions])
    _remember(code, instructions)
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
        if op == 0x42 and index + 1 < count and is_line_mark(raw, instructions[index + 1][2]):
            # A line mark of a debug build is no code: it changes nothing known.
            kept += instructions[index:index + 2]
            index += 2
            continue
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
                # The line marks of a debug build are no code: a block that
                # holds only marks in front of its constant is that constant.
                first = len(kept) - 4
                while first >= 2 and is_line_mark(kept[first - 1][2], kept[first][2]):
                    first -= 2
                if (first >= 0 and kept[-2][2] == b'\x0c\x00' and kept[first][0] == BLOCK
                        and _CONST_BLOCK.get(kept[-3][0], -1) == kept[first][1]):
                    marks, constant = kept[first + 1:-3], kept[-3]
                    del kept[first:]
                    kept.extend(marks)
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
    # The first definition that can go is removed, then the first one of what
    # is left, and so on. The uses are counted once and kept up to date. What
    # lies in front of a removed run is unchanged, so the search goes on from
    # the run, and starts over only when the run held one of the last two
    # uses of a local: its definition, which may lie in front, can now go.
    uses = Counter(item[1] for item in kept if item[0] in (LOCAL_GET, LOCAL_SET, LOCAL_TEE))
    removed, at = False, 0
    while at < len(kept):
        op, immediate, _ = kept[at]
        if op != LOCAL_SET or uses[immediate] != 1:
            at += 1
            continue
        if immediate in single and at and kept[at - 1][0] in _CONST_BLOCK:
            start = at - 1
        elif immediate not in offsets:
            at += 1
            continue
        else:
            start = at - 1
            if at >= 3 and kept[at - 1][0] == _I32_ADD and kept[at - 2][0] == _I32_CONST:
                start = at - 3
            if start < 0 or kept[start][0] != LOCAL_GET or kept[start][1] not in offsets:
                at += 1
                continue
        again = False
        for item in kept[start:at + 1]:
            if item[0] in (LOCAL_GET, LOCAL_SET, LOCAL_TEE):
                uses[item[1]] -= 1
                again |= uses[item[1]] == 1
        del kept[start:at + 1]
        removed = True
        at = 0 if again else start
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


_I32_LT_U, _CALL, _UNREACHABLE, _MEMORY_COPY, _MEMORY_FILL = 0x49, 0x10, 0x00, 0xfc0a, 0xfc0b
# global.get sp; local.tee saved; guard that traps; saved - size; local.tee frame; global.set sp
# The guard reports the trap where the module has a trap report, and is a
# bare unreachable where it has none (freestanding, no-trap, a backend made
# without _build), so both shapes take a frame alike.
_TAKE = (GLOBAL_GET, LOCAL_TEE, _I32_CONST, _I32_LT_U, IF, _I32_CONST, _I32_CONST, _CALL, _UNREACHABLE, END,
         LOCAL_GET, _I32_CONST, _I32_SUB, LOCAL_TEE, GLOBAL_SET)
# Every frame guard holds these bytes (i32.lt_u; if with no result), so code
# without them takes no frame and needs no decoding to tell.
_GUARD_BYTES = bytes((_I32_LT_U, IF, 0x40))
_BARE_TAKE = (GLOBAL_GET, LOCAL_TEE, _I32_CONST, _I32_LT_U, IF, _UNREACHABLE, END,
              LOCAL_GET, _I32_CONST, _I32_SUB, LOCAL_TEE, GLOBAL_SET)


def _guard_length(ops, start, tail=5):
    """Index from start of the local.get of the saved pointer when a frame is
    taken at start, matching tail instructions from that get on; else None."""
    if start < 0 or ops[start] != GLOBAL_GET:
        return None
    for take in (_TAKE, _BARE_TAKE):
        guard = len(take) - 5
        if tuple(ops[start:start + guard + tail]) == take[:guard + tail]:
            return guard
    return None
_MAX_PROMOTED = 128
# An i32 store to a cell keeps its high half: extend, old value, mask, and, or.
_KEEP_HIGH = b'\xad', b'\x83\x84'


def promote_frame_cells(code, first_local, arity=None, debug_frames=()):
    """(code, value types of added locals): each frame whose address is used
    only to load and store whole 4 and 8 byte values at multiples of 8, or to
    zero such cells, is replaced by one i64 local per cell, and the frame is
    no longer taken. first_local is the index the first added local gets;
    arity gives (pops, pushes) of a call by function index, and without it a
    value is not followed past a call. The frame holding source-addressable
    mutable scalars keeps its memory location in line-table builds.
    When only individual fields qualify, leave the guard and allocation
    intact and replace just their loads and stores.

    The frame may be that of a body expanded in place. Nothing else can name
    its bytes, since every use of its address is one of those accesses, so
    the cells behave as locals do; a cell read before it is written held
    whatever was below the stack and now holds zero. A frame that is not
    taken needs no room, so its guard goes with it. Anything else through the
    address, an access outside the frame, or a use the definition does not
    come before keeps the frame.
    """
    if _GUARD_BYTES not in code:
        return code, ()
    try:
        instructions, added, removed = _instructions(code), [], False
        retained = set(debug_frames)
        for _ in range(_ROUNDS * 4):
            promoted = _promote(instructions, first_local + len(added), arity, retained)
            if promoted is None:
                break
            instructions, cells = promoted
            added += cells
            removed = True
    except Unsupported:
        return code, ()
    if not removed:
        return code, ()
    return _frame_code(instructions), tuple(added)


def _store_address(instructions, index, arity=None, need=2):
    """Index of the instruction that pushes the address of the store at
    index, or -1; with need=1, the one that pushes the top of the stack there.
    Unlike _address_at it steps over blocks without a result, which leave the
    stack as they found it, over bulk memory instructions, and over calls when
    arity is given."""
    at = index - 1
    while need and at >= 0:
        op = instructions[at][0]
        if op == END:
            depth, start = 0, at - 1
            while start >= 0:
                inner = instructions[start][0]
                if inner == END:
                    depth += 1
                elif inner in (BLOCK, LOOP, IF):
                    if not depth:
                        break
                    depth -= 1
                start -= 1
            if start < 0 or instructions[start][1] != 0x40:
                return -1
            if instructions[start][0] == IF:
                need += 1
            at = start - 1
            continue
        if op == _CALL and arity is not None:
            effect = arity(instructions[at][1])
        elif op in (_MEMORY_FILL, _MEMORY_COPY):
            effect = 3, 0
        else:
            effect = _stack_effect(op)
        if effect is None or effect[1] > 1:
            return -1
        # Only the address is still owed, so what this pushes is the address.
        if need == 1 and effect[1]:
            return at
        need += effect[0] - effect[1]
        at -= 1
    return -1


def _scope_end(instructions, start):
    """Index that ends the block or arm holding start: everything from start
    to it runs only after the instruction before start."""
    depth = 0
    for at in range(start, len(instructions)):
        op = instructions[at][0]
        if op in (BLOCK, LOOP, IF):
            depth += 1
        elif op == ELSE and not depth:
            return at
        elif op == END:
            if not depth:
                return at
            depth -= 1
    return len(instructions)


def _promote(instructions, first_local, arity, retained):
    """Return edited rows and new local types for the first eligible frame, or None."""
    ops = [item[0] for item in instructions]
    if GLOBAL_GET not in ops:
        return None
    # Inlined functions may contribute many frames. Look up only the
    # reads of each frame address and share the store lookup across them.
    reads, writes, stores, starts = {}, {}, {}, []
    for at, (op, slot, _) in enumerate(instructions):
        if op == LOCAL_GET:
            reads.setdefault(slot, []).append(at)
        elif op == LOCAL_SET or op == LOCAL_TEE:
            writes[slot] = writes.get(slot, 0) + 1
        elif op == GLOBAL_GET:
            starts.append(at)
    for start in starts:
        frame = _taken(instructions, ops, start)
        if frame is None:
            continue
        _, _, saved, root, size, below, _, _ = frame
        if below or size % 8 or root in retained or writes[saved] != 1 or writes[root] != 1:
            continue
        if size > _MAX_PROMOTED:
            # Large frames can only profit from matching stores and loads.
            if not reads.get(root) or not ((0x36 in ops and 0x28 in ops) or
                                           (0x37 in ops and (0x29 in ops or 0x28 in ops))):
                continue
        plan = _promotion(instructions, ops, reads, writes, stores, start, frame, first_local, arity)
        if plan is None:
            continue
        edits, types = plan
        if start not in edits:
            # Partial promotion keeps the allocation. Do not retry this
            # frame in a later round after some of its uses disappeared.
            retained.add(root)
        return _edited(instructions, edits), types
    return None


def _promotion(instructions, ops, reads, writes, stores, start, frame, first_local, arity):
    """Prove every use of a frame address before replacing any of them.
    Return the instruction edits and local types, or None."""
    body, pointer, saved, root, size, _, _, restore = frame
    count = len(instructions)

    end = _scope_end(instructions, body) if start else count
    edits = {at: () for at in range(start, body)}
    for at in reads[saved]:
        if at == restore:
            continue
        if (not body <= at < end or at + 1 >= count or ops[at + 1] != GLOBAL_SET
                or instructions[at + 1][1] != pointer):
            return None
        edits[at] = edits[at + 1] = ()

    # Address instructions can precede other accesses to the same field.
    # Record the index of the actual access as well as that of its address.
    accesses, fills = [], []
    pending = [(root, 0, body, end)]
    while pending:
        local, base, defined, end = pending.pop()
        for at in reads.get(local, ()):
            if not defined <= at < end or at + 1 >= count:
                return None
            # slot() materializes a nonzero offset with i32.add. The
            # memory instruction can carry a second offset for the field.
            first, next_op = base, at + 1
            if at + 3 < count and ops[next_op] == _I32_CONST and ops[at + 2] == _I32_ADD:
                displacement = _signed_leb(instructions[next_op][2])
                if displacement < 0:
                    return None
                first += displacement
                next_op += 2
            following = ops[next_op]
            if following in _LOAD_WIDTH:
                site = next_op
            else:
                if ops[next_op] == LOCAL_SET:
                    target = instructions[next_op][1]
                    # Each address local has exactly one definition. Thus
                    # none can be defined twice or lead back to an ancestor.
                    if writes[target] != 1:
                        return None
                    pending.append((target, first, next_op + 1, _scope_end(instructions, next_op + 1)))
                    for index in range(at, next_op + 1):
                        edits[index] = ()
                    continue
                if (next_op + 2 < count and ops[next_op] == _I32_CONST and ops[next_op + 1] == _I32_CONST
                        and instructions[next_op + 2][2] == b'\xfc\x0b\x00' and _signed_leb(instructions[next_op][2]) == 0):
                    length = _signed_leb(instructions[next_op + 1][2])
                    if first % 8 or length <= 0 or length % 8 or first + length > size:
                        return None
                    fills.append((at, next_op + 2, first, length))
                    continue
                # A computed address consumed by anything else escapes.
                if following in (RETURN, LOCAL_TEE, GLOBAL_SET):
                    return None
                if following == _CALL:
                    effect = arity(instructions[next_op][1]) if arity is not None else None
                    if effect is None or effect[0]:
                        return None
                if not stores:
                    # An address may sit below the value's computation.
                    for index, op in enumerate(ops):
                        if op in _STORE_WIDTH:
                            stores[_store_address(instructions, index, arity)] = index
                site = stores.get(next_op - 1)
                if site is None:
                    return None
            offset = first + _memarg(instructions[site][2])
            width = _LOAD_WIDTH.get(ops[site]) or _STORE_WIDTH[ops[site]]
            if offset < 0 or offset + width > size:
                return None
            accesses.append((site, at, next_op, offset, width))

    # Use field promotion for computed addresses. It retains the frame
    # guard and requires an initializing store for every promoted field.
    if size > _MAX_PROMOTED or any(stop != at + 1 or offset % 8 or ops[site] not in (0x28, 0x29, 0x36, 0x37)
                                   for site, at, stop, offset, _ in accesses):
        return _promote_fields(instructions, accesses, fills, first_local)
    for site, at, _, offset, _ in accesses:
        held = first_local + offset // 8
        edits[at] = ()
        if ops[site] in _LOAD_WIDTH:
            edits[site] = _instructions(_get_code(held) + (b'\xa7' if ops[site] == 0x28 else b''))
        elif ops[site] == 0x37:
            edits[site] = _instructions(_set_code(held))
        else:
            edits[site] = _instructions(_KEEP_HIGH[0] + _get_code(held) + _const_code(-(1 << 32), 'i64')
                                        + _KEEP_HIGH[1] + _set_code(held))
    for at, site, first, length in fills:
        zero = b''.join(_const_code(0, 'i64') + _set_code(first_local + step // 8)
                        for step in range(first, first + length, 8))
        for index in range(at, site):
            edits[index] = ()
        edits[site] = _instructions(zero)
    cells = max((item[1] for parts in edits.values() for item in parts if item[0] in (LOCAL_GET, LOCAL_SET)),
                default=first_local - 1) - first_local + 1
    return edits, ['i64'] * cells


def _promote_fields(instructions, accesses, fills, first_local):
    """Require uniform stores and a dominating initialization for each field.
    Reads may also take the low i32 of an i64. Other overlapping accesses,
    including packed tags and cleared ranges, stay in memory."""
    # A bulk copy of a wasm32 slice writes data and padding in one i64.
    # The pointer read at the same address sees its low word (little endian).
    # An i32 *store* still conflicts with that i64 and disqualifies both.
    wide = {offset for site, _, _, offset, _ in accesses if instructions[site][0] == 0x37}
    owners, fields = {}, {}
    for site, at, stop, offset, width in sorted(accesses):
        op = instructions[site][0]
        load = 0x29 if op == 0x28 and offset in wide else _FULL_STORES.get(op, op)
        key = (offset, load) if load in (0x28, 0x29) else None
        for byte in range(offset, offset + width):
            if owners.setdefault(byte, key) != key:
                owners[byte] = None
        if key is not None:
            fields.setdefault(key, []).append((site, range(at, stop)))
    edits, types = {}, []
    for (offset, load), uses in fields.items():
        width = _LOAD_WIDTH[load]
        if any(owners[byte] is None for byte in range(offset, offset + width)):
            continue
        if any(first < offset + width and offset < first + length for _, _, first, length in fills):
            continue
        reads = [site for site, _ in uses if instructions[site][0] in _LOAD_WIDTH]
        first = uses[0][0]
        # No branch can enter the middle of this block or arm. Thus all
        # these reads run after the first store, including on loop reentry.
        if not reads or first == reads[0] or reads[-1] >= _scope_end(instructions, first + 1):
            continue
        held = first_local + len(types)
        types.append('i32' if load == 0x28 else 'i64')
        for site, address in uses:
            for index in address:
                edits[index] = ()
            op = instructions[site][0]
            if op in _LOAD_WIDTH:
                edits[site] = _instructions(_get_code(held) + (b'\xa7' if op != load else b''))
            else:
                edits[site] = _instructions(_set_code(held))
        if len(types) == _MAX_PROMOTED // 8:
            break
    return (edits, types) if edits else None


def merge_frames(code):
    """code with each frame that is taken right after another, with nothing
    but block starts between, taken together with it: the first lowers the
    stack pointer by both sizes behind one guard for both, and the second is
    an address below the first.

    Nothing runs between the two, so the pointer the second one read was the
    first frame's address, and it trapped exactly when the pointer at entry
    was below the common floor plus both sizes, which the one guard tests.
    The second frame's bytes stay reserved until the first is given back, so
    nothing taken later can lie over them. Each frame must hold the emitter's
    guard with the same floor, and the pointer the second saved may only be
    used to give its frame back; anything else keeps both.
    """
    if code.count(_GUARD_BYTES) < 2:
        return code
    try:
        instructions, merged = _instructions(code), False
        for _ in range(_ROUNDS * 4):
            result = _merge(instructions)
            if result is None:
                break
            instructions, merged = result, True
    except Unsupported:
        return code
    return _frame_code(instructions) if merged else code


def _taken(instructions, ops, start):
    """(end, pointer, saved, root, size, bytes lowered below the root, limit)
    of the frame taken at start, or None."""
    guard = _guard_length(ops, start, tail=4)
    if guard is None:
        return None
    restore = start + guard
    pointer, saved, root = instructions[start][1], instructions[start + 1][1], instructions[restore + 3][1]
    end, below = restore + 4, 0
    if ops[end:end + 2] == [_I32_CONST, _I32_SUB]:
        below, end = _signed_leb(instructions[end][2]), end + 2
    if (end >= len(ops) or ops[end] != GLOBAL_SET or instructions[end][1] != pointer
            or instructions[restore][1] != saved or instructions[start + 4][1] != 0x40 or saved == root):
        return None
    size, limit = _signed_leb(instructions[restore + 1][2]), _signed_leb(instructions[start + 2][2])
    if size <= 0 or below < 0 or limit < size + below:
        return None
    return end + 1, pointer, saved, root, size, below, limit, restore


def _merge(instructions):
    """Return the rows after merging the last eligible frame into its predecessor, or None."""
    ops = [item[0] for item in instructions]
    writes = Counter(item[1] for item in instructions if item[0] in (LOCAL_SET, LOCAL_TEE))
    count = len(ops)
    for start in range(count - len(_BARE_TAKE), 0, -1):
        if ops[start] != GLOBAL_GET:
            continue
        inner = _taken(instructions, ops, start)
        if inner is None:
            continue
        before = start - 1
        while before >= 0:
            if ops[before] == BLOCK:
                before -= 1
            elif before >= 1 and is_line_mark(instructions[before - 1][2], instructions[before][2]):
                before -= 2  # a line mark of a debug build is no code
            else:
                break
        outer = None
        for outer_start in (before - 14, before - 16, before - 11, before - 13):
            outer = _taken(instructions, ops, outer_start)
            if outer is not None and outer[0] == before + 1:
                break
            outer = None
        if outer is None:
            continue
        outer_end, pointer, outer_saved, outer_root, outer_size, outer_below, outer_limit, _ = outer
        end, inner_pointer, saved, root, size, below, limit, restore = inner
        if (inner_pointer != pointer or len({outer_saved, outer_root, saved, root}) != 4
                or writes[outer_root] != 1 or writes[saved] != 1 or writes[root] != 1
                or limit - size - below != outer_limit - outer_size - outer_below):
            continue
        edits = {at: () for at in range(start, end)}
        gives_back = True
        for at in range(count):
            if ops[at] == LOCAL_GET and instructions[at][1] == saved and at != restore:
                if at + 1 >= count or ops[at + 1] != GLOBAL_SET or instructions[at + 1][1] != pointer:
                    gives_back = False
                    break
                edits[at] = edits[at + 1] = ()
        if not gives_back:
            continue
        added, subtract = size + below, [_I32_SUB, None, bytes([_I32_SUB])]
        edits[start] = (*_instructions(_get_code(outer_root)), _const(outer_below + size), subtract,
                        *_instructions(_set_code(root)))
        edits[outer_start + 2] = (_const(outer_limit + added),)
        if outer_below:
            edits[outer_end - 3] = (_const(outer_below + added),)
        else:
            edits[outer_end - 1] = (_const(added), subtract, instructions[outer_end - 1])
        return _edited(instructions, edits)
    return None
