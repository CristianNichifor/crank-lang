"""Keep what a load or store left in a cell of memory in a local.

Code that works on a value behind a pointer reads its fields again for every
use, also right after writing them. V8 reuses none of these reads: the memory
of a module may change through any address.

reuse_cells() walks a function once in execution order and remembers which
instruction last read or wrote each cell, a cell being an address (a local plus
a constant), and the kind of its access. A load of a remembered cell reads a
new local instead, and the remembered instruction fills that local with a tee.

What makes the local hold the bytes the load would read:
- The remembered instruction ran on every path to the load. A block, a loop or
  an arm of an if ends with the cells known at its start.
- No byte of the cell was written since. A store through the same local at
  other bytes writes elsewhere; any other store, a call, a bulk operation and
  memory.grow end every cell. An end of a block forgets the cells something
  inside it ended, and a loop starts without those that it may end itself.
- The address is the same: a write of its local ends the cell. A local set to
  another plus a constant names cells of that other one until either is
  written, so fields reached through a borrowed field are one set of cells.
  The constant is a field offset, which cannot wrap (see fold_offsets).
- A store gives its value only to a load of the same type and full width.
- The address of a store is a local.get or a local.tee, which leaves the value
  its local holds from then on: `base; i32.const c; i32.add; local.tee F;
  value; store` writes a cell of base, as the address of a slice field does.

The load that goes cannot trap: the same bytes were accessed on the way. No
store and no other load is changed, so traps keep their order.
"""
from crank_lang.backends.shared.wasm_binary import local_get, local_tee
from crank_lang.backends.direct_wasm.wasm_code import (BLOCK, ELSE, END, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP,
                                                       Unsupported, _remember, _small_const, _stack_effect, _instructions)
from crank_lang.backends.direct_wasm.wasm_frame import _LOAD_WIDTH, _STORE_WIDTH, _memarg, _store_address
from crank_lang.backends.direct_wasm.wasm_ranges import _MEMORY, _loop_writes

_I32_CONST, _I32_ADD, _CALL_INDIRECT = 0x41, 0x6a, 0x11
# i32, i64, f32 and f64: a full-width store and the load that reads it back.
_READS_BACK = {0x36: 0x28, 0x37: 0x29, 0x38: 0x2a, 0x39: 0x2b}
_LOADED = {0x2a: 'f32', 0x2b: 'f64', **dict.fromkeys((0x28, *range(0x2c, 0x30)), 'i32'),
           **dict.fromkeys((0x29, *range(0x30, 0x36)), 'i64')}


def reuse_cells(code, first_local, arity=None):
    """(code, value types of the locals added from index first_local on)."""
    # A repeated load must read its base with local.get. An opcode byte
    # inside an immediate can only cause an extra scan.
    if LOCAL_GET not in code:
        return code, ()
    try:
        instructions = _instructions(code)
        if _CALL_INDIRECT in code and any(item[0] == _CALL_INDIRECT for item in instructions):
            return code, ()  # _loop_writes() does not count what it may write
        edits, added = _reuse(instructions, first_local, arity)
    except Unsupported:
        return code, ()
    if not edits:
        return code, ()
    kept = []
    for at, item in enumerate(instructions):
        if at in edits:
            kept += edits[at]
        else:
            kept.append(item)
    code = b''.join([item[2] for item in kept])
    _remember(code, kept)
    return code, tuple(added)


def _reuse(instructions, first_local, arity):
    """({index: instructions that replace it}, types of the added locals)."""
    # A cell is (root local, offset, load opcode); it maps to the index of the
    # instruction that accessed it. names maps a local to (root, offset), and
    # roots holds each local that a cell or a name may still refer to.
    cells, names, roots, frames = {}, {}, set(), []
    # Where each cell's instruction stands, by the block or arm around it and
    # the number of loops, and the loads that can read its local:
    # {its index: [(index, where that stands)]}.
    region, regions, reads = [(None, 0)], {}, {}
    writes = None

    def end_cells(dead):
        for cell in dead:
            del cells[cell]
        for frame in frames:
            frame[2].update(dead)

    def written(local):
        """Forget what depends on the value of local."""
        if local in names:
            del names[local]
            for frame in frames:
                frame[3].add(local)
        if local not in roots:
            return
        end_cells([cell for cell in cells if cell[0] == local])
        dead = [name for name, (root, _) in names.items() if root == local]
        for name in dead:
            del names[name]
        for frame in frames:
            frame[3].update(dead)

    for at, (op, immediate, raw) in enumerate(instructions):
        if op == LOCAL_GET or op == _I32_CONST or op == _I32_ADD:
            continue
        if op == LOCAL_SET or op == LOCAL_TEE:
            written(immediate)
            if not at:
                continue
            source, offset = at - 1, 0
            if instructions[source][0] == _I32_ADD and at >= 3 and instructions[at - 2][0] == _I32_CONST:
                source, offset = at - 3, _small_const(instructions[at - 2][2])
            if instructions[source][0] in (LOCAL_GET, LOCAL_TEE) and offset is not None:
                root, start = names.get(instructions[source][1], (instructions[source][1], 0))
                if root != immediate:
                    names[immediate] = root, start + offset
                    roots.add(root)
        elif op in _LOAD_WIDTH:
            pushed, base, _ = instructions[at - 1]
            if pushed != LOCAL_GET and pushed != LOCAL_TEE:
                continue
            root, start = names.get(base, (base, 0))
            cell = root, start + _memarg(raw), op
            known = cells.get(cell)
            if known is None:
                cells[cell], regions[at] = at, region[-1]
                roots.add(root)
            elif pushed == LOCAL_GET:
                reads.setdefault(known, []).append((at, region[-1]))
        elif op in _STORE_WIDTH:
            address = _store_address(instructions, at, arity)
            pushed, base, _ = instructions[address]
            # A local.tee leaves what its local now holds, so it names the
            # address as a local.get would: the local is unwritten up to the store.
            if (address < 0 or (pushed != LOCAL_GET and pushed != LOCAL_TEE)
                    or any([item[1] == base and item[0] in (LOCAL_SET, LOCAL_TEE)
                            for item in instructions[address + 1:at]])):
                end_cells(list(cells))
                continue
            root, start = names.get(base, (base, 0))
            start += _memarg(raw)
            stop = start + _STORE_WIDTH[op]
            end_cells([cell for cell in cells
                       if cell[0] != root or (cell[1] < stop and start < cell[1] + _LOAD_WIDTH[cell[2]])])
            if op in _READS_BACK:
                cells[root, start, _READS_BACK[op]], regions[at] = at, region[-1]
                roots.add(root)
        elif op == BLOCK or op == IF or op == LOOP:
            if op == LOOP:
                if writes is None:
                    writes = _loop_writes(instructions)
                if _MEMORY in writes[at]:
                    end_cells(list(cells))
                for local in writes[at]:
                    written(local)
            frames.append((dict(cells), dict(names), set(), set()))
            region.append((at, region[-1][1] + (op == LOOP)))
        elif op == ELSE:
            if not frames:
                return {}, []
            cells, names = dict(frames[-1][0]), dict(frames[-1][1])
            region[-1] = at, region[-1][1]
        elif op == END:
            if frames:
                before, named, ended, renamed = frames.pop()
                region.pop()
                cells = {cell: index for cell, index in before.items() if cell not in ended}
                names = {name: root for name, root in named.items() if name not in renamed}
        elif op not in _KEEPS_MEMORY and _stack_effect(op) is None:
            end_cells(list(cells))
    edits, added = {}, []
    for site, found in reads.items():
        # A single load that only some paths reach may run less often than the
        # tee, unless it is in a loop that the tee is not in.
        if len(found) == 1 and found[0][1] != regions[site] and found[0][1][1] == regions[site][1]:
            continue
        item, local = instructions[site], first_local + len(added)
        # The opcode and slot are already known. Build the exact decoded
        # rows without evicting whole bodies for one-instruction fragments.
        tee = [LOCAL_TEE, local, local_tee(local)]
        read = ([LOCAL_GET, local, local_get(local)],)
        loaded = item[0] in _LOAD_WIDTH
        added.append(_LOADED[item[0] if loaded else _READS_BACK[item[0]]])
        edits[site] = (item, tee) if loaded else (tee, item)
        for at, _ in found:
            edits[at - 1], edits[at] = (), read
    return edits, added


# Instructions without a fixed stack effect that write no memory: unreachable,
# nop, branches, return, drop, select, global.set, memory.size, and the
# saturating conversions.
_KEEPS_MEMORY = frozenset((0x00, 0x01, 0x0c, 0x0d, 0x0e, 0x0f, 0x1a, 0x1b, 0x24, 0x3f, *range(0xfc00, 0xfc08)))
