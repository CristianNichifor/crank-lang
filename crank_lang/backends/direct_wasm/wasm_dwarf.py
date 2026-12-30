"""Optional DWARF 4 for Direct Wasm debug modules.

Use the actual emitted code and crank.lines to locate statements and check
source binding lifetimes after inlining and local rewrites. All addresses
are relative to the Wasm code section payload.
"""
from bisect import bisect_left, bisect_right
from collections import namedtuple
from dataclasses import dataclass
import struct

from crank_lang.backends.shared.wasm_binary import VALTYPE, local_get, local_set, local_tee, sleb, uleb
from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, BR_IF, CALL, ELSE, END, GLOBAL_SET, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP, MEMORY_COPY, MEMORY_FILL, RETURN,
    Unsupported, decode_structure,
)
from crank_lang.backends.shared.wasm_reader import WasmReader
from crank_lang.frontend.frontend import VOID
from crank_lang.integer_types import INTEGER_TYPES
from crank_lang.ir.bounds_facts import descriptor_untouched


def _name_map(reader, names, kind):
    for _ in range(reader.leb()):
        index = reader.leb()
        symbol = bytes(reader.take(reader.leb()))
        if index in names or b'\0' in symbol:
            raise ValueError(f'invalid {kind} name map')
        names[index] = symbol


def _read_names(payload, names, locals_by_function):
    while payload:
        kind = payload.byte()
        subsection = WasmReader(payload.take(payload.leb()))
        if kind == 1:
            _name_map(subsection, names, 'function')
        elif kind == 2:
            for _ in range(subsection.leb()):
                function = subsection.leb()
                _name_map(subsection, locals_by_function.setdefault(function, {}), 'local')
        else:
            continue
        if subsection:
            raise ValueError('unexpected trailing name data')


# DW_AT_name, DW_AT_encoding and DW_AT_byte_size for raw machine values.
_SLOT_TYPES = {
    0x7f: (b'wasm.i32', 0x07, 4),  # DW_ATE_unsigned
    0x7e: (b'wasm.i64', 0x07, 8),
    0x7d: (b'wasm.f32', 0x04, 4),  # DW_ATE_float
    0x7c: (b'wasm.f64', 0x04, 8),
}


# Carrier, DW_AT_encoding and source byte size. Wasm keeps narrow scalars
# in the low bits of an i32. DW_OP_stack_value uses the declared value size.
_SOURCE_TYPES = {
    name: (VALTYPE[row.wasm_value][0], 0x05 if row.signed else 0x07, row.bits // 8)
    for name, row in INTEGER_TYPES.items()
}
_SOURCE_TYPES.update({'f32': (0x7d, 0x04, 4), 'f64': (0x7c, 0x04, 8), 'bool': (0x7f, 0x02, 1)})


def _source_type(ty, carrier):
    source = _SOURCE_TYPES.get(ty)
    if source and source[0] == carrier:
        return ty.encode(), source[1], source[2]


BorrowedScalar = namedtuple('BorrowedScalar', 'name')
DIRECT_ADDRESS = object()
AliasSlot = namedtuple('AliasSlot', 'index stack boundary', defaults=(None,))
AliasType = namedtuple('AliasType', 'target stack')
WasmPointer = namedtuple('WasmPointer', 'target')


# Intern once per source type. Identity hashing avoids repeatedly expanding
# the whole tree when each record has several fields of the same record type.
@dataclass(frozen=True, eq=False)
class BorrowedRecord:
    name: bytes
    size: int
    members: tuple
    has_view: bool = False


@dataclass(frozen=True, eq=False)
class BorrowedArray:
    size: int
    count: int
    element: object
    has_view: bool


@dataclass(frozen=True, eq=False)
class BorrowedEnum:
    name: bytes
    size: int
    variants: tuple
    payload_offset: int
    has_view: bool


_AGGREGATES = (BorrowedRecord, BorrowedArray, BorrowedEnum)


def _matches_layout(ty, layout):
    if isinstance(ty, _AGGREGATES):
        return layout.kind == 'struct' and layout.size == ty.size
    return layout.kind == 'scalar' and layout.size == ty[2]


CachedScalar = namedtuple('CachedScalar', 'name slot read flush')
FrameSlot = namedtuple('FrameSlot', 'base stack offset initializers boundary', defaults=(None,))


class _MemoryTypes:
    """Complete source types whose wasm32 layout a debugger can traverse."""

    def __init__(self, backend):
        self.backend = backend
        self.types = {}

    def describe(self, ty, *, views=False):
        # Nominal tokens can share an integer carrier. Empty arrays have a
        # physical sentinel element that isn't a source element.
        if ty.name == 'array':
            if type(ty.size) is not int or ty.size <= 0:
                return None
        elif ty.size is not None:
            return None
        if ty.name in _SOURCE_TYPES:
            return _source_type(ty.name, _SOURCE_TYPES[ty.name][0])
        if ty not in self.types:
            self.types[ty] = None  # Decline recursive views.
            self.types[ty] = self._aggregate(ty)
        record = self.types[ty]
        # Frame locals can outlive a view's backing storage after last use.
        if record and (views or not record.has_view):
            return record

    def _aggregate(self, ty):
        if ty.name == 'array':
            element = self.describe(ty.elem, views=True)
            if element is None:
                return None
            layout = self.backend.layouts.layout(ty, 'wasm32')
            data, = layout.fields
            array = data.layout
            if (data.name != 'data' or data.offset != 0 or array.kind != 'array'
                    or array.count != ty.size or array.size != layout.size
                    or not _matches_layout(element, array.element)):
                return None
            return BorrowedArray(layout.size, ty.size, element,
                                 isinstance(element, _AGGREGATES) and element.has_view)
        if ty.name == 'slice':
            element = self.describe(ty.elem, views=True)
            if element is None:
                return None
            layout = self.backend.layouts.layout(ty, 'wasm32')
            data, length = layout.fields
            if (data.name != 'data' or data.layout.kind != 'pointer' or data.layout.size != 4
                    or length.name != 'len' or length.layout.size != 8):
                return None
            return BorrowedRecord(str(ty).encode(), layout.size, (
                (b'data', WasmPointer(element), data.offset),
                (b'len', _source_type('usize', 0x7e), length.offset)), has_view=True)
        record = self.backend.ir.records.get(ty.name)
        if not record or not record.children or ty.name.startswith('@'):
            return None
        if record.kind == 'enum':
            return self._enum(ty, record)
        if record.kind != 'type' or record.attrs.get('variant_record'):
            return None
        layout = self.backend.layouts.layout(ty, 'wasm32')
        if layout.kind != 'struct' or len(layout.fields) != len(record.children):
            return None
        members = []
        for field, stored in zip(record.children, layout.fields):
            member = self.describe(field.attrs['type'], views=True)
            if member is None or stored.name != 'f_' + field.value:
                return None
            if not _matches_layout(member, stored.layout):
                return None
            members.append((field.value.encode(), member, stored.offset))
        has_view = any(isinstance(t, _AGGREGATES) and t.has_view for _, t, _ in members)
        return BorrowedRecord(ty.name.encode(), layout.size, tuple(members), has_view)

    def _enum(self, ty, record):
        # A caught error may be just a code word in a result. Niche enums
        # have no independent tag. Neither has this tag-and-union layout.
        if record.attrs.get('error_enum'):
            return None
        layout = self.backend.layouts.layout(ty, 'wasm32')
        if layout.kind != 'struct' or len(layout.fields) != 2:
            return None
        tag, payload = layout.fields
        if (tag.name != 'tag' or tag.offset != 0 or tag.layout.kind != 'scalar'
                or tag.layout.size != 4 or payload.name != 'payload' or payload.layout.kind != 'union'):
            return None
        fields = iter(payload.layout.fields)
        variants = []
        has_view = False
        for number, variant in enumerate(record.children, 1):
            target = variant.attrs['type']
            member = None
            if target != VOID:
                stored = next(fields, None)
                member = self.describe(target, views=True)
                if (member is None or stored is None or stored.name != f'v_{number}'
                        or stored.offset != 0 or not _matches_layout(member, stored.layout)):
                    return None
                has_view |= isinstance(member, _AGGREGATES) and member.has_view
            variants.append((variant.value.encode(), member))
        return BorrowedEnum(ty.name.encode(), layout.size, tuple(variants), payload.offset, has_view)


def source_bindings(backend):
    """Match surviving function names to source slots recorded during emission."""
    bindings = {}
    memory_types = _MemoryTypes(backend)
    for name in dict.fromkeys((*backend.functions, *sorted(getattr(backend, "inlined", ())))):
        fn = backend.ir.functions[name]
        found = _scope_bindings(fn, backend.dwarf_slots, backend.memory, memory_types)
        parameters = {}
        for p in fn.attrs['params']:
            if p.value == '_':
                continue
            ty = p.attrs['type'].name
            if backend.dwarf_slots.get(id(p)) is DIRECT_ADDRESS:
                # The emitter uses the incoming address directly, including
                # shared and mutable records and stable by-value snapshots.
                ty = memory_types.describe(p.attrs['type'], views=True)
            elif p.attrs.get('readonly') or p.attrs['mutable']:
                if not backend.memory or ty not in _SOURCE_TYPES:
                    continue
                ty = backend.dwarf_slots.get(id(p), BorrowedScalar(ty))
            parameters[p.value.encode()] = ty
        if found or parameters:
            bindings[name.encode()] = found, parameters
    return bindings


def _scope_bindings(fn, allocated, memory, memory_types):
    # Record the expected control path for each store in emission order.
    # A branch may skip an assignment, but every path reaching a visible
    # local must first execute its initializer in the declaring scope.
    declarations, paths = {}, {}
    parameters = {p.attrs['binding'] for p in fn.attrs['params'] if 'binding' in p.attrs}
    stable = parameters.copy()
    slice_stability = {}

    def stable_place(place):
        # A field or fixed array element shares its root's storage. A buffer
        # element could be freed or relocated after the last alias use.
        while place.kind in ('member', 'index'):
            parent = place.children[0]
            if place.kind == 'index' and parent.attrs['resolved'].name != 'array':
                # A slice parameter borrows caller storage for the call, but
                # rebinding its descriptor can redirect it to a local buffer.
                if parent.kind != 'name' or parent.attrs['resolved'].name != 'slice':
                    return False
                binding = parent.attrs.get('binding')
                if binding not in parameters:
                    return False
                if binding not in slice_stability:
                    slice_stability[binding] = descriptor_untouched(fn, binding)
                return slice_stability[binding]
            place = parent
        return place.kind == 'name' and place.attrs.get('binding') in stable

    def visit(body, path, *, elided=False):
        for node in body:
            if node.kind in ('return', 'continue', 'break'):
                break
            # MemoryEmitter registers a deferred call without emitting a
            # store or opening a block. Its exit code still goes through
            # the ordinary slot-write and frame lifetime checks in _slots.
            if node.kind == 'expr' or (memory and node.kind == 'defer'):
                continue
            if node.kind == 'if':
                # The range wrapper has no instruction. A continue target
                # adds a real block around the body, ending before the step.
                if node.attrs.get('range_scope'):
                    latched = node.attrs.get('latched')
                    if not visit(node.attrs['body'], path + ((BLOCK,) if latched else ()), elided=not latched):
                        return False
                    continue
                # MemoryEmitter drops the synthetic match wrapper, leaving
                # the individual arms as ordinary if/else scopes.
                if node.attrs.get('match_scope') and memory:
                    if not visit(node.attrs['body'], path, elided=True):
                        return False
                    continue
                if not visit(node.attrs['body'], path + (IF,)):
                    return False
                if not visit(node.attrs['else'] or (), path + (ELSE,)):
                    return False
            elif node.kind == 'while':
                if not visit(node.attrs['body'], path + (BLOCK, LOOP)):
                    return False
            elif node.kind == 'assign':
                target = node.children[0]
                if target.kind in ('member', 'index') and memory:
                    # Writes through an address do not rebind the pointer.
                    continue
                if target.kind != 'name' or 'binding' not in target.attrs:
                    return False
                binding = target.attrs['binding']
                if binding in paths:
                    paths[binding].append(path)
            elif node.kind == 'bind':
                if 'binding' not in node.attrs:
                    continue
                if not node.attrs.get('borrow_alias') or (
                        node.attrs.get('alias_mutable') and stable_place(node.children[0])):
                    stable.add(node.attrs['binding'])
                if id(node) not in allocated:
                    continue
                ty = node.attrs['resolved'].name
                # A scope without an emitted end cannot bound its direct
                # declarations. Range indices have a separate guard and step.
                induction = bool(node.attrs.get('loop_index'))
                if elided and not induction:
                    continue
                # A positional payload's token names the variant, while
                # the binding itself carries the name from the pattern.
                named = node.value == node.token.text or node.children[0].kind == 'enum_take'
                if not named or node.value == '_' or node.value.startswith('@'):
                    continue
                slot = allocated[id(node)]
                if isinstance(slot, AliasSlot):
                    if induction or node.attrs['binding'] not in stable:
                        continue
                    target = memory_types.describe(node.attrs['resolved'])
                    if target is None:
                        continue
                    slot, ty = slot.index, AliasType(target, slot.stack)
                elif isinstance(slot, FrameSlot):
                    if induction:
                        continue
                    ty = memory_types.describe(node.attrs['resolved'])
                    if ty is None:
                        continue
                elif ty not in _SOURCE_TYPES:
                    continue
                if slot in declarations:
                    return False
                stores = [path]
                if not isinstance(ty, AliasType):
                    paths[node.attrs['binding']] = stores
                declarations[slot] = (node.value.encode(), ty, stores, induction)
            else:
                return False
        return True

    return declarations if visit(fn.children, ()) else {}


class _FrameTrace:
    """Track frame access and lifetime in the same control walk as promoted locals."""

    def __init__(self, slots):
        self.slots = slots
        self.base, self.stack = slots[0].base, slots[0].stack
        self.writes, self.changes = [], []
        self.starts, self.ends = {}, {}

    def record(self, pc, op, index, length, blocks):
        if op == LOCAL_GET and index == self.base:
            self.starts[pc] = tuple(blocks)
        elif 0x36 <= op <= 0x3e or op in (MEMORY_COPY, MEMORY_FILL):
            self.ends[pc + length] = tuple(blocks)
        elif op in (LOCAL_SET, LOCAL_TEE) and index == self.base:
            # Only the prologue may write the frame pointer.
            self.writes.append(pc + length if not blocks and op == LOCAL_TEE else None)
        elif op == GLOBAL_SET and index == self.stack:
            self.changes.append((pc, pc + length))

    def variables(self, body, arity, bounds, types, bindings, scope_ends, initializers):
        if not bounds or not arity <= self.base < bounds[-1] or types[bisect_right(bounds, self.base)] != 0x7f:
            return {}
        if len(self.changes) < 2 or self.writes != [self.changes[0][0]]:
            return {}
        code = bytes(body)
        allocated = self.changes[0][1]
        releases = []
        for pc, after in self.changes[1:]:
            releases.append(pc)
            # Other arms can still use the frame after a returning arm.
            # Never resume a location past an unrecognized stack change.
            if code[after:after + 1] != bytes([RETURN]):
                break
        result = {}
        for slot in self.slots:
            if (slot.base, slot.stack) != (self.base, self.stack):
                continue
            name, ty, paths, _ = bindings[slot]
            # A recorded initializer must still end at a store. Otherwise,
            # match both ends of its emitted bytes in the same scope.
            matches = {pc for pc in initializers.get(slot.offset, ())
                       if allocated < pc < releases[-1] and pc in self.ends}
            if not matches:
                for initializer in set(slot.initializers):
                    pos = code.find(initializer, allocated, releases[-1])
                    while pos >= 0:
                        end = pos + len(initializer)
                        if pos in self.starts and self.starts[pos] == self.ends.get(end):
                            matches.add(end)
                        pos = code.find(initializer, pos + 1, releases[-1])
            if len(matches) != 1:
                continue
            low = matches.pop()
            scope = self.ends[low]
            if tuple(op for op, _ in scope) != paths[0]:
                continue
            high = releases[bisect_left(releases, low)]
            if scope:
                boundary = scope_ends.get(scope[-1], 0)
                high = min(high, boundary)
                slot = slot._replace(boundary=boundary)
            if low < high:
                if isinstance(ty, str):
                    ty = _source_type(ty, _SOURCE_TYPES[ty][0])
                result[slot] = name, ty, (low, high)
        return result


def _reload_end(body, after, index, initializers):
    """Match a direct call followed immediately by a reload of the same cache."""
    reader = WasmReader(body[after:])
    if not reader or reader.byte() != CALL:
        return None
    try:
        reader.leb()  # callee index
    except ValueError:
        return None
    start = after + reader.pos
    for setup in initializers:
        reload = local_get(index) + setup
        if body[start:start + len(reload)] == reload:
            return start + len(reload)
    return None


def _cache_location(index, slot, low, high, lends):
    """A flushed scalar lives in caller memory until the reload completes."""
    local = _local_value(slot)
    entries = []
    for start, end in lends:
        if start >= high:
            break
        if start < low:
            continue
        if low < start:
            entries.append((low, start, local))
        entries.append((start, min(end, high), _memory_location(index, 0)))
        low = end
    if not entries:
        return local
    if low < high:
        entries.append((low, high, local))
    return entries


def _location_ranges(events, base):
    """Resolve storage marks to instruction boundaries in the final body."""
    active, ranges, stacks, initializers = {}, {}, {}, {}
    for offset, own, event, slot in events:
        pc = base + offset
        if event in ('allocate', 'release'):
            stacks.setdefault(pc, set()).add(own)
        elif own and event == 'initialize':
            initializers.setdefault(slot, []).append(pc)
        elif own and event == 'lend':
            start, depth = active.get(slot, (pc, 0))
            active[slot] = start, depth + 1
        elif own and event == 'reload' and slot in active:
            start, depth = active[slot]
            if depth == 1:
                if start < pc:
                    ranges.setdefault(slot, []).append((start, pc))
                del active[slot]
            else:
                active[slot] = start, depth - 1
    return ranges, {pc for pc, owners in stacks.items() if owners == {False}}, initializers


def _slots(body, params, names, wasm_locals, bindings, parameters=None, location_events=()):
    # Direct Wasm names source parameters using their actual ABI indices.
    # Hidden result and "using" slots can leave gaps. A named non-parameter
    # local has no lexical scope information, so leave it out.
    arity = len(params)
    slots = {i: name for i, name in names.items() if i < arity and name}
    parameters = parameters or {}
    parameter_types = {i: parameters.get(name) for i, name in slots.items()}
    machine = {}
    if not slots and not wasm_locals and not bindings:
        return {}, machine, {}
    reader = WasmReader(body)
    # Keep run-length declarations compressed even for huge local counts.
    bounds, types, total = [], [], arity
    for _ in range(reader.leb()):
        total += reader.leb()
        bounds.append(total)
        types.append(reader.byte())
    caches, ready, escapes = {}, {}, {}
    flushed = {}
    lends, foreign_stack_writes, frame_initializers = _location_ranges(location_events, reader.pos)
    lend_cursor = dict.fromkeys(lends, 0)
    for i, ty in parameter_types.items():
        if isinstance(ty, CachedScalar) and params[i] == 0x7f and arity <= ty.slot < total:
            source = _source_type(ty.name, types[bisect_right(bounds, ty.slot)])
            if source:
                caches[i] = ty, source, (ty.read + local_set(ty.slot), ty.read + local_tee(ty.slot))
    # A branch can only jump backwards to an enclosing loop. A write in
    # such a loop can be observed on the next iteration even before that
    # write's PC. Stop at the outermost enclosing loop in that case.
    pc = reader.pos
    limits, blocks, writes = {}, [], {}
    scope_ends, loop_entries, steps = {}, {}, {}
    index_reads, global_writes = {}, {}
    frames = [slot for slot in bindings if isinstance(slot, FrameSlot)]
    trace = _FrameTrace(frames) if frames else None
    try:
        for opcode, index, raw in decode_structure(body[reader.pos:]):
            foreign_stack_write = opcode == GLOBAL_SET and pc + len(raw) in foreign_stack_writes
            if opcode == GLOBAL_SET and not foreign_stack_write:
                global_writes.setdefault(index, []).append(pc)
            if trace and not foreign_stack_write:
                trace.record(pc, opcode, index, len(raw), blocks)
            if wasm_locals and opcode in (LOCAL_GET, LOCAL_SET, LOCAL_TEE) and index >= arity:
                if index >= total:
                    raise ValueError('invalid Wasm local index')
                ty = types[bisect_right(bounds, index)]
                if ty in _SLOT_TYPES:
                    machine[index] = ty
            if opcode in (LOCAL_SET, LOCAL_TEE) and index in bindings:
                expected = bindings[index][2]
                low, count, scope = writes.get(index, (pc + len(raw), 0, tuple(blocks)))
                # Compare opcodes to the source, then compare actual opening
                # PCs to reject writes in sibling branches or consecutive loops.
                if (not arity <= index < total or count >= len(expected)
                        or tuple(op for op, _ in blocks) != expected[count]
                        or tuple(blocks[:len(scope)]) != scope):
                    low = None
                writes[index] = low, count + 1, scope
                if bindings[index][3] and count == 1 and blocks and blocks[-1][0] == LOOP:
                    steps[index] = blocks[-1], pc
            if blocks and blocks[-1][0] == LOOP:
                loop = blocks[-1]
                if opcode == LOCAL_GET and index in bindings and bindings[index][3]:
                    index_reads.setdefault((loop, index), pc)
                elif opcode == BR_IF and index == 1:
                    loop_entries.setdefault(loop, pc + len(raw))
            if opcode in (LOCAL_SET, LOCAL_TEE) and index in slots:
                limit = next((start for op, start in blocks if op == LOOP), pc)
                limits[index] = min(limits.get(index, limit), limit)
            elif opcode == LOCAL_GET and index in caches:
                ty, _, initializers = caches[index]
                after = pc + len(raw)
                # The setup load must dominate every visible point. An address
                # use other than a scalar load or cache flush may lend storage
                # to a callee, so end the cache location before that use.
                if body[after:after + len(ty.read)] == ty.read:
                    if not blocks:
                        for setup in initializers:
                            if body[after:after + len(setup)] == setup:
                                ready.setdefault(index, after + len(setup))
                                break
                elif body[after:after + len(ty.flush)] == ty.flush:
                    flushed[index] = after + len(ty.flush)
                else:
                    spans = lends.get(index, ())
                    cursor = lend_cursor.get(index, 0)
                    while cursor < len(spans) and spans[cursor][1] <= pc:
                        cursor += 1
                    lend_cursor[index] = cursor
                    if cursor >= len(spans) or spans[cursor][0] > pc:
                        # Without emitter events, only recognize the original
                        # uninterrupted flush, pointer, direct call and reload.
                        reload = None
                        if not location_events and flushed.get(index) == pc:
                            reload = _reload_end(body, after, index, initializers)
                        if reload is not None and index in ready:
                            lends.setdefault(index, []).append((pc, reload))
                        else:
                            limit = next((start for op, start in blocks if op == LOOP), pc)
                            escapes[index] = min(escapes.get(index, limit), limit)
            if opcode in (BLOCK, IF, LOOP):
                blocks.append((opcode, pc))
            elif opcode in (ELSE, END) and blocks:
                scope_ends[blocks.pop()] = pc
                if opcode == ELSE:
                    blocks.append((ELSE, pc))
            pc += len(raw)
    except Unsupported:
        return {}, {}, {}
    # An index is initialized outside its loop and updated at the end.
    # Expose it only between the successful guard and the step store.
    # End the body's other locals there too, before the next iteration.
    ranges = {}
    for index, (loop, step) in steps.items():
        low, count, _ = writes[index]
        entry = loop_entries.get(loop)
        if (low is not None and count == len(bindings[index][2]) == 2 and entry is not None
                and low <= loop[1] < index_reads.get((loop, index), 0) < entry < step < scope_ends.get(loop, 0)):
            ranges[index] = entry, step
            scope_ends[loop] = step
    variables = trace.variables(body, arity, bounds, types, bindings, scope_ends, frame_initializers) if trace else {}
    for index, (low, count, scope) in writes.items():
        name, ty, expected, induction = bindings[index]
        high = scope_ends.get(scope[-1], 0) if scope else pc
        # Missing or additional writes could indicate a rewrite or slot reuse.
        if low is None or count != len(expected):
            continue
        if induction:
            if index not in ranges:
                continue
            low, high = ranges[index]
        carrier = types[bisect_right(bounds, index)]
        if isinstance(ty, AliasType):
            if carrier != 0x7f:
                continue
            index = AliasSlot(index, ty.stack, high)
            changes = global_writes.get(ty.stack, ())
            pos = bisect_left(changes, low)
            if pos < len(changes):
                high = min(high, changes[pos])
            source_type = ty.target
        else:
            source_type = _source_type(ty, carrier)
        if low < high and source_type:
            variables[index] = (name, source_type, (low, high))
    # Relative to the body start. None denotes a whole-body location.
    locations = {}
    for i, name in slots.items():
        high = limits.get(i, pc)
        cache_end = min(high, escapes.get(i, high))
        if i in ready and ready[i] < cache_end:
            ty, source, _ = caches[i]
            location = _cache_location(i, ty.slot, ready[i], cache_end, lends.get(i, ()))
            locations[i] = name, (ready[i], cache_end), source, location
        elif high > reader.pos:
            span = (reader.pos, high) if i in limits else None
            locations[i] = _parameter(i, name, span, parameter_types[i], params[i])
    return locations, machine, variables


def _sections(binary):
    reader = WasmReader(binary)
    if reader.take(8) != b'\0asm\x01\0\0\0':
        raise ValueError('expected a core Wasm module')
    code = lines = None
    imports, names, locals_by_function = 0, {}, {}
    signatures, functions = [], []
    while reader:
        kind, length = reader.byte(), reader.leb()
        start = reader.pos
        payload = WasmReader(reader.take(length))
        if kind == 1:
            for _ in range(payload.leb()):
                if payload.byte() != 0x60:
                    raise ValueError('expected a Direct Wasm function type')
                params, results = payload.take(payload.leb()), payload.take(payload.leb())
                if any(t not in (0x7f, 0x7e, 0x7d, 0x7c) for group in (params, results) for t in group):
                    raise ValueError('expected scalar Direct Wasm signature')
                signatures.append(bytes(params))
            if payload:
                raise ValueError('unexpected trailing type data')
        elif kind == 2:
            # Direct Wasm imports functions only. They consume function
            # indices but have no entries in the code section.
            imports = payload.leb()
            for _ in range(imports):
                payload.take(payload.leb())
                payload.take(payload.leb())
                if payload.byte() != 0:
                    raise ValueError('expected only Direct Wasm function imports')
                payload.leb()
            if payload:
                raise ValueError('unexpected trailing import data')
        elif kind == 3:
            for _ in range(payload.leb()):
                signature = payload.leb()
                if signature >= len(signatures):
                    raise ValueError('invalid function type index')
                functions.append(signatures[signature])
            if payload:
                raise ValueError('unexpected trailing function data')
        elif kind == 10:
            if code is not None:
                raise ValueError('duplicate code section')
            code = start, payload
        elif kind == 0:
            name = payload.take(payload.leb())
            if name in (b'.debug_line', b'.debug_info', b'.debug_abbrev', b'.debug_loc'):
                raise ValueError(f'module already has {bytes(name).decode()}')
            if name == b'name':
                _read_names(payload, names, locals_by_function)
            if name == b'crank.lines':
                if lines is not None:
                    raise ValueError('duplicate crank.lines')
                lines = payload
    if code is None or lines is None:
        raise ValueError('expected Direct Wasm code and crank.lines (build with --line-table)')
    # Join unified indices to the code section's defined-function order.
    metadata = [(names.get(i), params, locals_by_function.get(i, {}))
                for i, params in enumerate(functions, imports)]
    return code[0], code[1], lines, metadata


def _sequences(base, code, lines, file_count, metadata):
    # crank.lines resets at each body, after its length field. End the
    # preceding sequence at the actual body end, before the next length.
    remaining = code.leb()
    if remaining != len(metadata):
        raise ValueError('inconsistent function and code counts')
    address = -base  # Wasm DWARF addresses are relative to the code payload.
    end, rows = None, []
    index = -1
    for _ in range(lines.leb()):
        address += lines.leb()
        file, line = lines.leb(), lines.leb()
        if not file:
            if rows:
                yield index, start, rows, end
            if line or not remaining:
                raise ValueError('unexpected function boundary in crank.lines')
            length = code.leb()
            if address != code.pos:
                raise ValueError('invalid function boundary in crank.lines')
            index += 1
            start = code.pos
            code.take(length)
            remaining -= 1
            end, rows = code.pos, []
        else:
            if end is None or address >= end or file > file_count or not line:
                raise ValueError('invalid statement in crank.lines')
            rows.append((address, file, line))
    if remaining or code or lines:
        raise ValueError('inconsistent code and crank.lines lengths')
    if rows:
        yield index, start, rows, end


def _program(rows, end):
    address, file, line = rows[0][0], 1, 1
    program = bytearray(b'\x00\x05\x02' + struct.pack('<I', address))  # DW_LNE_set_address
    for target, source, number in rows:
        if source != file:
            program += b'\x04' + uleb(source)  # DW_LNS_set_file
        if number != line:
            program += b'\x03' + sleb(number - line, 64)  # DW_LNS_advance_line
        if target != address:
            program += b'\x02' + uleb(target - address)  # DW_LNS_advance_pc
        program += b'\x01'  # DW_LNS_copy
        address, file, line = target, source, number
    program += b'\x02' + uleb(end - address) + b'\x00\x01\x01'  # DW_LNE_end_sequence
    return program


def _custom(name, data):
    payload = uleb(len(name)) + name + data
    return b'\0' + uleb(len(payload)) + payload


def _unit(data):
    return struct.pack('<I', len(data)) + data


def _local_value(index):
    # DW_OP_WASM_location (local, index), DW_OP_stack_value
    return b'\xed\x00' + uleb(index) + b'\x9f'


def _memory_location(index, offset):
    # DW_OP_WASM_location followed by DW_OP_plus_uconst.
    return b'\xed\x00' + uleb(index) + b'\x23' + uleb(offset)


def _parameter(index, label, span, ty, carrier):
    if isinstance(ty, _AGGREGATES) and carrier == 0x7f:
        return label, span, ty, _memory_location(index, 0)
    if isinstance(ty, BorrowedScalar) and carrier == 0x7f:
        # The local holds a wasm32 address. Leave that address on the
        # expression stack, without DW_OP_stack_value, as for frame slots.
        _, encoding, size = _SOURCE_TYPES[ty.name]
        return label, span, (ty.name.encode(), encoding, size), _memory_location(index, 0)
    return label, span, _source_type(ty, carrier), _local_value(index)


def _variable_location(slot):
    if isinstance(slot, FrameSlot):
        return _memory_location(slot.base, slot.offset)
    if isinstance(slot, AliasSlot):
        return _memory_location(slot.index, 0)
    return _local_value(slot)


def _scope_boundary(index, span, size):
    # A stack restore can end a location before its lexical block ends.
    if isinstance(index, (FrameSlot, AliasSlot)):
        return index.boundary if index.boundary is not None else size
    return span[1]


def _emit_enum(info, references, record):
    tag = len(info) + 4
    info += b'\x11' + record.name + b'.tag\0\x07\x04'
    for number, (label, _) in enumerate(record.variants, 1):
        info += b'\x12' + label + b'\0' + uleb(number)
    info += b'\0'
    references[record] = len(info) + 4
    info += b'\x0c' + record.name + b'\0' + uleb(record.size)
    # DW_AT_discr points to the immediately following tag member.
    # No default arm: zero and empty variants expose no payload.
    has_payload = any(member is not None for _, member in record.variants)
    if has_payload:
        info += b'\x13'
        info += struct.pack('<I', len(info) + 4 + 4)  # CU length and ref4
    info += b'\x0dtag\0' + struct.pack('<I', tag) + b'\0'
    if has_payload:
        for number, (label, member) in enumerate(record.variants, 1):
            if member is not None:
                info += b'\x14' + uleb(number)
                info += b'\x0d' + label + b'\0' + struct.pack('<I', references[member])
                info += uleb(record.payload_offset) + b'\0'
        info += b'\0'
    info += b'\0'


InlineScope = namedtuple('InlineScope', 'low high origin name call_file call_line column decl_file decl_line values children')


def _inline_scopes(body, params, events, bindings, inline_sources, files):
    if not inline_sources:
        return []
    sources, rows = inline_sources
    reader = WasmReader(body)
    for _ in range(reader.leb()):
        reader.leb()
        reader.byte()
    prefix = reader.pos
    active, roots = [], []
    for offset, owner, event, payload in events:
        pc = prefix + offset
        if event == 'inline_start':
            active.append((pc, owner, payload, [], []))
        elif event == 'inline_end' and active:
            low, function, (site, carriers, slots), storage, children = active.pop()
            site_row, column = site
            file, line = rows[site_row]
            if owner != function or low >= pc or file.encode() not in files:
                continue
            display, declared, names, types = sources[function]
            locals_by_slot, parameter_types = bindings.get(function.encode(), ({}, {}))
            region = body[low:pc]
            try:
                after, writes = low, {}
                for op, index, raw in decode_structure(region):
                    after += len(raw)
                    if op in (LOCAL_SET, LOCAL_TEE):
                        writes[after] = index
                written = set(writes.values())
            except Unsupported:
                continue
            lends, _, _ = _location_ranges(storage, prefix)
            ready = {prefix + at: slot for at, _, kind, slot in storage
                     if kind == 'cache_ready' and writes.get(prefix + at) == slot}
            values = []
            for slot, name in names.items():
                label = name.encode()
                source = parameter_types.get(label)
                carrier = carriers[slot]
                if isinstance(carrier, tuple):
                    ty = _source_type(source, types[slot])
                    if ty:
                        values.append((label, ty, (low, pc), b'\x11' + sleb(carrier[0], 64) + b'\x9f', True))
                elif carrier not in written and isinstance(source, CachedScalar):
                    cache = slots[source.slot]
                    initial = [at for at, ready_slot in ready.items() if ready_slot == cache and low <= at < pc]
                    ty = _source_type(source.name, _SOURCE_TYPES[source.name][0])
                    if len(initial) == 1 and ty:
                        start = initial[0]
                        location = _cache_location(carrier, cache, start, pc, lends.get(carrier, ()))
                        values.append((label, ty, (start, pc), location, True))
                elif carrier not in written:
                    _, _, ty, location = _parameter(carrier, label, None, source, types[slot])
                    if ty:
                        values.append((label, ty, (low, pc), location, True))
            rebased = {}
            for index, binding in locals_by_slot.items():
                if isinstance(index, FrameSlot):
                    index = index._replace(base=slots[index.base], initializers=())
                else:
                    index = slots[index]
                rebased[index] = binding
            # Use the caller's declarations to validate rebased slots. The
            # region begins inside the inliner's own return block.
            region_events = [(prefix + offset - low, own, kind, slot)
                             for offset, own, kind, slot in storage]
            _, _, locals_ = _slots(bytes(body[:prefix]) + bytes(region), params, {}, False, rebased,
                                    location_events=region_events)
            for slot, (label, ty, (start, end)) in locals_.items():
                values.append((label, ty, (low + start - prefix, low + end - prefix), _variable_location(slot), False))
            place_file, place_line = declared
            entry = InlineScope(low, pc, function, display, files[file.encode()], line, column,
                                files[place_file.encode()], place_line, values, children)
            (active[-1][-1] if active else roots).append(entry)
        elif active:
            if owner == active[-1][1]:
                active[-1][-2].append((offset, True, event, payload))
            if event in ('allocate', 'release'):
                for parent in active[:-1]:
                    parent[-2].append((offset, False, event, payload))
    return roots


def _walk_inline(scopes):
    for scope in scopes:
        yield scope
        yield from _walk_inline(scope.children)


def _debug_info(subprograms):
    # DWARF 4, DWARF32, wasm32. Inline names avoid a separate string table.
    # Both low_pc and high_pc use DW_FORM_addr, with exclusive high_pc.
    abbrev = bytes([
        1, 0x11, 1,  # DW_TAG_compile_unit, children
        0x10, 0x17,  # DW_AT_stmt_list, DW_FORM_sec_offset
        0x11, 1, 0x12, 1, 0, 0,
        2, 0x2e, 0,  # DW_TAG_subprogram, no children
        0x03, 0x08,  # DW_AT_name, DW_FORM_string
        0x11, 1, 0x12, 1, 0, 0,
        3, 0x2e, 1,  # DW_TAG_subprogram with parameters
        0x03, 0x08, 0x11, 1, 0x12, 1, 0, 0,
        4, 0x05, 0,  # DW_TAG_formal_parameter
        0x03, 0x08,  # DW_AT_name, DW_FORM_string
        0x02, 0x18,  # DW_AT_location, DW_FORM_exprloc
        0, 0,
        5, 0x05, 0,  # DW_TAG_formal_parameter with a location list
        0x03, 0x08,  # DW_AT_name, DW_FORM_string
        0x02, 0x17,  # DW_AT_location, DW_FORM_sec_offset
        0, 0,
    ])
    used_types, aggregates = set(), {}

    def collect(ty):
        # Insert a definition only after all of its member references.
        if isinstance(ty, _AGGREGATES) or isinstance(ty, WasmPointer):
            if ty in aggregates:
                return
            if isinstance(ty, WasmPointer):
                collect(ty.target)
            elif isinstance(ty, BorrowedArray):
                collect(ty.element)
            elif isinstance(ty, BorrowedEnum):
                for _, member in ty.variants:
                    collect(member)
            else:
                for _, member, _ in ty.members:
                    collect(member)
            aggregates[ty] = None
        elif ty:
            used_types.add(ty)

    for name, _, _, slots, machine, variables, scopes in subprograms:
        if name:
            for _, _, ty, _ in slots.values():
                collect(ty)
            used_types.update(_SLOT_TYPES[ty] for ty in machine.values())
            for _, ty, _ in variables.values():
                collect(ty)
    origins = {}
    for *_, scopes in subprograms:
        for scope in _walk_inline(scopes):
            origins[scope.origin] = scope.name, scope.decl_file, scope.decl_line
            for _, ty, _, _, _ in scope.values:
                collect(ty)
    if origins:
        abbrev += bytes([
            21, 0x2e, 0,  # Abstract subprogram with declared inlining
            0x03, 0x08, 0x20, 0x0b, 0x3a, 0x0f, 0x3b, 0x0f, 0, 0,
            22, 0x1d, 1,  # Concrete expansion with call site and range
            0x31, 0x13, 0x58, 0x0f, 0x59, 0x0f, 0x57, 0x0f, 0x11, 1, 0x12, 1, 0, 0,
        ])
    if used_types or aggregates:
        abbrev += bytes([
            10, 0x05, 0,  # Typed parameter with a whole-body location
            0x03, 0x08, 0x49, 0x13, 0x02, 0x18, 0, 0,
            11, 0x05, 0,  # Typed parameter with a location list
            0x03, 0x08, 0x49, 0x13, 0x02, 0x17, 0, 0,
            6, 0x34, 0,  # DW_TAG_variable
            0x03, 0x08,  # DW_AT_name, DW_FORM_string
            0x34, 0x19,  # DW_AT_artificial, DW_FORM_flag_present
            0x49, 0x13,  # DW_AT_type, DW_FORM_ref4
            0x02, 0x18,  # DW_AT_location, DW_FORM_exprloc
            0, 0,
            8, 0x34, 0,  # DW_TAG_variable, source name, type and location list
            0x03, 0x08, 0x49, 0x13, 0x02, 0x17, 0, 0,
            7, 0x24, 0,  # DW_TAG_base_type
            0x03, 0x08,  # DW_AT_name, DW_FORM_string
            0x3e, 0x0b,  # DW_AT_encoding, DW_FORM_data1
            0x0b, 0x0b,  # DW_AT_byte_size, DW_FORM_data1
            0, 0,
        ])
    if aggregates:
        abbrev += bytes([
            15, 0x01, 1,  # DW_TAG_array_type, element type and byte size
            0x49, 0x13, 0x0b, 0x0f, 0, 0,
            16, 0x21, 0,  # DW_TAG_subrange_type, DW_AT_lower_bound and DW_AT_count
            0x22, 0x0f, 0x37, 0x0f, 0, 0,
            14, 0x0f, 0,  # DW_TAG_pointer_type, type and byte size
            0x49, 0x13, 0x0b, 0x0b, 0, 0,
            12, 0x13, 1,  # DW_TAG_structure_type, children
            0x03, 0x08,  # DW_AT_name, DW_FORM_string
            0x0b, 0x0f,  # DW_AT_byte_size, DW_FORM_udata
            0, 0,
            13, 0x0d, 0,  # DW_TAG_member
            0x03, 0x08, 0x49, 0x13,  # name and DW_AT_type, DW_FORM_ref4
            0x38, 0x0f,  # DW_AT_data_member_location, DW_FORM_udata
            0, 0,
        ])
    if any(isinstance(ty, BorrowedEnum) for ty in aggregates):
        abbrev += bytes([
            17, 0x04, 1,  # DW_TAG_enumeration_type for the unsigned tag
            0x03, 0x08, 0x3e, 0x0b, 0x0b, 0x0b, 0, 0,
            18, 0x28, 0,  # DW_TAG_enumerator, name and DW_AT_const_value
            0x03, 0x08, 0x1c, 0x0f, 0, 0,
            19, 0x33, 1,  # DW_TAG_variant_part, DW_AT_discr (ref4)
            0x15, 0x13, 0, 0,
            20, 0x19, 1,  # DW_TAG_variant, DW_AT_discr_value
            0x16, 0x0f, 0, 0,
        ])
    if any(_scope_boundary(slot, span, end - start) < end - start
           for _, start, end, _, _, variables, _ in subprograms for slot, (_, _, span) in variables.items()):
        abbrev += bytes([9, 0x0b, 1, 0x11, 1, 0x12, 1, 0, 0])  # DW_TAG_lexical_block
    abbrev += b'\0'
    locations = bytearray()
    base = subprograms[0][1]
    info = bytearray(struct.pack('<HIB', 4, 0, 4))
    info += b'\x01' + struct.pack('<III', 0, base, subprograms[-1][2])
    references = {}
    for ty in sorted(used_types):
        references[ty] = len(info) + 4  # ref4 includes the CU length field
        label, encoding, size = ty
        info += b'\x07' + label + b'\0' + bytes([encoding, size])

    for record in aggregates:
        if isinstance(record, BorrowedEnum):
            _emit_enum(info, references, record)
            continue
        references[record] = len(info) + 4
        if isinstance(record, BorrowedArray):
            info += b'\x0f' + struct.pack('<I', references[record.element]) + uleb(record.size)
            info += b'\x10\x00' + uleb(record.count) + b'\0'
            continue
        if isinstance(record, WasmPointer):
            info += b'\x0e' + struct.pack('<IB', references[record.target], 4)
            continue
        info += b'\x0c' + record.name + b'\0' + uleb(record.size)
        for label, ty, offset in record.members:
            info += b'\x0d' + label + b'\0' + struct.pack('<I', references[ty]) + uleb(offset)
        info += b'\0'

    def location_list(start, location, span):
        offset = len(locations)
        # DWARF 4 offsets are relative to the CU low_pc. Terminate once
        # per variable, even when it moves between a local and memory.
        entries = location if isinstance(location, list) else [(*span, location)]
        for low, high, expression in entries:
            locations.extend(struct.pack('<IIH', start - base + low, start - base + high, len(expression)))
            locations.extend(expression)
        locations.extend(bytes(8))
        return struct.pack('<I', offset)

    abstract = {}
    for name, (display, file, line) in origins.items():
        abstract[name] = len(info) + 4
        info += b'\x15' + display + b'\0\x01' + uleb(file) + uleb(line)

    def emit_inline(start, scopes):
        for scope in scopes:
            info.append(22)
            info.extend(struct.pack('<I', abstract[scope.origin]) + uleb(scope.call_file)
                        + uleb(scope.call_line) + uleb(scope.column)
                        + struct.pack('<II', start + scope.low, start + scope.high))
            for label, ty, span, location, parameter in scope.values:
                info.append(11 if parameter else 8)
                info.extend(label + b'\0' + struct.pack('<I', references[ty]))
                info.extend(location_list(start, location, span))
            emit_inline(start, scope.children)
            info.append(0)

    for name, start, end, slots, machine, variables, inline_scopes in subprograms:
        if not name:
            continue
        info.append(3 if slots or machine or variables or inline_scopes else 2)
        info += name + b'\0' + struct.pack('<II', start, end)
        for _, (parameter, span, ty, location) in sorted(slots.items()):
            info.append((10 if ty else 4) + (span is not None))
            info += parameter + b'\0'
            if ty:
                info += struct.pack('<I', references[ty])
            if span is None:
                info += uleb(len(location)) + location
            else:
                info += location_list(start, location, span)
        # A branch or loop ends at its else/end opcode. Siblings have distinct
        # ends, so they can never acquire each other's locals.
        scopes = {}
        def slot_order(slot):
            if isinstance(slot, FrameSlot):
                return 1, slot.offset
            return 0, slot.index if isinstance(slot, AliasSlot) else slot

        for index in sorted(variables, key=slot_order):
            variable, ty, span = variables[index]
            boundary = _scope_boundary(index, span, end - start)
            scopes.setdefault(boundary, []).append((index, variable, ty, span))
        # Emit contained ranges as children. A debugger must be able to
        # walk from the innermost active block to its enclosing variables.
        ranges = sorted((min(item[3][0] for item in entries), high, entries)
                        for high, entries in scopes.items() if high < end - start)
        ranges = sorted((min([low] + [inline.low for inline in inline_scopes
                                     if inline.low < low < inline.high <= high]), high, entries)
                        for low, high, entries in ranges)
        inline_by_end = {}
        for inline in inline_scopes:
            low, high = inline.low, inline.high
            containers = [boundary for begin, boundary, _ in ranges if begin <= low and high <= boundary]
            boundary = min(containers, default=end - start)
            if any(begin < high and low < other and not (begin <= low and high <= other)
                   for begin, other, _ in ranges):
                continue  # a rewrite left no unambiguous owning lexical block
            inline_by_end.setdefault(boundary, []).append(inline)
        open_ends = []

        def close_scope():
            emit_inline(start, inline_by_end.get(open_ends.pop(), ()))
            info.append(0)

        for low, high, entries in [(0, end - start, scopes.get(end - start, ())), *ranges]:
            while open_ends and low >= open_ends[-1]:
                close_scope()
            if high < end - start:
                info.extend(b'\x09' + struct.pack('<II', start + low, start + high))
                open_ends.append(high)
            for index, variable, ty, span in entries:
                info.extend(b'\x08' + variable + b'\0' + struct.pack('<I', references[ty]))
                info.extend(location_list(start, _variable_location(index), span))
        while open_ends:
            close_scope()
        for index, ty in sorted(machine.items()):
            # Wasm locals are always initialized and retain their index and
            # storage type across all assignments, even across control flow.
            location = _local_value(index)
            info += b'\x06' + f'wasm.local[{index}]'.encode() + b'\0'
            info += struct.pack('<I', references[_SLOT_TYPES[ty]]) + uleb(len(location)) + location
        emit_inline(start, inline_by_end.get(end - start, ()))
        if slots or machine or variables or inline_scopes:
            info += b'\0'
    info += b'\0'
    sections = _custom(b'.debug_abbrev', abbrev)
    if locations:
        sections += _custom(b'.debug_loc', locations)
    return sections + _custom(b'.debug_info', _unit(info))


def append_dwarf(binary, bindings, *, wasm_locals=False, location_events=None, inline_sources=None):
    """Append debug sections without moving code or existing metadata."""
    base, code, lines, metadata = _sections(binary)
    location_events = location_events or {}
    # Minimum instruction length, max ops, default is_stmt, line base/range,
    # opcode base, standard opcode operand counts, empty directory table.
    header = bytearray(struct.pack('<BBBbBB', 1, 1, 1, -5, 14, 13))
    header += bytes([0, 1, 1, 1, 1, 0, 0, 0, 1, 0, 0, 1, 0])
    count = lines.leb()
    files = {}
    for index in range(count):
        name = bytes(lines.take(lines.leb()))
        if not name or b'\0' in name:
            raise ValueError('invalid source file name')
        files[name] = index + 1
        header += name + bytes(4)  # NUL terminator, directory, mtime and size
    if inline_sources:
        for _, (file, _), _, _ in inline_sources[0].values():
            name = file.encode()
            if name not in files:
                files[name] = len(files) + 1
                header += name + bytes(4)
    header += b'\0'
    unit = bytearray(struct.pack('<HI', 4, len(header))) + header
    subprograms = []
    for index, start, rows, end in _sequences(base, code, lines, count, metadata):
        unit += _program(rows, end)
        name, params, local_names = metadata[index]
        locals_by_slot, parameters = bindings.get(name, ({}, {}))
        # Match by the emitted name and actual ABI slot, including any
        # hidden result argument. A standalone probe has no source types.
        events = location_events.get(name, ())
        physical, depth = [], 0
        for pc, owner, event, slot in events:
            if event == 'inline_start':
                depth += 1
            elif event == 'inline_end':
                depth -= 1
            elif depth == 0 or event in ('allocate', 'release'):
                physical.append((pc, depth == 0 and owner is not None and owner.encode() == name, event, slot))
        slots, machine, variables = _slots(code.data[start:end], params, local_names, wasm_locals,
                                           locals_by_slot, parameters, physical)
        scopes = _inline_scopes(code.data[start:end], params, events,
                               bindings, inline_sources, files)
        subprograms.append((name, start, end, slots, machine, variables, scopes))
    result = binary + _custom(b'.debug_line', _unit(unit))
    return result + _debug_info(subprograms) if subprograms else result
