"""Bounded reference interpreter. Host Python memory management is not language ABI."""
from __future__ import annotations
from dataclasses import dataclass
from functools import cached_property
import copy
from itertools import islice
import math
import struct
import sys
import threading
from crank_lang.frontend.error_handlers import failure_code, shown_name
from crank_lang.frontend.frontend import HOST_NETWORK_GRANT_INTRINSICS, HOST_NETWORK_SERVE
from crank_lang.frontend.frontend import (
    BUFFER_INDEXED_MUTATION_INTRINSICS, BUFFER_MUTATION_INTRINSICS, Ty, Fault, VOID, NUMBERS,
    NUMERIC_INTRINSICS,
)
from crank_lang.semantics.ownership import owns
from crank_lang.integer_types import INTEGER_RANGES, INTEGER_TYPES
from crank_lang.ir.call_count_sums import call_count_additions, wrap

class F32NaN(float):
    """An f32 NaN made by f32_from_bits, with its pattern: a Python float is an f64, and
    narrowing a signalling NaN back to an f32 would quiet it."""
    def __new__(cls, bits):
        value = super().__new__(cls, "nan")
        value.bits = bits
        return value


@dataclass(frozen=True)
class FunctionValue:
    """A non-capturing function value: only the callee's name."""
    name: str


# Raw pointer traps of the interpreter allocation model (docs/design/unsafe-model-design.md section 6).
RAW_ACCESS_TRAPS = {"R030": "Access through a pointer with no allocation",
                    "R031": "Pointer offset is outside its allocation",
                    "R032": "Access after the allocation ended",
                    "R033": "Misaligned pointer access",
                    "R034": "Read of unwritten memory",
                    "R035": "Raw access conflicts with a live loan"}
# Interpreter addresses start above zero and leave a gap after each
# allocation, so one past its end never lands inside the next one.
RAW_FIRST_ADDRESS = 0x10000
RAW_ALLOCATION_GAP = 16


class RawAddress(int):
    """Interpreter-only derivation metadata. Equality and hashing use the address word."""
    def __new__(cls, address, generation, writable):
        value = super().__new__(cls, address)
        value.generation = generation
        value.writable = writable
        return value

    def __deepcopy__(self, memo):
        return self  # Copying a pointer preserves its original derivation.


@dataclass
class RawAllocation:
    """Storage a ptr.of or ptr.of_mut pointer was derived from (provenance)."""
    base: int
    size: int
    places: list
    root: object
    align: int = 1
    backing: object = None
    slab: object = None
    ended: bool = False
    @property
    def live(self):
        # A buffer keeps its identity across growth, but its old slab ends.
        return not self.ended and (self.slab is None or (
            not self.backing.released and self.backing.data is self.slab))
    @property
    def end(self): return self.base + self.size * len(self.places)

@dataclass(frozen=True)
class EnvPointer:
    """An own fn environment word: element 0 of the arena environment buffer."""
    place: object

def shortest_float_text(value, width):
    """The text core/format_float prints, from its Python mirror float_text."""
    from crank_lang.interpreter.float_text import float_text
    return float_text(value, width)


@dataclass
class Cell:
    value: object
    def get(self): return self.value
    def set(self, value): self.value = value

@dataclass
class Ref:
    container: object
    key: object
    root: Cell | None = None
    def get(self): return self.container[self.key]
    def set(self, value): self.container[self.key] = value

@dataclass
class InlineRef:
    """A field or element stored inside another place: replacing that whole place keeps this one valid."""
    parent: object
    key: object
    def get(self): return self.parent.get()[self.key]
    def set(self, value): self.parent.get()[self.key] = value

@dataclass
class Result:
    value: object = None
    error: str | None = None

@dataclass
class EnumValue:
    tag: int
    value: object = None

@dataclass
class EnumPayloadRef:
    enum: EnumValue
    def get(self): return self.enum.value


@dataclass(frozen=True)
class ReadonlyReference:
    """An internal borrowed-result handle, never a copy of the pointee owner."""
    place: object
    def get(self): return self.place.get()
    def __deepcopy__(self, memo): return self

class MutReference(ReadonlyReference):
    """The result of a function that returns E!mut V: its caller may write through it."""
    def set(self, value): self.place.set(value)

class SystemAllocator:
    """Opaque process-lifetime authority with no owning cleanup."""
    def __deepcopy__(self, memo): return self


@dataclass
class Arena:
    budget: int
    slot: int
    backing: list | None = None
    used: int = 0
    children: int = 0
    released: bool = False
    owner: object = None
    bound: bool = False
    # Bytes charged to --memory-limit while this arena owns heap backing.
    heap_charge: int = 0
    def __deepcopy__(self, memo): return self

class RegionData:
    """Typed checking cells in an actual fixed byte region.

    Scalar values write the original byte backing. Aggregate cells preserve
    Python owner identities; raw representation is inaccessible during a loan,
    and reset/destruction scrub the entire used prefix of the original array.
    """
    FORMATS = {**{row.name: row.struct_code for row in INTEGER_TYPES.values()},
               'bool': '?', 'f32': 'f', 'f64': 'd'}

    def __init__(self, arena, capacity, element, stride):
        self.arena, self.start, self.capacity = arena, arena.used + 16, capacity
        self.format, self.stride = self.FORMATS.get(element.name), stride
        self.cells = [None] * capacity if self.format is None else None
        # Prepare fresh payloads off-region. A recoverable host allocation error
        # during copying must not dirty the never-carved backing tail.
        self.staged = bytearray(capacity * stride) if self.format is not None else None
        self.published = False
        self.released = False

    def __len__(self): return 0 if self.released else self.capacity
    def __iter__(self):
        for index in range(len(self)): yield self[index]
    def __getitem__(self, index):
        if self.released or self.arena.released: raise ValueError('Released region storage')
        if not 0 <= index < self.capacity: raise IndexError(index)
        if self.format is None: return self.cells[index]
        start = index * self.stride
        data = self.staged if not self.published else self.arena.backing
        if self.published: start += self.start
        value = struct.unpack('<' + self.format, bytes(data[start:start+self.stride]))[0]
        # A NaN read through a Python float could come back quieted; its four bytes are its pattern.
        if self.format == 'f' and value != value: return F32NaN(int.from_bytes(data[start:start+4], 'little'))
        return value
    def __setitem__(self, index, value):
        if self.released or self.arena.released: raise ValueError('Released region storage')
        if not 0 <= index < self.capacity: raise IndexError(index)
        if self.format is None: self.cells[index] = value
        else:
            start = index * self.stride
            data = self.staged if not self.published else self.arena.backing
            if self.published: start += self.start
            if isinstance(value, F32NaN): data[start:start+4] = value.bits.to_bytes(4, 'little')
            else: data[start:start+self.stride] = struct.pack('<' + self.format, 0 if value is None else value)
    def publish(self):
        if self.format is not None:
            for index, value in enumerate(self.staged): self.arena.backing[self.start+index] = value
        self.staged = None
        self.published = True
    def clear(self):
        self.cells = None
        self.released = True


@dataclass
class Buffer:
    data: list | bytearray | RegionData
    arena: Arena | None = None
    owner: object = None
    released: bool = False
    bound: bool = False
    # Reserved buffers keep capacity in data and own only the initialized prefix.
    element_type: Ty | None = None
    initialized: int = 0
    # ByteBuilder and the Buffer(u8) produced by into_bytes share a slab.
    prefix_length: int | None = None
    # Interpreter-private logical capacity; None means the physical len(data).
    capacity: int | None = None
    # Bytes charged to --memory-limit for the heap slab this buffer owns.
    heap_charge: int = 0
    def logical_capacity(self): return len(self.data) if self.capacity is None else self.capacity
    def __deepcopy__(self, memo): return self
    def __len__(self):
        if self.prefix_length is not None: return self.prefix_length
        return len(self.data) if self.element_type is None else self.initialized
    def __getitem__(self, key):
        if self.released: raise ValueError("Use of released buffer")
        if self.prefix_length is not None and not 0 <= key < self.prefix_length:
            raise IndexError("Index outside the initialized buffer prefix")
        return self.data[key]
    def __setitem__(self, key, value):
        if self.released: raise ValueError("Use of released buffer")
        if self.prefix_length is not None and not 0 <= key < self.prefix_length:
            raise IndexError("Index outside the initialized buffer prefix")
        self.data[key] = value
    def __iter__(self):
        if self.prefix_length is not None or self.element_type is not None:
            return islice(self.data, len(self))
        return iter(self.data)
    def __eq__(self, other):
        if isinstance(other, (Buffer, Slice, list)):
            return same_value(list(self), list(other))
        return NotImplemented

class ResourceScope(list):
    def __init__(self):
        super().__init__()
        self.identities = set()
    def add(self, value):
        if id(value) not in self.identities:
            self.identities.add(id(value))
            self.append(value)


@dataclass
class Slice:
    storage: object
    start: int
    length: int
    def __deepcopy__(self, memo): return self
    def __len__(self): return self.length
    def __getitem__(self, index): return self.storage[self.start + index]
    def __setitem__(self, index, value): self.storage[self.start + index] = value
    def __iter__(self):
        for index in range(self.length): yield self[index]
    def __eq__(self, other):
        if isinstance(other, (Buffer, Slice, list)):
            return same_value(list(self), list(other))
        return NotImplemented


def same_value(a, b):
    """a == b part by part: a Python container takes one NaN object as equal to itself."""
    kind = type(a)
    if kind is not type(b): return a == b
    if kind is dict: return all(same_value(value, b[name]) for name, value in a.items())
    if kind is list: return len(a) == len(b) and all(map(same_value, a, b))
    if kind is EnumValue: return a.tag == b.tag and same_value(a.value, b.value)
    if kind is Result: return same_value(a.error, b.error) and same_value(a.value, b.value)
    return a == b


def view_of(value, start=0, end=None):
    if isinstance(value, str): value = list(value.encode("utf-8"))
    if end is None: end = len(value)
    if isinstance(value, Slice): return Slice(value.storage, value.start + start, end - start)
    return Slice(value, start, end - start)


class Return(Exception):
    def __init__(self, value): self.value = value
class Propagate(Exception):
    def __init__(self, result): self.result = result
class LoopExit(Exception):
    """Leaves the innermost loop, or the loop whose label is args[0]."""
    def targets(self, loop): return self.args[0] is None or self.args[0] == loop.attrs.get("label")
class Break(LoopExit): pass
class Continue(LoopExit): pass

# Call depth every backend reaches on ordinary functions: a debug Clang Wasm
# module, the shallowest, has a 64 KiB stack.
CALL_DEPTH = 1000
# For the thread on which crank.py repeats a command. Windows takes a thread stack below 256 MiB only (CPython thread_nt.h).
DEEP_STACK_BYTES = 256 * 1024 * 1024 - (1 << 20 if sys.platform == "win32" else 0)
DEEP_PYTHON_FRAMES = 200_000
# Python frames of a running program. How many one call takes depends on the nesting of its
# body, about five for a statement in another and two for an operand, so no number of calls
# bounds them. CPython keeps the frames of Python functions that call each other on the heap,
# about 250 bytes for each in use, so any thread's stack will do. That holds for a plain call;
# one with *args to a bound method takes the C stack, so nothing between expr() and invoke() uses it.
PROGRAM_FRAMES = 3_000_000


class ProgramFrames:
    """Raises Python's frame limit while a program runs. The limit is one for all threads,
    so the last program that ends puts it back."""
    lock, running, before = threading.Lock(), 0, 0
    def __enter__(self):
        with self.lock:
            if not ProgramFrames.running:
                ProgramFrames.before = sys.getrecursionlimit()
                sys.setrecursionlimit(max(ProgramFrames.before, PROGRAM_FRAMES))
            ProgramFrames.running += 1
    def __exit__(self, *_):
        with self.lock:
            ProgramFrames.running -= 1
            if not ProgramFrames.running: sys.setrecursionlimit(ProgramFrames.before)


class Interpreter:
    def __init__(self, checker, output=print, limit=200_000, input_reader=None, byte_writer=None,
                 native_evidence=None, memory_limit=None):
        from crank_lang.frontend.frontend import reject_foreign_features
        reject_foreign_features(checker.program if hasattr(checker, "program") and not hasattr(checker, "exports") else checker,
                                "interpreter", native_evidence)
        self.checker = checker
        self.count_sums, self.count_sum_cache = frozenset(), {}
        self.output = output
        self.input_reader = input_reader
        self.stream_reader = None
        self.timed_input = None
        self.timed_output = None
        self.byte_writer = byte_writer
        self.network_grant = self.network_connection = None
        self.network_request = False
        self.running_children = None  # os_children.Children, once a program starts one
        import os as host_os
        # Host data for os.args / os.env; embedders may replace both before run().
        self.program_args = ()
        self.random_bytes = getattr(host_os, "urandom", None)  # injectable host random provider
        # Windows has no bytes view of the environment; its names and values are text.
        self.environment = (dict(host_os.environb) if hasattr(host_os, "environb") else
                            {host_os.fsencode(name): host_os.fsencode(value) for name, value in host_os.environ.items()})
        self.scopes = [{}]
        self.capabilities = []
        self.type_maps = [{}]
        self.steps = 0
        self.limit = limit
        self.depth = 0
        self._raw_generation = 0
        self.resource_scopes = []
        self.drop_owners = []
        self.drop_temporaries = []
        # Cleanup values and unbound buffers and arenas share one creation order.
        self.registered = 0
        # Only programs with a Cleanup impl can see the order of releases, and pay for it.
        self.drop_plans = None
        if any(isinstance(r.attrs.get("drop"), str) for r in self.checker.records.values()):
            from crank_lang.backends.shared.backend_cleanup import DestructionPlans
            self.drop_plans = DestructionPlans(self.checker.records)
        self.return_scopes = []
        self.return_types = []
        self.live = 0
        import time
        self.monotonic_ns = time.monotonic_ns  # the clock hook of time.monotonic; a test may replace it
        self.wall_ns = time.time_ns  # time.since_epoch
        self.sleep_ns = lambda nanos: time.sleep(nanos / 1e9) if nanos > 0 else None  # time.sleep
        # Live heap bytes, each block rounded to 16 as in the C runtime: the --memory-limit
        # bound and the size of a leak in crank test.
        self.memory_limit = memory_limit
        self.heap_bytes = 0
        self.identity_counter = 0
        self.temporaries = {}
        self.arena_slots = [None] * 8
    @cached_property
    def layouts(self):
        """Storage layouts of the program's records, built at the first size or stride
        request: a program that never grows a buffer or takes a size loads no layout code."""
        from crank_lang.backends.shared.backend_layouts import BackendLayouts
        return BackendLayouts(self.checker.records)
    def tick(self, n):
        self.steps += 1
        if self.steps > self.limit: raise Fault("R001", f"Execution budget exceeded ({self.limit} steps)", n.token, "Check for an infinite loop or raise --steps.")
    def resolve(self, ty):
        if ty is None: return None
        if ty.name in self.type_maps[-1]: return self.type_maps[-1][ty.name]
        return Ty(ty.name, self.resolve(ty.elem) if ty.elem else None, ty.size)
    def coerce(self, value, ty, n):
        ty = self.resolve(ty)
        if ty is None: return value
        if ty.name == "error":
            if isinstance(value, Result): return value
            return Result(self.coerce(value, ty.elem, n))
        if ty.name in NUMBERS:
            if ty.name.startswith("f"):
                if ty.name == "f32" and isinstance(value, F32NaN): return value
                value = float(value)
                if ty.name == "f32":
                    try: value = struct.unpack("f", struct.pack("f", value))[0]
                    except OverflowError: value = math.copysign(math.inf, value)
                return value
            if isinstance(value, float) and not math.isfinite(value): raise Fault("R002", "Cannot convert a non-finite float to an integer", n.token)
            # Ptr and MutPtr lower to usize. Value-preserving integer casts,
            # including the address word of a pointer, keep its derivation.
            if not isinstance(value, RawAddress): value = int(value)
            low, high = INTEGER_RANGES[ty.name]
            if not low <= value <= high:
                if "raw_access_trap" in n.attrs:
                    raise Fault(n.attrs["raw_access_trap"], RAW_ACCESS_TRAPS[n.attrs["raw_access_trap"]], n.token)
                raise Fault("R002", f"Integer overflow for {ty}: {value}", n.token)
            return value
        if ty.name == "slice": return view_of(value)
        if ty.name == "array": return [self.coerce(v, ty.elem, n) for v in value]
        return value
    def adapt(self, value, source, target, n):
        source, target = self.resolve(source), self.resolve(target)
        if target.name == "error" and source != target:
            return Result(self.adapt(value, source, target.elem, n))
        if source.name == target.name == "array" and source != target:
            return [self.adapt(item, source.elem, target.elem, n) for item in value]
        return self.coerce(value, target, n)
    def cell(self, name, n):
        for scope in reversed(self.scopes):
            if name in scope: return scope[name]
        raise Fault("R003", f"No runtime binding for {name}", n.token)
    def scope_resources(self, name):
        """The resources of the block that declares this local."""
        return next(owned for scope, owned in zip(reversed(self.scopes), reversed(self.resource_scopes)) if name in scope)
    def equal_values(self, a, left, b, right, n):
        left, right = self.resolve(left), self.resolve(right)
        if left.name == "error" and left != right:
            b = self.adapt(b, right, left, n)
        if left.name in {"array", "slice", "buffer"} and right.name in {"array", "slice", "buffer"}:
            return len(a) == len(b) and all(self.equal_values(x, left.elem, y, right.elem, n)
                                            for x, y in zip(a, b))
        return same_value(a, b)
    def ref(self, n):
        if n.kind == "deref":
            reference = self.expr(n.children[0])
            if not isinstance(reference, ReadonlyReference):
                raise Fault("R003", "Expected a borrowed-result reference", n.token)
            return reference
        if n.kind == "name": return self.cell(n.value, n)
        if n.kind == "member": return Ref(self.expr(n.children[0]), n.value)
        if n.kind == "index":
            base = n.children[0]
            # A static table is one shared tuple: indexing reads it in place.
            items = self.static_values(base) if base.kind == "static_table" else self.expr(base)
            i = self.expr(n.children[1])
            if not 0 <= i < len(items): raise Fault("R004", f"Index {i} is outside 0..{len(items) - 1}", n.token)
            return Ref(items, i)
        if n.kind == "enum_borrow":
            source = self.expr(n.children[0])
            if "layouts" in n.attrs:
                # An arm of several variants: the name is a field, or the payload, of the one that is there.
                fields = dict(n.attrs["layouts"])
                if source.tag not in fields: raise Fault("R006","Invalid enum payload access",n.token)
                return EnumPayloadRef(source) if fields[source.tag] is None else Ref(source.value, fields[source.tag])
            if source.tag not in n.attrs.get("tags", (n.attrs["tag"],)): raise Fault("R006","Invalid enum payload access",n.token)
            return EnumPayloadRef(source)
        raise Fault("R003", "Expression is not assignable", n.token)
    def static_values(self, n):
        """The one shared value of a constant; a reader that keeps a part copies it."""
        table = n.attrs["static_table"]
        if table.key is None: return table.values
        def build(value, ty):
            if ty.name == "array": return [build(item, ty.elem) for item in value]
            if ty.name == "slice": return view_of(value)
            if ty.name not in self.checker.records: return value
            fields = self.checker.records[ty.name].children
            if self.checker.records[ty.name].kind == "type":
                return {field.value: build(item, field.attrs["type"]) for field, item in zip(fields, value)}
            tag, payload = value
            return EnumValue(tag, None if payload is None else build(payload, fields[tag - 1].attrs["type"]))
        built = self.__dict__.setdefault("_static_values", {})
        if table.symbol not in built: built[table.symbol] = build(table.values, table.ty)
        return built[table.symbol]
    def place(self, n):
        """The destination of an assignment, as the address the compiled backends take: the value
        computed next may replace the record or array around it."""
        base = n.children[0] if n.kind in {"member", "index"} else None
        if (base is None or base.kind not in {"name", "member", "index"} or base.kind == "name" and base.value == "context"
                or base.attrs["resolved"].name in {"buffer", "slice", "ref"}):
            return self.ref(n)
        parent = self.place(base)
        if n.kind == "member": return InlineRef(parent, n.value)
        i, length = self.expr(n.children[1]), len(parent.get())
        if not 0 <= i < length: raise Fault("R004", f"Index {i} is outside 0..{length - 1}", n.token)
        return InlineRef(parent, i)
    def adopt(self, buffer, element):
        """Give a densely constructed buffer the prefix/capacity model (capacity == length)."""
        if buffer.element_type is None:
            length = len(buffer)
            if buffer.capacity is None: buffer.capacity = length
            buffer.prefix_length = None
            buffer.element_type = self.resolve(element)
            buffer.initialized = length
    def transfer(self, value, owner):
        if isinstance(value, (Buffer, Arena)):
            value.owner = owner
            if owner is not None: owner.add(value)
            if not value.bound: self.add_temporary(value)
        elif isinstance(value, (Result, EnumValue)): self.transfer(value.value, owner)
        elif isinstance(value, dict):
            for v in value.values(): self.transfer(v,owner)
        elif isinstance(value, list):
            for v in value: self.transfer(v,owner)
    def add_temporary(self, value):
        if id(value) not in self.temporaries:
            self.registered += 1
            self.temporaries[id(value)] = (self.registered, value)

    def release_pending(self, mark, resources):
        """End this scope's temporaries since mark, newest first (destruction rules 1 and 7)."""
        if mark == self.registered or not (self.temporaries or self.drop_temporaries):
            return
        pending = []
        while self.drop_temporaries and self.drop_temporaries[-1][2] > mark:
            value, ty, sequence = self.drop_temporaries.pop()
            pending.append((sequence, value, ty))
        pending.extend((sequence, value, None) for sequence, value in self.temporaries.values()
                       if sequence > mark and value.owner is resources and not value.bound)
        # Releasing an aggregate also releases its backing buffers.
        for _, value, ty in sorted(pending, key=lambda held: -held[0]):
            if ty is not None or not value.released: self.release(value, ty)

    def consume(self, value):
        """An operand whose owner is now a binding, a container or a callee is no temporary any more."""
        for index in range(len(self.drop_temporaries) - 1, -1, -1):
            if self.drop_temporaries[index][0] is value:
                del self.drop_temporaries[index]
                return

    def calls_drop(self, ty):
        if self.drop_plans is None: return False
        return self.drop_plans.calls_drop(ty)

    def ends_in_order(self, ty):
        """Whether a binding of type ty is in drop_owners: with a Cleanup impl in the program, every owner."""
        return self.drop_plans is not None and owns(ty, self.checker.records)

    def block(self, body, initial=None, owned_values=(), drop_cells=()):
        self.scopes.append(initial or {})
        self.drop_owners.append(list(drop_cells))
        deferred = []
        resources = ResourceScope()
        self.resource_scopes.append(resources)
        cleanup = False
        exit_mark = self.registered
        try:
            for value in owned_values:
                self.transfer(value,resources)
                self.mark_bound(value, True)
            for n in body:
                if n.kind == "defer":
                    deferred.append((n.children[0], [scope.copy() for scope in self.scopes],
                                     self.capabilities.copy()))
                else: self.stmt(n)
        except Propagate:
            # SPEC "Destruction order" rule 7: pending arguments end before the defers.
            self.release_pending(exit_mark, resources)
            cleanup = True
            raise
        except (Return, Break, Continue):
            cleanup = True
            raise
        else:
            cleanup = True
        finally:
            try:
                # Only language control flow unwinds guest owners. Faults and
                # host aborts abandon them, including when a defer itself traps.
                if cleanup:
                    for expr, scopes, capabilities in reversed(deferred):
                        previous_scopes, previous_capabilities = self.scopes, self.capabilities
                        self.scopes, self.capabilities = scopes, capabilities
                        try:
                            mark = self.registered
                            self.expr(expr)
                            self.release_pending(mark, resources)
                        finally:
                            self.scopes, self.capabilities = previous_scopes, previous_capabilities
                    # Temporaries of a return that left from this block end after its defers (a try ended them before).
                    self.release_pending(exit_mark, resources)
                    # Owners still live here (not moved, not dropped at last use) end now, newest first.
                    for cell, ty in reversed(self.drop_owners[-1]):
                        if cell.get() is not None:
                            value = cell.get(); cell.set(None); self.release(value, ty)
                    for value in reversed(resources):
                        if value.owner is resources: self.release(value)
            finally:
                self.drop_owners.pop()
                self.resource_scopes.pop()
                ended = self.scopes.pop()
                if self.__dict__.get("_raw_allocations"): self.end_raw_allocations(ended)
    def resource_owner(self, value):
        if isinstance(value, (Buffer, Arena)): return value.owner
        if isinstance(value, (Result, EnumValue)): return self.resource_owner(value.value)
        children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        return next((owner for owner in map(self.resource_owner, children) if owner is not None), None)
    def mark_bound(self, value, bound):
        if isinstance(value, (Buffer, Arena)):
            value.bound = bound
            if bound: self.temporaries.pop(id(value), None)
            elif not value.released: self.add_temporary(value)
        elif isinstance(value, (Result, EnumValue)): self.mark_bound(value.value,bound)
        elif isinstance(value, dict):
            for child in value.values(): self.mark_bound(child,bound)
        elif isinstance(value, list):
            for child in value: self.mark_bound(child,bound)

    @staticmethod
    def scrub_region(arena):
        if arena.backing is not None:
            for index in range(arena.used): arena.backing[index] = 0

    def region_data(self, arena, capacity, element, stride):
        return RegionData(arena, capacity, element, stride) if arena.backing is not None else [None] * capacity

    def enlarge(self, buffer, needed):
        """Room for needed elements. A buffer doubles; when that much is refused, the exact need is tried once."""
        capacity = buffer.logical_capacity()
        if needed <= capacity: return True
        wider = min(capacity * 2, (64 * 1024 * 1024) // self.layouts.layout(buffer.element_type, "native64").size)
        return wider > needed and self.resize(buffer, wider) or self.resize(buffer, needed)

    def resize(self, buffer, capacity):
        """Move buffer to storage for capacity elements, or answer False and leave it. It never shrinks."""
        if capacity <= buffer.logical_capacity(): return True
        stride = self.layouts.layout(buffer.element_type, "native64").size
        extra = self.aligned_extra(buffer.element_type)
        if capacity > (64 * 1024 * 1024) // stride or capacity * stride + extra > 64 * 1024 * 1024: return False
        arena = buffer.arena
        charge = 16 + ((capacity * stride + extra + 15) & ~15)
        if arena is not None and (arena.released or charge > arena.budget - arena.used): return False
        if arena is None and not self.heap_fits(capacity * stride + extra): return False
        try:
            slots = self.region_data(arena, capacity, buffer.element_type, stride) if arena is not None and arena.backing is not None else [None] * capacity
            for index in range(buffer.initialized):
                slots[index] = buffer.data[index]
        except MemoryError:
            return False
        live = self.live + (arena is None and not buffer.data)
        if arena is not None:
            arena.used += charge
            if isinstance(slots, RegionData): slots.publish()
        if isinstance(buffer.data, RegionData): buffer.data.clear()
        buffer.data, buffer.capacity = slots, capacity
        if arena is None:
            self.heap_return(buffer)
            self.heap_take(buffer, capacity * stride + extra)
        self.live = live
        return True

    def heap_fits(self, nbytes):
        """Whether a heap block of nbytes fits the --memory-limit live-byte bound."""
        return self.memory_limit is None or (nbytes + 15) & ~15 <= self.memory_limit - self.heap_bytes

    def input_slab(self, length):
        """Replay the slab schedule of a compiled read to the end under --memory-limit.

        Compiled code reads into a 4096-byte first slab and doubles it whenever
        it fills, holding the old slab while it copies, and keeps the last
        slab; this returns that slab's size, or None when a step would pass the
        bound. Without a limit nothing is charged."""
        if self.memory_limit is None: return length
        capacity = used = 0
        while True:
            if used == capacity:
                following = capacity * 2 if capacity else 4096
                if following > 64 * 1024 * 1024: return capacity
                if capacity + following > self.memory_limit - self.heap_bytes: return None
                capacity = following
            count = min(capacity - used, length - used)
            if not count: return capacity
            used += count

    aligned_records = None  # whether a record has an align(N) field, found at the first aligned_extra
    def aligned_extra(self, element):
        """Bytes more that a compiled heap block of element values takes to start
        at an align(N) above 16; arena and --memory-limit charges count them."""
        from crank_lang.frontend.field_alignment import records_align_fields, heap_alignment
        if self.aligned_records is None: self.aligned_records = records_align_fields(self.checker.records)
        return heap_alignment(element, self.checker.records) if self.aligned_records else 0

    def heap_take(self, owner, nbytes):
        owner.heap_charge = (nbytes + 15) & ~15
        self.heap_bytes += owner.heap_charge

    def heap_return(self, owner):
        self.heap_bytes -= owner.heap_charge
        owner.heap_charge = 0

    def call_drop(self, value, ty):
        """Run the type's Cleanup body once, on the value itself, before its fields are released."""
        record = self.checker.records.get(ty.name) if ty is not None else None
        drop = record.attrs.get("drop") if record is not None else None
        if isinstance(drop, str):
            fn = self.checker.functions[drop]
            self.invoke(fn, {fn.attrs["params"][0].value: Cell(value)})

    def release(self, value, ty=None):
        if ty is not None and not owns(ty, self.checker.records):
            return
        if isinstance(value, Arena):
            self.temporaries.pop(id(value), None)
            if not value.released:
                if value.children: raise ValueError("Arena destroyed with live allocations")
                self.scrub_region(value)
                value.released = True
                self.arena_slots[value.slot] = None
                if value.backing is None:
                    self.live -= 1
                    self.heap_return(value)
        elif isinstance(value, Buffer):
            self.temporaries.pop(id(value),None)
            if not value.released:
                value.released = True
                if value.element_type is not None:
                    for index in range(value.initialized):
                        self.release(value.data[index], value.element_type)
                    value.initialized = 0
                if value.arena is not None:
                    if value.arena.released: raise ValueError("Released arena")
                    value.arena.children -= 1
                    self.live -= 1
                elif value.data:
                    self.live -= 1
                    self.heap_return(value)
                value.data.clear()
        elif isinstance(value, EnumValue):
            self.call_drop(value, ty)
            if ty is None: self.release(value.value)
            elif value.tag: self.release(value.value, self.checker.records[ty.name].children[value.tag-1].attrs["type"])
        elif isinstance(value, Result):
            if value.error is None: self.release(value.value, ty.elem if ty is not None else None)
        elif isinstance(value, dict):
            self.call_drop(value, ty)
            if ty is None:
                for child in value.values(): self.release(child)
            else:
                for field in reversed(self.checker.records[ty.name].children):
                    self.release(value[field.value], field.attrs["type"])
        elif isinstance(value, list):
            for child in value: self.release(child, ty.elem if ty is not None else None)

    def stmt(self, n):
        mark = self.registered
        self.execute_statement(n)
        # Exits skip this boundary. block() orders pending owners relative to defers.
        self.release_pending(mark, self.resource_scopes[-1])

    def loop_condition(self, n):
        mark = self.registered
        result = self.expr(n)
        self.release_pending(mark, self.resource_scopes[-1])
        return result

    def execute_statement(self, n):
        self.tick(n)
        if n.kind == "bind":
            child = n.children[0]
            if n.attrs.get("borrow_alias"):
                self.scopes[-1][n.value] = self.ref(child)
                return
            value = self.expr(child)
            self.consume(value)
            value = copy.deepcopy(self.adapt(value, child.attrs["resolved"], n.attrs["resolved"], n))
            self.scopes[-1][n.value] = Cell(value)
            if owns(n.attrs["resolved"], self.checker.records): self.mark_bound(value,True)
            if self.ends_in_order(n.attrs["resolved"]): self.drop_owners[-1].append((self.scopes[-1][n.value], n.attrs["resolved"]))
        elif n.kind == "destructure" and "layouts" in n.children[0].attrs: self.take_shared(n)
        elif n.kind == "destructure":
            child = n.children[0]
            record = self.expr(child)
            self.consume(record)
            record = self.adapt(record, child.attrs["resolved"], n.attrs["resolved"], n)
            # No fallible work from here: every field transfers, then the shell is simply dropped.
            for binding in n.attrs["bindings"]:
                value = record[binding.attrs["field"]]
                if n.attrs["owning"]:
                    self.transfer(value, self.resource_scopes[-1])
                    self.mark_bound(value, True)
                else: value = copy.deepcopy(value)
                self.scopes[-1][binding.value] = Cell(value)
                if self.ends_in_order(binding.attrs["resolved"]):
                    self.drop_owners[-1].append((self.scopes[-1][binding.value], binding.attrs["resolved"]))
        elif n.kind == "drop":
            cell = self.cell(n.value, n)
            # A moved binding holds None: its Cleanup body ran where it was moved to.
            if cell.get() is not None: self.release(cell.get(), n.attrs["type"] if self.calls_drop(n.attrs["type"]) else None)
            cell.set(None)
        elif n.kind == "assign" and n.attrs.get("replaces_owner"):
            incoming = self.snapshot(n.children[1])
            dest = self.ref(n.children[0])
            self.consume(incoming)
            old = dest.get()
            # The new owner joins the scope that owned the old one: it dies with the record.
            owner = self.resource_owner(old) if n.children[0].kind != "name" else self.scope_resources(n.children[0].value)
            if old is not None: self.release(old, n.children[0].attrs["resolved"])
            dest.set(incoming)
            self.mark_bound(incoming, True)
            self.transfer(incoming, owner)
        elif n.kind == "assign":
            dest = self.place(n.children[0]); before = copy.deepcopy(dest.get())
            value = self.expr(n.children[1])
            if n.value != "=": value = self.binary(n.value[:-1], before, value, n)
            dest.set(copy.deepcopy(self.adapt(value, n.children[1].attrs["resolved"], n.children[0].attrs["resolved"], n)))
        elif n.kind == "return":
            value = self.expr(n.children[0]) if n.children else None
            self.consume(value)
            source = n.children[0].attrs["resolved"] if n.children else VOID
            value = copy.deepcopy(self.adapt(value, source, self.return_types[-1], n))
            if n.children and n.children[0].kind == "name" and self.ends_in_order(source): self.cell(n.children[0].value, n).set(None)
            self.transfer(value,self.return_scopes[-1] if self.return_scopes else None)
            self.mark_bound(value,False)
            raise Return(value)
        elif n.kind == "expr": self.expr(n.children[0])
        elif n.kind == "if" and n.attrs.get("latched"):
            # A continue of this range loop still runs the step after its body.
            try: self.block(n.attrs["body"])
            except Continue as e:
                if not e.targets(n): raise
        elif n.kind == "if": self.block(n.attrs["body"] if self.expr(n.children[0]) else n.attrs["else"])
        elif n.kind == "while":
            while self.loop_condition(n.children[0]):
                self.tick(n)
                try: self.block(n.attrs["body"])
                except Continue as e:
                    if e.targets(n): continue
                    raise
                except Break as e:
                    if e.targets(n): break
                    raise
        elif n.kind == "for":
            source = n.children[0]
            aliases = n.attrs["mutable"] or n.attrs.get("borrow_alias")
            if source.kind == "static_table" and not aliases:
                # Scalar elements of the shared tuple need no copy.
                items = self.static_values(source)
            else:
                items = self.expr(source)
                if not aliases and not isinstance(items,(Buffer, Slice)): items=copy.deepcopy(items)
            for i in range(len(items)):
                self.tick(n)
                element = Ref(items, i) if aliases else Cell(copy.deepcopy(items[i]))
                try: self.block(n.attrs["body"], {n.value: element})
                except Continue as e:
                    if e.targets(n): continue
                    raise
                except Break as e:
                    if e.targets(n): break
                    raise
        elif n.kind == "unsafe":
            self.block(n.attrs["body"])
        elif n.kind == "with":
            self.capabilities.append((n.value, copy.deepcopy(self.expr(n.children[0]))))
            try: self.block(n.attrs["body"])
            finally: self.capabilities.pop()
        elif n.kind == "break": raise Break(n.value)
        elif n.kind == "continue": raise Continue(n.value)
    def take_shared(self, n):
        """Bind the fields of the variant that is there, end its ignored owners and empty the enum."""
        take = n.children[0]
        source = self.expr(take.children[0])
        layout = next((layout for layout in take.attrs["layouts"] if layout[0] == source.tag), None)
        if layout is None: raise Fault("R006", "Invalid enum payload access", take.token)
        _, _, fields, dropped = layout
        payload = source.value
        if n.attrs["owning"]: source.tag, source.value = 0, None
        for field, ty, _ in dropped: self.release(payload[field], ty)
        for binding, field in zip(n.attrs["bindings"], fields):
            value, ty = payload if field is None else payload[field], binding.attrs["resolved"]
            if n.attrs["owning"]:
                self.transfer(value, self.resource_scopes[-1])
                self.mark_bound(value, True)
            else: value = copy.deepcopy(value)
            self.scopes[-1][binding.value] = Cell(value)
            if self.ends_in_order(ty): self.drop_owners[-1].append((self.scopes[-1][binding.value], ty))
    def expr(self, n):
        self.tick(n)
        value = self._expr(n)
        ty = n.attrs.get("resolved")
        if self.drop_plans is not None and ty and (
                n.kind in {"call", "record", "array", "variant", "enum_take"}
                or n.kind == "prefix" and n.value in {"move", "try"} or n.kind == "binary" and n.value == "catch") \
                and self.calls_drop(ty):
            # A Cleanup value in flight ends with its statement unless consume() says who took it.
            self.registered += 1
            self.drop_temporaries.append((value, ty, self.registered))
        # Do not copy borrowed aggregates while traversing paths.
        if ty and self.resolve(ty).name in NUMBERS: return self.coerce(value, ty, n)
        return value
    def snapshot(self, n):
        """Capture a value operand before evaluating later operands with effects.

        Places and borrowed backing retain identity; plain aggregate values copy.
        Slice.__deepcopy__ preserves the view, and owners remain transfer-tracked.
        """
        value = self.expr(n)
        ty = self.resolve(n.attrs.get("resolved"))
        return value if ty and owns(ty, self.checker.records) else copy.deepcopy(value)
    def _expr(self, n):
        k = n.kind
        if k == "deref" or k == "enum_borrow": return self.ref(n).get()
        if k == "prefix" and n.value == "ref":
            return (MutReference if n.attrs.get("mut_place") else ReadonlyReference)(self.borrow_place(n.children[0]))
        if k == "literal": return n.value
        if k == "function_ref": return FunctionValue(n.value)
        if k == "static_table":
            values = self.static_values(n)
            return list(values) if n.attrs["static_table"].key is None else copy.deepcopy(values)
        if k == "name":
            if n.value == "context": return self.capabilities[-1][1]
            return self.cell(n.value, n).get()
        if k == "array":
            # A filled array evaluates its one value for each element, as if it were written out.
            children = n.children * n.attrs["type"].size if n.attrs.get("filled") else n.children
            values = [self.snapshot(c) for c in children]
            for value in values: self.consume(value)
            return [self.adapt(value, c.attrs["resolved"], n.attrs["type"].elem, c) for value, c in zip(values, children)]
        if k == "variant":
            declaration = self.checker.records[n.attrs["type"].name]
            payload_type = declaration.children[n.attrs["tag"]-1].attrs["type"]
            payload = self.expr(n.children[0]) if n.children else None
            self.consume(payload)
            if n.children: payload = copy.deepcopy(self.adapt(payload,n.children[0].attrs["resolved"],payload_type,n))
            return EnumValue(n.attrs["tag"],payload)
        if k in {"enum_is","enum_take"}:
            source = self.expr(n.children[0])
            if type(source) is Result:
                # A result held by catch |e| (error_handlers).
                if k == "enum_is": return source.error is not None
                if n.attrs["tag"] == "error": return copy.deepcopy(source.error)
                if owns(n.children[0].attrs["resolved"], self.checker.records):
                    self.ref(n.children[0]).set(None); self.mark_bound(source, False)
                    return source.value
                return copy.deepcopy(source.value)
            if k == "enum_is": return source.tag == n.attrs["tag"]
            if source.tag not in n.attrs.get("tags", (n.attrs["tag"],)): raise Fault("R006","Invalid enum payload access",n.token)
            value = copy.deepcopy(source.value)
            if owns(n.children[0].attrs["resolved"],self.checker.records): source.tag=0; source.value=None
            self.transfer(value,self.resource_scopes[-1]); self.mark_bound(value,False)
            return value
        if k == "record":
            types = {f.value: f.attrs["type"] for f in self.checker.records[n.attrs["resolved"].name].children}
            operands, fields = [], {}
            for name, v in n.attrs["fields"].items():
                operands.append(self.expr(v))
                fields[name] = copy.deepcopy(self.adapt(operands[-1], v.attrs["resolved"], types[name], v))
            for value in operands: self.consume(value)
            return fields
        if k == "member":
            obj = self.expr(n.children[0])
            if n.value == "len" and isinstance(obj, (list, str, Buffer, Slice)): return len(obj.encode("utf-8")) if isinstance(obj,str) else len(obj)
            return obj[n.value]
        if k == "slice":
            source = self.expr(n.children[0])
            start = self.expr(n.children[1]); end = len(source) if n.attrs.get("base_first") else self.expr(n.children[2])
            if not 0 <= start <= end <= len(source): raise Fault("R004", "Range is outside its backing storage", n.token)
            return view_of(source, start, end)
        if k == "index": return self.ref(n).get()
        if k == "cast":
            attrs = n.attrs
            if "raw_address" in attrs or "raw_read" in attrs:
                if "raw_source" in attrs: return self.raw_source(n)
                if "raw_offset" in attrs: return self.raw_offset(n)
                if "raw_read" in attrs: return self.raw_read(n)
            return self.coerce(self.expr(n.children[0]), attrs["type"], n)
        if k == "prefix":
            if n.value == "move":
                cell=self.ref(n.children[0]); value=cell.get()
                if not owns(n.children[0].attrs["resolved"], self.checker.records):
                    return copy.deepcopy(value)  # plain data is copied; the source stays live
                cell.set(None)
                # The value now belongs to the statement that moves it, which can be in an inner block.
                self.transfer(value, self.resource_scopes[-1])
                self.mark_bound(value,False)
                return value
            if n.value == "-" and n.children[0].kind == "literal":
                return -n.children[0].value
            v = self.expr(n.children[0])
            if n.value == "try":
                self.consume(v)
                if v.error is not None:
                    if len(n.children) > 1:  # a try of a test
                        from crank_lang.frontend.error_handlers import Node, report_call
                        self.expr(report_call(n, Node("literal", n.token, v.error, attrs=n.children[1].children[1].attrs)))
                    if "error_code" in n.attrs: v = Result(None, EnumValue(n.attrs["error_code"]))
                    elif "error_runs" in n.attrs:
                        from crank_lang.frontend.error_handlers import mapped_code
                        v = Result(None, EnumValue(mapped_code(n.attrs["error_runs"], v.error.tag), v.error.value))
                    raise Propagate(v)
                return v.value
            if n.value == "-": return -v
            if n.value == "!": return not v
        if k == "binary":
            if n.value == "!=" and "raw_read" in n.attrs: return bool(self.raw_read(n))
            a = self.expr(n.children[0])
            if n.value == "catch":
                right = n.children[1]
                self.consume(a)
                if a.error is None: return a.value
                mark = self.registered
                value = self.expr(right)
                self.consume(value)
                # The fallback's result escapes the operand, unlike its other temporaries.
                owning = owns(self.resolve(n.attrs["resolved"]), self.checker.records)
                if owning: self.mark_bound(value, True)
                self.release_pending(mark, self.resource_scopes[-1])
                if owning: self.mark_bound(value, False)
                return self.adapt(value, right.attrs["resolved"], n.attrs["resolved"], n)
            if n.value in {"and", "or"}:
                if a == (n.value == "or"): return a
                # Temporaries of an operand that may not run end with it.
                mark = self.registered
                value = self.expr(n.children[1])
                self.release_pending(mark, self.resource_scopes[-1])
                return value
            if not owns(self.resolve(n.children[0].attrs["resolved"]), self.checker.records):
                a = copy.deepcopy(a)
            right = n.children[1]
            b = self.expr(right)
            if n.value in {"==", "!="}:
                same = self.equal_values(a, n.children[0].attrs["resolved"], b, right.attrs["resolved"], n)
                return same if n.value == "==" else not same
            if n.value == "+" and id(n) in self.count_sums:
                # Wraps like the compiled backends; unreachable below 2^63 calls.
                return wrap(a + b, self.resolve(n.attrs["resolved"]).name)
            return self.binary(n.value, a, b, n)
        if k == "simd": return self.simd(n)
        if k == "call":
            if "raw_write" in n.attrs: return self.raw_write(n)
            return self.call(n)
        raise Fault("R099", f"Unsupported runtime expression {k}", n.token)
    # Raw pointer allocation model (docs/design/unsafe-model-design.md sections 5.3 and 7).
    # The checker lowers every base:ptr operation to address-word arithmetic
    # that the compiled backends run; the attributes it leaves let the
    # interpreter give each address its allocation and trap R030-R032.
    @property
    def raw_allocations(self):
        return self.__dict__.setdefault("_raw_allocations", [])
    def raw_trap(self, code, n):
        raise Fault(code, RAW_ACCESS_TRAPS[code], n.token)
    def raw_root(self, place):
        while place.kind in {"member", "index"}:
            place = place.children[0]
            # An indexed view does not own the storage behind its descriptor.
            if place.attrs["resolved"].name == "slice": return None
        if place.kind != "name" or place.value == "context": return None
        cell = self.cell(place.value, place)
        while isinstance(cell, ReadonlyReference): cell = cell.place
        # Only owned storage ends with its scope; a by-reference parameter
        # aliases its caller's storage, which outlives the callee.
        if type(cell) is Ref: return cell.root
        return cell if type(cell) is Cell else None
    def borrow_place(self, arg):
        place = self.ref(arg)
        # A field or element passed by reference may first be addressed
        # inside the callee. Keep its caller's owner across further reborrows.
        if type(place) is Ref and arg.kind in {"member", "index"}:
            place.root = self.raw_root(arg)
        return place
    def raw_source(self, n):
        place_node = n.children[0]
        place = self.ref(place_node)
        while isinstance(place, ReadonlyReference): place = place.place
        size = n.attrs["raw_element_size"]
        if n.attrs["raw_aggregate"]:
            storage = place.get()
            places, key = [Ref(storage, i) for i in range(len(storage))], ("elements", id(storage))
        else:
            storage = place
            places = [place]
            key = ("place", id(place.container), place.key) if type(place) is Ref else ("place", id(place))
        memo = self.__dict__.setdefault("_raw_by_storage", {})
        found = memo.get(key)
        if found is not None and found[0].live:
            base = found[0].base
        else:
            allocations = self.raw_allocations
            base = allocations[-1].end + RAW_ALLOCATION_GAP if allocations else RAW_FIRST_ADDRESS
            base += -base % max(16, self.raw_field_alignment(place_node))
            root = self.raw_root(place_node)
            backing = None
            if isinstance(storage, Slice):
                # The slice descriptor can die before the backing array.
                root, backing = None, storage.storage
            elif type(place) is Ref:
                backing, _ = self.raw_element_position(place)
            if isinstance(backing, (dict, list)):
                backing = self.raw_projection_backing(backing)
            if isinstance(backing, Buffer): root = None
            allocation = RawAllocation(base, size, places, root,
                                       align=n.attrs.get("raw_element_align", size), backing=backing,
                                       slab=backing.data if isinstance(backing, Buffer) else None)
            allocations.append(allocation)
            memo[key] = (allocation, storage)  # storage keeps the id stable
        # A3: new derivations through a live loan do not grant rights to
        # an older pointer with identical bits. Each new loan frame gets a
        # greater generation, including siblings at the same stack depth.
        return RawAddress(base, self._raw_generation, n.attrs["raw_source"] == "of_mut")
    def raw_projection_backing(self, container):
        # A reborrow can name only the innermost dict or list. Growth moves
        # those objects into a fresh slab without changing their Python ids.
        # Resolve the current slab once, when a raw allocation is created.
        for scope in reversed(self.resource_scopes):
            for buffer in scope:
                if not isinstance(buffer, Buffer) or buffer.owner is not scope or buffer.released: continue
                if buffer.prefix_length is not None: continue
                if buffer.element_type is not None and buffer.element_type.name in NUMBERS | {"bool"}: continue
                if any(self.raw_contains_container(item, container) for item in buffer):
                    return buffer
        return container
    def raw_field_alignment(self, place):
        """align(N) of the record field a place names: the compiled backends place it at a multiple of N."""
        if place.kind != "member": return 1
        ty = place.children[0].attrs.get("resolved")
        while ty is not None and ty.name == "ref": ty = ty.elem
        record = self.checker.records.get(ty.name) if ty is not None else None
        if record is None or record.kind != "type": return 1
        field = next((f for f in record.children if f.value == place.value), None)
        return field.attrs.get("align", 1) if field is not None else 1
    def end_raw_allocations(self, ended):
        cells = {id(cell) for cell in ended.values()}
        for allocation in self.raw_allocations:
            if not allocation.live: continue
            if allocation.root is not None:
                allocation.ended = id(allocation.root) in cells
            elif isinstance(allocation.backing, (list, dict)):
                # For projections through a view the owning cell can belong to
                # an outer call. Follow inline storage only, never other views.
                allocation.ended = any(type(cell) is Cell and self.raw_contains_container(cell.get(), allocation.backing)
                                       for cell in ended.values())
    def raw_find(self, address, one_past=False):
        for allocation in self.raw_allocations:
            if allocation.base <= address < allocation.end or (one_past and address == allocation.end):
                return allocation
        return None
    @staticmethod
    def raw_element_position(place):
        storage, index = place.container, place.key
        if isinstance(storage, Slice):
            index += storage.start
            storage = storage.storage
        return storage, index
    @staticmethod
    def raw_contains_container(value, container, buffer=None):
        """Whether inline storage contains the accessed container or its buffer owner."""
        if value is container or (buffer is not None and value is buffer): return True
        if isinstance(value, dict):
            children = value.values()
        elif isinstance(value, list):
            children = value
        else:
            return False
        return any(Interpreter.raw_contains_container(child, container, buffer) for child in children)
    @staticmethod
    def raw_overlaps(loan, place, buffer):
        # Explicit ref arguments and borrowed results wrap the underlying
        # place. Compare storage identities, never wrapper or scalar values.
        while isinstance(loan, ReadonlyReference): loan = loan.place
        while isinstance(place, ReadonlyReference): place = place.place
        if loan is place: return True
        if type(place) is not Ref: return False
        storage, index = Interpreter.raw_element_position(place)
        if isinstance(loan, Slice):
            # Compare absolute element positions even when the pointer was
            # derived from another slice descriptor of the same backing.
            if storage is loan.storage:
                return loan.start <= index < loan.start + loan.length
            return any(Interpreter.raw_contains_container(element, storage, buffer) for element in loan)
        if type(loan) is Ref:
            loan_storage, loan_index = Interpreter.raw_element_position(loan)
            if storage is loan_storage and index == loan_index: return True
        # An element of a lent array or field of a lent record, at any inline depth.
        return Interpreter.raw_contains_container(loan.get(), storage, buffer)
    def raw_check_loans(self, address, place, allocation, write, n):
        """R035: raw access to storage a live checked loan holds (A1, A2).

        A loan is a slice, mut or ref parameter of a running call. Pointers derived
        inside that call reach the storage through the loan and do not
        conflict; older pointers do, for any access under a mut loan and for
        writes under a read-only one.
        """
        # A loan of an entire buffer covers fields of its elements. Compare
        # the known owner without scanning the slab or widening a slice loan.
        buffer = allocation.backing if isinstance(allocation.backing, Buffer) else None
        for held, generation in self._raw_loans:
            through = isinstance(address, RawAddress) and address.generation >= generation
            for loan, mutable in held:
                if not write and (not mutable or through): continue
                if write and mutable and through and address.writable: continue
                if self.raw_overlaps(loan, place, buffer): self.raw_trap("R035", n)
    def raw_place(self, address, n, write=False):
        if address == 0: self.raw_trap("R030", n)
        allocation = self.raw_find(address)
        if allocation is None:
            self.raw_trap("R031" if self.raw_find(address, one_past=True) else "R030", n)
        if not allocation.live: self.raw_trap("R032", n)
        # The base is 16-byte aligned, so the address alone decides alignment
        # (R033); an aligned address inside an element is still outside every
        # place the allocation holds (R031).
        if address % allocation.align: self.raw_trap("R033", n)
        index, between = divmod(address - allocation.base, allocation.size)
        if between: self.raw_trap("R031", n)
        place = allocation.places[index]
        # A fixed region lends its backing to the arena until the arena is destroyed (A1).
        if type(place) is Ref:
            # A pointer derived from a subslice still addresses the original array.
            storage, _ = self.raw_element_position(place)
            if any(arena is not None and arena.backing is storage for arena in self.arena_slots):
                self.raw_trap("R035", n)
        # A3 applies even after the call that derived a shared pointer returns.
        if write and isinstance(address, RawAddress) and not address.writable:
            self.raw_trap("R035", n)
        if self.__dict__.get("_raw_loans"): self.raw_check_loans(address, place, allocation, write, n)
        return place
    def raw_read(self, n):
        # cast(T)[1 / address] or (1 / address) != 0 for bool
        address = self.expr(n.children[0].children[1])
        value = self.raw_place(address, n).get()
        # A place that was never given a value is unwritten memory (I1).
        if value is None: self.raw_trap("R034", n)
        return value
    def raw_write(self, n):
        # assert((value or true) and (1 / address == 0)): strict left to
        # right, so the pointer, then the value, then the access check.
        evaluated, checked = n.children[1].children
        value_node = evaluated.children[0]
        if "raw_value" in value_node.attrs: value_node = value_node.children[0]
        address = self.expr(checked.children[0].children[1])
        value = self.expr(value_node)
        self.raw_place(address, n, write=True).set(value)
        return None
    def raw_offset(self, n):
        # cast(P)[address + 0 / (1 >> count)]
        address_node, moved = n.children[0].children
        count = self.expr(moved.children[1].children[1].children[0])
        address = self.expr(address_node)
        size = n.attrs["raw_offset"]
        if address == 0 or not size:
            if count: self.raw_trap("R031", n)
            return address
        allocation = self.raw_find(address, one_past=True)
        if allocation is None: self.raw_trap("R030", n)
        if not allocation.live: self.raw_trap("R032", n)
        moved_to = address + count * size
        if not allocation.base <= moved_to <= allocation.end: self.raw_trap("R031", n)
        if isinstance(address, RawAddress):
            return RawAddress(moved_to, address.generation, address.writable)
        return moved_to
    def binary(self, op, a, b, n):
        if op in {"/", "%"} and b == 0:
            if "raw_access_trap" in n.attrs:
                raise Fault(n.attrs["raw_access_trap"], RAW_ACCESS_TRAPS[n.attrs["raw_access_trap"]], n.token)
            if type(a) is float or type(b) is float:
                # IEEE 754: Python raises instead of giving an infinity or NaN.
                if a != a or a == 0: return math.nan
                return math.copysign(math.inf, a) * math.copysign(1.0, b)
            raise Fault("R005", "Division by zero", n.token)
        if op in {"<<", ">>"}:
            ty = self.resolve(n.children[0].attrs["resolved"])
            bits = INTEGER_TYPES[ty.name].bits
            if not 0 <= b < bits:
                if "raw_access_trap" in n.attrs:
                    raise Fault(n.attrs["raw_access_trap"], RAW_ACCESS_TRAPS[n.attrs["raw_access_trap"]], n.token)
                raise Fault("R007", f"Shift amount must be in 0..{bits - 1}", n.token)
        if op == "+": return a + b
        if op == "-": return a - b
        if op == "*": return a * b
        if op == "/":
            if isinstance(a, int) and isinstance(b, int): return (abs(a) // abs(b)) * (-1 if (a < 0) != (b < 0) else 1)
            return a / b
        if op == "%": return a - self.binary("/", a, b, n) * b
        if op == "==": return a == b
        if op == "!=": return a != b
        if op == "<": return a < b
        if op == "<=": return a <= b
        if op == ">": return a > b
        if op == ">=": return a >= b
        if op == "&": return a & b
        if op == "|": return a | b
        if op == "^": return a ^ b
        if op == "<<": return a << b
        if op == ">>": return a >> b
        raise Fault("R099", f"Unknown operator {op}", n.token)
    def extend_byte_builder(self, destination, additional, source=None):
        limit = 64 * 1024 * 1024
        length = len(destination)
        if additional > limit - length:
            return Result(error="allocation failed")
        needed = length + additional
        capacity = len(destination.data)
        if needed <= capacity and (source is None or not additional):
            return Result()
        if needed <= capacity:
            targets = (capacity,)
        else:
            geometric = max(8, needed) if capacity == 0 else needed
            if 0 < capacity <= limit // 2:
                geometric = max(capacity * 2, needed)
            targets = (geometric, needed) if geometric != needed else (needed,)
        for target in targets:
            try:
                result = Result()
                slab = destination.data
                live = self.live
                arena = destination.arena
                charge = 16 + ((target + 15) & ~15)
                if target != capacity and arena is not None:
                    if arena.released: raise ValueError("Released arena")
                    if charge > arena.budget - arena.used: continue
                if target != capacity and arena is None and not self.heap_fits(target): continue
                if target != capacity:
                    slab = self.region_data(arena, target, Ty("u8"), 1) if arena is not None and arena.backing is not None else bytearray(target)
                    if length:
                        if isinstance(slab, RegionData):
                            for index in range(length): slab[index] = destination.data[index]
                        else: memoryview(slab)[:length] = memoryview(destination.data)[:length]
                    live += arena is None and capacity == 0
                # With spare capacity, only the unpublished tail changes.
                if source is not None:
                    for index, value in enumerate(source, length):
                        slab[index] = value
            except MemoryError:
                continue
            if target != capacity and arena is not None:
                arena.used += charge
                if isinstance(slab, RegionData): slab.publish()
            if target != capacity and isinstance(destination.data, RegionData): destination.data.clear()
            if target != capacity and arena is None:
                self.heap_return(destination)
                self.heap_take(destination, target)
            destination.data = slab
            self.live = live
            if source is not None:
                destination.prefix_length = needed
            return result
        return Result(error="allocation failed")

    def allocate_from(self, authority, element, capacity, *, byte_builder=False):
        arena = authority if isinstance(authority, Arena) else None
        if arena is not None and arena.released: raise ValueError('Released arena authority')
        stride = self.layouts.layout(element, 'native64').size
        extra = 0 if byte_builder else self.aligned_extra(element)
        if capacity > (64 * 1024 * 1024 - extra) // stride: return Result(error='allocation failed')
        charge = 16 + ((capacity * stride + extra + 15) & ~15)
        if arena is not None and charge > arena.budget - arena.used: return Result(error='allocation failed')
        if arena is None and capacity and not self.heap_fits(capacity * stride + extra): return Result(error='allocation failed')
        try:
            if arena is not None:
                data = bytearray(capacity) if byte_builder and arena.backing is None else self.region_data(arena, capacity, element, stride)
            else: data = bytearray(capacity) if byte_builder else [None] * capacity
            owner = Buffer(data, arena=arena, prefix_length=0) if byte_builder else Buffer(data, arena=arena, element_type=element)
            result = Result(owner)
        except MemoryError: return Result(error='allocation failed')
        if arena is not None:
            arena.used += charge
            if isinstance(data, RegionData): data.publish()
            arena.children += 1
            self.live += 1
        elif capacity:
            self.live += 1
            self.heap_take(owner, capacity * stride + extra)
        self.transfer(owner, self.resource_scopes[-1])
        return result

    def read_all(self, name, args):
        """The rest of stdin or of an open file in the caller's allocator, or one of two texts."""
        import os
        limit = 64*1024*1024; chunks = []; total = 0
        if name == "allocator_read_file":
            handle = self.expr(args[1])
            reader = lambda count: os.read(handle, count)
        else: reader = self.input_reader
        if reader is None: return Result(error="input read failed")
        # An arena takes what its free tail holds; one byte more tells that the input goes on.
        authority = self.ref(args[0].children[0]).get()
        if isinstance(authority, Arena): limit = min(limit, max(0, (authority.budget - authority.used & ~15) - 16))
        try:
            while total <= limit:
                chunk = reader(limit + 1 - total)
                if not chunk: break
                chunks.append(chunk); total += len(chunk)
                if name == "allocator_read_stdin": break  # one call reads to the end
        except OSError: return Result(error="input read failed")
        if total > limit: return Result(error="allocation failed")
        if isinstance(authority, Arena): return self.read_into(args[0], b"".join(chunks))
        slab = self.input_slab(total)
        if slab is None: return Result(error="allocation failed")
        result = self.read_into(args[0], b"".join(chunks))
        if total and result.error is None:  # the block keeps the last slab
            self.heap_return(result.value)
            self.heap_take(result.value, slab)
        return result

    def read_into(self, target, raw):
        """Host input placed in the caller's allocator as one exact block."""
        authority = self.ref(target.children[0]).get()
        if not isinstance(authority, (Arena, SystemAllocator)): raise ValueError("Invalid allocator authority")
        result = self.allocate_from(authority, Ty("u8"), len(raw))
        if result.error is None:
            for index, byte in enumerate(raw): result.value.data[index] = byte
            result.value.initialized = len(raw)
        return result

    def simd(self, node):
        """Both vector widths use a single lane array in source order."""
        shape = node.attrs["simd_shape"]
        operation = node.value
        first = self.expr(node.children[0])
        if operation == "splat": return {"lanes": [first] * shape.size}
        if operation == "from_array": return {"lanes": list(first)}
        if operation == "extract": return first["lanes"][node.attrs["lane"]]
        # Lanes are immutable scalars. Snapshot the first operand before
        # evaluating a second that may change its source, including upper lanes.
        lanes = list(first["lanes"])
        if operation == "to_array": return lanes
        second = self.expr(node.children[1])
        if operation == "replace":
            lanes[node.attrs["lane"]] = second
            return {"lanes": lanes}
        if operation in {"equal", "not_equal"}:
            # List equality would accept identical NaN objects as equal.
            equal = all(a == b for a, b in zip(lanes, second["lanes"], strict=True))
            return equal if operation == "equal" else not equal
        if operation == "wrapping_add":
            # Translate the lane's range to 0..mask once for the whole vector.
            low, high = INTEGER_RANGES[shape.elem.name]
            mask = high - low
            for i, b in enumerate(second["lanes"]):
                lanes[i] = ((lanes[i] + b - low) & mask) + low
            return {"lanes": lanes}
        raise Fault("R099", f"Unsupported SIMD operation {operation}", node.token)

    def numeric_intrinsic(self, name, values, type_name, n):
        """base:int and base:float operations on Python values."""
        if name == "float.sqrt":
            x = values[0]
            root = math.nan if x < 0 or x != x else math.sqrt(x)
            return struct.unpack("f", struct.pack("f", root))[0] if type_name == "f32" else root
        bits = INTEGER_TYPES[type_name].bits
        mask = (1 << bits) - 1
        raw = values[0] & mask
        low, high = INTEGER_RANGES[type_name]
        if name == "int.add_carry":
            total = values[0] + values[1] + int(values[2])
            return {"value": total & mask, "carry": total > mask}
        if name == "int.mul_wide":
            product = values[0] * values[1]
            return {"low": product & mask, "high": product >> bits}
        if name in {"int.checked_add", "int.checked_sub", "int.checked_mul"}:
            a, b = values
            exact = a + b if name == "int.checked_add" else a - b if name == "int.checked_sub" else a * b
            return Result(exact) if low <= exact <= high else Result(error="integer overflow")
        if name in {"int.saturating_add", "int.saturating_sub", "int.saturating_mul"}:
            a, b = values
            exact = a + b if name == "int.saturating_add" else a - b if name == "int.saturating_sub" else a * b
            return min(max(exact, low), high)
        if name in {"int.floor_div", "int.floor_rem"}:
            a, b = values
            if b == 0: raise Fault("R005", "Division by zero", n.token)
            if name == "int.floor_rem": return a % b
            if not low <= a // b <= high: raise Fault("R002", f"Integer overflow for {type_name}: {a // b}", n.token)
            return a // b
        if name in {"int.count_ones", "int.leading_zeros", "int.trailing_zeros", "int.byte_swap"}:
            if name == "int.byte_swap": result = int.from_bytes(raw.to_bytes(bits // 8, "little"), "big")
            elif name == "int.count_ones": result = raw.bit_count()
            elif name == "int.leading_zeros": result = bits - raw.bit_length()
            else: result = bits if raw == 0 else (raw & -raw).bit_length() - 1
        else:
            b = values[1]
            if name in {"int.rotate_left", "int.rotate_right"}:
                if not 0 <= b < bits: raise Fault("R007", f"Rotate count {b} is outside 0..{bits - 1}", n.token)
                count = b if name == "int.rotate_left" else (bits - b) % bits
                result = ((raw << count) | (raw >> (bits - count))) & mask
            elif name == "int.wrapping_shift_left":
                if not 0 <= b < bits: raise Fault("R007", f"Shift amount must be in 0..{bits - 1}", n.token)
                result = (raw << b) & mask
            else:
                a = values[0]
                result = (a + b if name == "int.wrapping_add" else a - b if name == "int.wrapping_sub" else a * b) & mask
        if result > high: result -= 1 << bits
        return result

    def call(self, n):
        result = self.dispatch_call(n)
        if isinstance(result, Result) and isinstance(result.error, str):
            return Result(None, EnumValue(failure_code(self.checker.records, n.attrs["resolved"], result.error)))
        return result
    def dispatch_call(self, n):
        if n.attrs.get("indirect"):
            fn = self.checker.functions[self.expr(n.children[0]).name]
            bindings = {}
            for p, arg in zip(fn.attrs["params"], n.children[1:]):
                # Copy records before later arguments run, preserving the
                # identity of any erased environment pointer.
                ty = p.attrs["type"]
                value = self.snapshot(arg) if ty.name in self.checker.records else self.expr(arg)
                bindings[p.value] = Cell(self.adapt(value, arg.attrs["resolved"], ty, arg))
            return self.invoke(fn, bindings)
        name, args = self.checker.call_parts(n)
        if name == "host_stream_write_cancel":
            import sys
            handle, data = self.expr(args[0]), bytes(self.expr(args[1]))
            try:
                if handle == 1 and self.byte_writer is not None:
                    if self.timed_output is not None:
                        token = self.expr(args[2])
                        if token >= 5 and token & 1:
                            return self.timed_output(data, token // 2 - 2, self.monotonic_ns)
                    self.byte_writer(data)
                elif handle == 2:
                    sys.stderr.buffer.write(data)
                    sys.stderr.buffer.flush()
                else:
                    return -1
            except OSError:
                return -1
            return 0
        if name in {"host_file_write", "host_file_write_cancel"}:
            from crank_lang.interpreter import os_dirs
            handle, data = self.expr(args[0]), bytes(self.expr(args[1]))
            cancel = self.expr(args[2]) if name == "host_file_write_cancel" else 0
            # task.check has already handled explicit cancellation. Only
            # a live monotonic deadline changes between write attempts.
            if cancel >= 5 and cancel & 1:
                deadline = cancel // 2 - 2
                return os_dirs.write(handle, data, expired=lambda: self.monotonic_ns() >= deadline)
            return os_dirs.write(handle, data)
        if name == "system_allocator": return SystemAllocator()
        if name == "allocator_of": return self.ref(args[0].children[0]).get().arena or SystemAllocator()
        if name in {"allocator_reserve", "allocator_slab_reserve", "allocator_byte_builder_with_capacity"}:
            authority = self.ref(args[0].children[0]).get()
            if not isinstance(authority, (Arena, SystemAllocator)): raise ValueError("Invalid allocator authority")
            byte_builder = name == "allocator_byte_builder_with_capacity"
            element = Ty("u8") if byte_builder else self.resolve(n.attrs["resolved"].elem.elem)
            capacity = self.expr(args[1] if byte_builder else args[2])
            return self.allocate_from(authority, element, capacity, byte_builder=byte_builder)
        if name in {"allocator_buffer", "allocator_buffer_fill", "allocator_clone"}:
            authority = self.ref(args[0].children[0]).get()
            if not isinstance(authority, (Arena, SystemAllocator)): raise ValueError("Invalid allocator authority")
            element = self.resolve(n.attrs["resolved"].elem.elem)
            if name == "allocator_clone":
                original = self.expr(args[1])
                length = len(original)
            elif name == "allocator_buffer": length, seed = self.expr(args[2]), self.coerce(0, element, n)
            else: length, seed = self.expr(args[1]), self.expr(args[2])
            result = self.allocate_from(authority, element, length)
            if result.error is None:
                for index in range(length):
                    result.value.data[index] = copy.deepcopy(original[index] if name == "allocator_clone" else seed)
                result.value.initialized = length
            return result
        if name == "view": return view_of(self.expr(args[0]))
        if name in {"allocator_read_stdin", "allocator_read_file"}:
            result = self.read_all(name, args)
            if result.error is not None:
                return Result(error=self.expr(args[-2 if result.error == "input read failed" else -1]))
            return result
        if name in {"os.args", "os.env"}:
            if name == "os.args":
                raw = b"".join(bytes(arg) + b"\0" for arg in self.program_args)
            else:
                key = self.expr(args[1])
                raw = self.environment.get(key.encode("utf-8") if isinstance(key, str) else bytes(key))
                if raw is None: return Result(error="environment variable not set")
            if len(raw) > 64*1024*1024: return Result(error="allocation failed")
            return self.read_into(args[0], raw)
        if name == "write_stdout":
            import sys
            data=self.expr(args[0])
            if self.byte_writer is None: return Result(error="output write failed")
            try: self.byte_writer(bytes(data))
            except OSError: return Result(error="output write failed")
            return Result()
        if name == "arena_from_address":
            # Evaluate both operands even though the interpreter cannot use a raw address.
            for arg in args:
                self.expr(arg)
            return Result(error="allocation failed")
        if name in {"host_process_read", "host_process_close"}:
            # The captured output of a child is an open file: read and closed as one (os_process.py).
            name = {"host_process_read": "host_file_read", "host_process_close": "host_file_close"}[name]
        if name == "host_process_pipeline":
            from crank_lang.interpreter import os_process
            first, second, data = (bytes(self.expr(arg)) for arg in args[:3])
            return os_process.pipeline(first, second, data, self.expr(args[3].children[0]))
        if name == "host_process_inherit":
            from crank_lang.interpreter import os_process
            return os_process.inherit(bytes(self.expr(args[0])))
        if name in {"host_process_start", "host_process_stop", "host_process_wait_any"}:
            from crank_lang.interpreter import os_children
            if self.running_children is None: self.running_children = os_children.Children()
            slots = self.expr(args[-1].children[0])
            if name == "host_process_start": return self.running_children.start(bytes(self.expr(args[0])), slots)
            return self.running_children.stop(slots) if name == "host_process_stop" else self.running_children.wait_any(slots)
        if name == "host_process_run":
            from crank_lang.interpreter import os_process
            return os_process.run(bytes(self.expr(args[0])), self.expr(args[1].children[0]))
        if name == "host_path_open":
            from crank_lang.interpreter import os_dirs
            return os_dirs.open_path(bytes(self.expr(args[0])), self.expr(args[1]) != 0)
        if name in {"host_dir_create", "host_dir_change"}:
            from crank_lang.interpreter import os_dirs
            act = os_dirs.create if name == "host_dir_create" else os_dirs.change
            return act(self.expr(args[0]), bytes(self.expr(args[1])), self.expr(args[2]))
        if name == "host_dir_lock":
            from crank_lang.interpreter import file_locks
            handle = file_locks.open_writer_lock(self.expr(args[0]), bytes(self.expr(args[1])))
            if handle >= 0 and self._entry_locks is not None:
                self._entry_locks.add(handle)
            return handle
        if name == "host_dir_mode":
            from crank_lang.interpreter import os_dirs
            return os_dirs.mode(self.expr(args[0]), bytes(self.expr(args[1])))
        if name == "host_dir_rename":
            from crank_lang.interpreter import os_dirs
            return os_dirs.rename(self.expr(args[0]), bytes(self.expr(args[1])), bytes(self.expr(args[2])))
        if name == "host_file_modified_ns":
            from crank_lang.interpreter import os_dirs
            handle = self.expr(args[0])
            into = self.expr(args[1].children[0])
            if len(into) < 8: return -1
            status, nanos = os_dirs.modified_ns(handle)
            if status == 0:
                for index, byte in enumerate(nanos.to_bytes(8, "little", signed=True)):
                    into[index] = byte
            return status
        if name in {"host_file_size", "host_file_truncate"}:
            from crank_lang.interpreter import os_dirs
            handle = self.expr(args[0])
            try:
                if name == "host_file_size":
                    return os_dirs.file_stat(handle).st_size
                size = self.expr(args[1])
                if size >= 1 << 63: return -1
                os_dirs.truncate(handle, size)
            except (OSError, OverflowError): return -1
            return 0
        if name == "host_file_kind":
            from crank_lang.interpreter import os_dirs
            return os_dirs.kind(self.expr(args[0]))
        if name in {"host_file_sync", "host_file_sync_data", "host_file_writeback"}:
            from crank_lang.interpreter import os_dirs
            handle = self.expr(args[0])
            if name == "host_file_writeback":
                return os_dirs.writeback(handle, self.expr(args[1]), self.expr(args[2]))
            if name == "host_file_sync_data": return os_dirs.sync_data(handle)
            return os_dirs.sync(handle)
        if name in {"host_file_read", "host_file_read_at", "host_file_read_cancel", "host_file_read_at_cancel"}:
            import os
            handle = self.expr(args[0]); into = self.expr(args[1].children[0])
            try:
                if name in {"host_file_read_at", "host_file_read_at_cancel"}:
                    from crank_lang.interpreter import os_dirs
                    position = self.expr(args[2])
                    if name == "host_file_read_at_cancel":
                        raw = os_dirs.read_at(handle, len(into), position,
                                              token=self.expr(args[3]), clock=self.monotonic_ns)
                        if raw is None: return -2
                    else:
                        raw = os_dirs.read_at(handle, len(into), position)
                elif name == "host_file_read_cancel" and len(into):
                    from crank_lang.interpreter import os_dirs
                    raw = os_dirs.read_cancel(handle, len(into), self.expr(args[2]), self.monotonic_ns)
                    if raw is None: return -2
                else:
                    raw = os.read(handle, len(into)) if len(into) else b""
            except (OSError, OverflowError): return -1
            for index, byte in enumerate(raw): into[index] = byte
            return len(raw)
        if name in {"host_dir_open", "host_dir_open_file"}:
            from crank_lang.interpreter import os_dirs
            return os_dirs.open_beneath(self.expr(args[0]), bytes(self.expr(args[1])), name == "host_dir_open")
        if name == "host_dir_list":
            from crank_lang.interpreter import os_dirs
            handle = self.expr(args[0]); into = self.expr(args[1].children[0])
            try: raw = os_dirs.listing(handle)
            except OSError: return -1
            if isinstance(raw, int): return raw
            for index in range(min(len(raw), len(into))): into[index] = raw[index]
            return len(raw)
        if name == "host_random_fill":
            import errno
            into = self.expr(args[0].children[0])
            if len(into) > 65536: return -1
            if not len(into): return 0
            if self.random_bytes is None: return -2
            try: raw = self.random_bytes(len(into))
            except PermissionError: return -5
            except NotImplementedError: return -2
            except OSError as error:
                return -2 if error.errno in (errno.ENOSYS, getattr(errno, "ENOTSUP", errno.ENOSYS)) else -1
            if len(raw) != len(into): return -1
            for index, byte in enumerate(raw): into[index] = byte
            return 0
        if name in HOST_NETWORK_GRANT_INTRINSICS:
            return -1
        # No listener outside a native build: core/listener.crk reads this as ListenerUnavailable.
        if name == "host_net_listen":
            self.expr(args[0])
            return -5
        # Nor a server: core/server.crk asks for the grant first and reads this as NoBackend.
        if name in HOST_NETWORK_SERVE:
            return -5
        if name == "host_net_take":
            if self.network_grant is None or self.network_connection is not None: return -1
            self.network_connection, self.network_grant = self.network_grant, None
            return int(self.network_request)
        if name in {"host_net_close", "host_net_read", "host_net_write", "host_net_read_cancel", "host_net_write_cancel"}:
            if self.network_connection is None: return -1
            reader, writer = self.network_connection
            try:
                if name == "host_net_close":
                    if self.expr(args[0]) != 1: return -1
                    self.network_connection = None
                    try: reader.close()
                    finally: writer.close()
                    return 0
                writing = name in {"host_net_write", "host_net_write_cancel"}
                data = self.expr(args[0] if writing else args[0].children[0])
                cancel = self.expr(args[1]) if name.endswith("_cancel") else 0
                if not len(data): return 0
                payload = bytes(islice(data, 65536)) if writing else min(len(data), 65536)
                # task.check has handled explicit cancellation and expiry.
                # Only a live monotonic token can change during the wait.
                if cancel >= 5 and cancel & 1:
                    from crank_lang.interpreter import _network_wait
                    result = _network_wait.transfer(writer if writing else reader, payload, writing,
                                                    cancel // 2 - 2, self.monotonic_ns)
                    if result is None: return -2
                    if writing: return result
                    raw = result
                elif writing:
                    return writer.write(payload)
                else:
                    raw = reader.read(payload)
                into = data
                for index, byte in enumerate(raw): into[index] = byte
                return len(raw)
            except OSError: return -1
        if name in {"host_stdin_read", "host_stdin_read_cancel"}:
            into = self.expr(args[0].children[0])
            reader = self.stream_reader or self.input_reader
            if reader is None: return -1
            capacity = min(len(into), 1 << 30)
            try:
                if name == "host_stdin_read_cancel" and self.timed_input is not None and capacity:
                    raw = self.timed_input(capacity, self.expr(args[1]), self.monotonic_ns)
                    if raw is None: return -2
                else:
                    raw = reader(capacity) if capacity else b""
            except OSError: return -1
            for index, byte in enumerate(raw): into[index] = byte
            return len(raw)
        if name == "host_file_close":
            import os
            handle = self.expr(args[0])
            if self._entry_locks is not None: self._entry_locks.discard(handle)
            try: os.close(handle)
            except OSError: return -1
            return 0
        if name == "write_stderr":
            import sys
            data=self.expr(args[0])
            try:
                sys.stderr.buffer.write(bytes(data)); sys.stderr.buffer.flush()
            except OSError: return Result(error="output write failed")
            return Result()
        if name in {"arena", "arena_from_slice"}:
            backing = self.ref(args[0].children[0]).get() if name == "arena_from_slice" else None
            budget = len(backing) if backing is not None else self.expr(args[0])
            if not budget: return Result(error="invalid arena size")
            if budget > 64 * 1024 * 1024: return Result(error="allocation failed")
            if backing is None and not self.heap_fits(budget): return Result(error="allocation failed")
            slot = next((i for i in range(8) if self.arena_slots[i] is None), None)
            if slot is None: return Result(error="allocation failed")
            arena = Arena(budget, slot, backing=backing)
            self.arena_slots[slot] = arena
            if backing is None:
                self.live += 1
                self.heap_take(arena, budget)
            self.transfer(arena, self.resource_scopes[-1])
            return Result(arena)
        if name in {"arena_remaining", "arena_reset", "arena_reserve"}:
            arena = self.ref(args[0].children[0]).get()
            if arena.released: raise ValueError("Released arena")
            if name == "arena_remaining": return arena.budget - arena.used
            if name == "arena_reset":
                if arena.children: raise ValueError("Arena reset with live allocations")
                self.scrub_region(arena)
                arena.used = 0
                return None
            element = self.resolve(n.attrs["resolved"].elem.elem)
            capacity = self.expr(args[2])
            stride = self.layouts.layout(element, "native64").size
            extra = self.aligned_extra(element)
            charge = 16 + ((capacity * stride + extra + 15) & ~15)
            if capacity > (64 * 1024 * 1024 - extra) // stride or charge > arena.budget - arena.used:
                return Result(error="allocation failed")
            try: buffer = Buffer(self.region_data(arena, capacity, element, stride), arena=arena, element_type=element)
            except MemoryError: return Result(error="allocation failed")
            arena.used += charge
            if isinstance(buffer.data, RegionData): buffer.data.publish()
            arena.children += 1
            self.live += 1
            self.transfer(buffer, self.resource_scopes[-1])
            return Result(buffer)
        if name == "identity_token":
            if self.identity_counter == (1 << 64) - 1:
                raise Fault("R009", "Identity token space exhausted", n.token)
            self.identity_counter += 1
            return self.identity_counter
        if name == "live_allocations": return self.live
        if name in {"__time_monotonic_ns", "__time_wall_ns", "__time_sleep_ns"}:
            nanos = self.expr(args[0]) if name == "__time_sleep_ns" else None
            try:
                if name == "__time_monotonic_ns": return self.monotonic_ns()
                if name == "__time_wall_ns": return self.wall_ns()
                self.sleep_ns(nanos)
            except (OSError, OverflowError) as error:
                raise Fault("R003", "Host clock operation failed", n.token) from error
            return None
        if name == "byte_builder.with_capacity_in":
            arena = self.ref(args[0].children[0]).get()
            if arena.released: raise ValueError("Released arena")
            capacity = self.expr(args[1])
            if capacity > 64 * 1024 * 1024:
                return Result(error="allocation failed")
            charge = 16 + ((capacity + 15) & ~15)
            if charge > arena.budget - arena.used:
                return Result(error="allocation failed")
            try:
                data = self.region_data(arena, capacity, Ty("u8"), 1) if arena.backing is not None else bytearray(capacity)
                buffer = Buffer(data, arena=arena, prefix_length=0)
            except MemoryError: return Result(error="allocation failed")
            arena.used += charge
            if isinstance(buffer.data, RegionData): buffer.data.publish()
            arena.children += 1
            self.live += 1
            self.transfer(buffer, self.resource_scopes[-1])
            return Result(buffer)
        if name == "byte_builder.with_capacity":
            capacity = self.expr(args[0])
            if capacity > 64 * 1024 * 1024 or not self.heap_fits(capacity):
                return Result(error="allocation failed")
            try:
                result = Result(Buffer(bytearray(capacity), prefix_length=0))
            except MemoryError:
                return Result(error="allocation failed")
            self.transfer(result.value, self.resource_scopes[-1])
            if capacity:
                self.live += 1
                self.heap_take(result.value, capacity)
            return result
        if name in {"byte_builder.reserve", "byte_builder.append_slice", "byte_builder.clear"}:
            destination = self.ref(args[0].children[0]).get()
            if name == "byte_builder.clear":
                destination.prefix_length = 0
                return None
            operand = self.expr(args[1])
            if name == "byte_builder.reserve":
                return self.extend_byte_builder(destination, operand)
            source = view_of(operand)
            return self.extend_byte_builder(destination, len(source), source)
        if name in {"byte_builder.len", "byte_builder.capacity"}:
            source = self.expr(args[0])
            return len(source) if name == "byte_builder.len" else len(source.data)
        if name == "byte_builder.into_bytes":
            source = self.expr(args[0])
            length = len(source)
            if length or source.arena is not None:
                result = Buffer(source.data, arena=source.arena, prefix_length=length, capacity=length,
                                heap_charge=source.heap_charge)
                source.heap_charge = 0
                source.arena = None
                source.data = []
                source.prefix_length = 0
            else:
                result = Buffer([])
            self.release(source)
            self.transfer(result, self.resource_scopes[-1])
            return result
        if name == "closure_env_address":
            return EnvPointer(Ref(self.expr(args[0]).data, 0))
        if name == "closure_env_read":
            if "dyn_table" in n.attrs:
                key = n.attrs["dyn_table"]
                if not hasattr(self, "dyn_tables"):
                    self.dyn_tables = {}
                if key not in self.dyn_tables:
                    # Copies of the view share this immutable table.
                    self.dyn_tables[key] = ReadonlyReference(Cell(self.expr(args[0])))
                return self.dyn_tables[key]
            address = self.expr(args[0])
            # Erased receiver loans may retain, but never acquire, write access.
            if n.attrs.get("mut_place") and isinstance(address, MutReference): return address
            return ReadonlyReference(address.place)
        if name == "buffer.capacity":
            buffer = self.expr(args[0])
            # Legacy constructors reserve exactly their logical length.
            return buffer.logical_capacity() if buffer.element_type is not None else len(buffer)
        if name in {"slab_push", "slab_clear"}:
            destination = self.ref(args[0].children[0]).get()
            if name == "slab_clear":
                destination.initialized = 0
                return None
            item = copy.deepcopy(self.expr(args[1]))
            slot = destination.initialized
            if slot == destination.logical_capacity():
                return Result(error="slab full")
            destination.data[slot] = item
            destination.initialized += 1
            return Result(slot)
        if name in {"buffer.reserve", "slab_reserve"}:
            element = self.resolve(n.attrs["resolved"].elem.elem)
            capacity = self.expr(args[1])
            stride = self.layouts.layout(element, "native64").size
            extra = self.aligned_extra(element) if capacity else 0
            if capacity > (64 * 1024 * 1024 - extra) // stride or not self.heap_fits(capacity * stride + extra):
                return Result(error="allocation failed")
            try:
                result = Buffer([None] * capacity, element_type=element)
            except MemoryError:
                return Result(error="allocation failed")
            if capacity:
                self.live += 1
                self.heap_take(result, capacity * stride + extra)
            self.transfer(result, self.resource_scopes[-1])
            return Result(result)
        if name in BUFFER_MUTATION_INTRINSICS:
            place = args[0].children[0]
            destination = self.ref(place).get()  # place captured once
            element = place.attrs["resolved"].elem
            if name in BUFFER_INDEXED_MUTATION_INTRINSICS:
                index = self.expr(args[1])
                if name == "buffer.replace":
                    incoming = self.snapshot(args[2])
                    self.consume(incoming)
                other = self.expr(args[2]) if name == "buffer.swap" else index
                length = len(destination)
                for position in (index, other):
                    if not 0 <= position < length:
                        raise Fault("R004", f"Index {position} is outside 0..{length - 1}", n.token)
                # Normalize legacy descriptors only after validation. The slot
                # transfers below cannot fail in the guest or call its code.
                self.adopt(destination, element)
                if name == "buffer.swap":
                    destination.data[index], destination.data[other] = destination.data[other], destination.data[index]
                    return None
                old = destination.data[index]
                if name == "buffer.replace":
                    destination.data[index] = incoming
                    self.mark_bound(incoming, True)
                    self.transfer(incoming, None)
                else:
                    last = length - 1
                    if index != last:
                        destination.data[index] = destination.data[last]
                    destination.data[last] = 0 if isinstance(destination.data, bytearray) else None
                    destination.initialized = last
                self.transfer(old, self.resource_scopes[-1])
                self.mark_bound(old, False)
                return old
            self.adopt(destination, element)
        if name == "buffer.push":
            item = self.expr(args[1])
            if n.attrs.get("settled_write"):
                # The item may have replaced the buffer: it goes into the one that is there now.
                destination = self.ref(place).get()
                self.adopt(destination, element)
            self.consume(item)
            if not owns(destination.element_type, self.checker.records): item = copy.deepcopy(item)
            slot = destination.initialized
            if slot == destination.logical_capacity() and not self.enlarge(destination, slot + 1):
                self.release(item, destination.element_type)
                return Result(error="allocation failed")
            destination.data[slot] = item
            self.mark_bound(item, True)
            # The destination prefix now controls its nested buffers' lifetimes.
            self.transfer(item, None)
            destination.initialized += 1
            return Result()
        if name == "buffer.pop":
            if not destination.initialized:
                return Result(error="buffer empty")
            index = destination.initialized - 1
            item = destination.data[index]
            result = Result(item)
            self.transfer(item, self.resource_scopes[-1])
            self.mark_bound(item, False)
            # A bytearray slab cannot hold None; the slot is beyond the prefix either way.
            destination.data[index] = 0 if isinstance(destination.data, bytearray) else None
            destination.initialized = index
            return result
        if name == "buffer.grow":
            return Result() if self.resize(destination, self.expr(args[1])) else Result(error="allocation failed")
        if name == "buffer.append":
            source = view_of(self.expr(args[1]))
            items = list(source) if destination.element_type.name in NUMBERS | {"bool"} else copy.deepcopy(list(source))
            length = destination.initialized
            if not self.enlarge(destination, length + len(items)): return Result(error="allocation failed")
            for index, item in enumerate(items, length):
                destination.data[index] = item
            destination.initialized = length + len(items)
            return Result()
        if name == "buffer.extend":
            count, value = self.expr(args[1]), self.expr(args[2])
            length = destination.initialized
            if not self.enlarge(destination, length + count): return Result(error="allocation failed")
            for index in range(length, length + count):
                destination.data[index] = copy.deepcopy(value)
            destination.initialized = length + count
            return Result()
        if name == "buffer.truncate":
            length = self.expr(args[1])
            if length > destination.initialized:
                raise Fault("R004", f"Length {length} is outside 0..{destination.initialized}", n.token)
            destination.initialized = length
            return None
        if name in {"buffer", "buffer.fill", "clone"}:
            element = self.resolve(n.attrs["resolved"].elem.elem)
            if name == "clone":
                original = self.expr(args[0])
                length = len(original)
            elif name == "buffer.fill":
                length = self.expr(args[0])
                seed = self.expr(args[1])
            else:
                length = self.expr(args[1])
                seed = self.coerce(0, element, n)
            size = self.layouts.layout(element, "native64").size
            extra = self.aligned_extra(element) if length else 0
            if length > (64*1024*1024 - extra)//size or not self.heap_fits(length * size + extra): return Result(error="allocation failed")
            scalar = element.name in NUMBERS or element.name == "bool"
            try:
                if name == "clone":
                    data = list(original) if scalar else copy.deepcopy(list(original))
                elif scalar:
                    data = [seed] * length
                else:
                    seed = copy.deepcopy(seed)
                    data = [copy.deepcopy(seed) for _ in range(length)]
            except MemoryError: return Result(error="allocation failed")
            result=Buffer(data)
            if length:
                self.live+=1
                self.heap_take(result, length * size + extra)
            self.transfer(result,self.resource_scopes[-1])
            return Result(result)
        if name == "bytes_move":
            into = self.expr(args[0].children[0])
            start, end, to = [self.expr(arg) for arg in args[1:]]
            if not (start <= end <= len(into) and to <= len(into) - (end - start)):
                raise Fault("R004", "Range is outside its backing storage", n.token)
            for index, byte in enumerate([into[at] for at in range(start, end)], to): into[index] = byte
            return None
        if name == "bytes_find":
            data, byte, start = [self.expr(arg) for arg in args]
            for at in range(start, len(data)):
                if data[at] == byte: return at
            return len(data)
        if name in {"load_little_endian", "store_little_endian"}:
            data = self.expr(args[0] if name == "load_little_endian" else args[0].children[0])
            at, *value = [self.expr(arg) for arg in args[2:]]
            row = INTEGER_TYPES[self.resolve(n.attrs["resolved"] if name == "load_little_endian" else args[3].attrs["resolved"]).name]
            width = row.bits // 8
            if not 0 <= at <= len(data) - width: raise Fault("R004", f"{width}-byte word is outside its bytes", n.token)
            if not value: return int.from_bytes(bytes(data[at + i] for i in range(width)), "little", signed=row.signed)
            for index, byte in enumerate(value[0].to_bytes(width, "little", signed=row.signed), at): data[index] = byte
            return None
        if name in NUMERIC_INTRINSICS:
            if name == "int.convert":
                value = self.expr(args[1])
                low, high = INTEGER_RANGES[self.resolve(n.attrs["resolved"]).elem.name]
                return Result(value) if low <= value <= high else Result(error="integer overflow")
            if name == "int.truncate":
                row = INTEGER_TYPES[self.resolve(n.attrs["resolved"]).name]
                low = self.expr(args[1]) & ((1 << row.bits) - 1)
                return low - (1 << row.bits) if low > row.high else low
            return self.numeric_intrinsic(name, [self.expr(arg) for arg in args], args[0].attrs["resolved"].name, n)
        if name in {"f64_to_bits", "f32_to_bits"}:
            fmt = "<d" if name == "f64_to_bits" else "<f"
            value = self.expr(args[0])
            if isinstance(value, F32NaN): return value.bits
            return int.from_bytes(struct.pack(fmt, value), "little")
        if name in {"f64_from_bits", "f32_from_bits"}:
            fmt, width = ("<d", 8) if name == "f64_from_bits" else ("<f", 4)
            bits = self.expr(args[0])
            value = struct.unpack(fmt, bits.to_bytes(width, "little"))[0]
            return F32NaN(bits) if width == 4 and value != value else value
        if name in {"print", "assert", "assert_equal", "fail"}:
            values = [self.expr(a) for a in args]
            if name == "print":
                self.output(" ".join(self.format(v,a.attrs["resolved"]) for v,a in zip(values,args)))
                return None
            if name == "assert":
                if not values[0]: raise Fault("R010", "Assertion failed", n.token)
                return None
            if name == "assert_equal":
                if not self.equal_values(values[0], args[0].attrs["resolved"], values[1], args[1].attrs["resolved"], n):
                    raise Fault("R010", f"Assertion failed: {values[0]!r} != {values[1]!r}", n.token)
                return None
            if name == "fail":
                if "error_runs" not in n.attrs: return Result(error=values[0])
                from crank_lang.frontend.error_handlers import mapped_code
                return Result(error=EnumValue(mapped_code(n.attrs["error_runs"], values[0].tag), values[0].value))
        fn = self.checker.functions[name]
        bindings, mapping = {}, {}
        moved = []
        # The first raw pointer can be created inside this call. Record the
        # loan even when no allocation exists yet, while binding each place.
        loans = []
        for p, arg in zip(fn.attrs["params"], args):
            if p.attrs["comptime"]:
                mapping[p.value] = self.resolve(Ty(arg.value)); continue
            if p.attrs["type"].name == "slice":
                # Mutability permits backing-element writes, not replacement of
                # the caller's descriptor or array when this parameter rebinds.
                source = arg.children[0] if p.attrs["mutable"] else arg
                bindings[p.value] = Cell(view_of(self.expr(source)))
                # Snapshot the original range before any descriptor rebind.
                loans.append((bindings[p.value].get(), bool(p.attrs["mutable"])))
            elif p.attrs.get("readonly"):
                synthetic = (arg.kind == "member" and arg.value == "len"
                             and self.resolve(arg.children[0].attrs["resolved"]).name in {"array", "slice", "buffer", "str"})
                bindings[p.value] = self.borrow_place(arg) if arg.kind in {"name", "member", "index", "enum_borrow", "deref"} and not synthetic else Cell(copy.deepcopy(self.expr(arg)))
                loans.append((bindings[p.value], False))
            elif p.attrs["mutable"]:
                bindings[p.value] = self.borrow_place(arg.children[0])
                loans.append((bindings[p.value], True))
            else:
                moved.append(self.expr(arg))
                bindings[p.value] = Cell(copy.deepcopy(self.adapt(moved[-1], arg.attrs["resolved"], p.attrs["type"], arg)))
        if n.attrs.get("settled_write"):
            # A later argument may have replaced the record around a lent field: take the field as it is now.
            for p, arg in zip(fn.attrs["params"], args):
                if p.attrs["mutable"] and p.attrs["type"].name != "slice" and arg.children[0].kind == "member":
                    bindings[p.value] = self.borrow_place(arg.children[0])
            loans = [(bindings[p.value] if p.attrs["type"].name != "slice" else bindings[p.value].get(), bool(p.attrs["mutable"]))
                     for p in fn.attrs["params"] if p.attrs["type"].name == "slice" or p.attrs.get("readonly") or p.attrs["mutable"]]
        # The callee owns its arguments only once every operand succeeded.
        for value in moved: self.consume(value)
        if not loans: return self.invoke(fn, bindings, mapping)
        stack = self.__dict__.setdefault("_raw_loans", [])
        self._raw_generation += 1
        stack.append((loans, self._raw_generation))
        try: return self.invoke(fn, bindings, mapping)
        finally: stack.pop()
    def format(self, value, ty):
        ty=self.resolve(ty)
        if ty.name=="bool": return "true" if value else "false"
        if ty.name in {"f32","f64"}: return shortest_float_text(value, 32 if ty.name=="f32" else 64)
        if ty.name in {"array","slice","buffer"}: return "["+", ".join(self.format(v,ty.elem) for v in value)+"]"
        if ty.name in self.checker.records and self.checker.records[ty.name].kind == "enum":
            declaration = self.checker.records[ty.name]
            variant = declaration.children[value.tag-1]
            payload = "" if variant.attrs["type"] == VOID else "(" + self.format(value.value,variant.attrs["type"]) + ")"
            return shown_name(declaration) + "." + variant.value + payload
        if ty.name in self.checker.records:
            declaration = self.checker.records[ty.name]
            return shown_name(declaration)+" {"+", ".join(f.value+": "+self.format(value[f.value],f.attrs["type"]) for f in declaration.children)+"}"
        return str(value)
    def call_count_sums(self, fn):
        if fn.kind != "fn": return frozenset()
        return call_count_additions(fn, self.checker.functions, self.checker.call_parts, self.resolve)
    def invoke(self, fn, bindings=None, mapping=None):
        if self.depth == CALL_DEPTH:
            raise Fault("R011", f"Call depth exceeded ({CALL_DEPTH})", fn.token)
        self.depth += 1
        self.return_scopes.append(self.resource_scopes[-1] if self.resource_scopes else None)
        self.return_types.append(fn.attrs.get("return", VOID))
        old_scopes = self.scopes
        self.scopes = [bindings or {}]
        self.type_maps.append(mapping or {})
        old_sums = self.count_sums
        if mapping: self.count_sums = self.call_count_sums(fn)
        else:
            self.count_sums = self.count_sum_cache.get(id(fn))
            if self.count_sums is None:
                self.count_sums = self.count_sum_cache[id(fn)] = self.call_count_sums(fn)
        old_caps = self.capabilities
        required = fn.attrs.get("using")
        try:
            # A using function sees its declared context as context, regardless of nesting.
            if required:
                selected = next((c for c in reversed(old_caps) if c[0] == required), None)
                if selected is None: raise Fault("R006", f"Missing runtime context {required}", fn.token)
                self.capabilities = [selected]
            else: self.capabilities = []
            result = None
            owned_values=[self.scopes[0][p.value].get() for p in fn.attrs.get("params",[]) if not p.attrs["mutable"] and not p.attrs.get("readonly") and owns(p.attrs["type"],self.checker.records)]
            drop_cells=[(self.scopes[0][p.value], p.attrs["type"]) for p in fn.attrs.get("params",[]) if not p.attrs["mutable"] and not p.attrs.get("readonly") and self.ends_in_order(p.attrs["type"])]
            try: self.block(fn.children,owned_values=owned_values,drop_cells=drop_cells)
            except Return as r: result = r.value
            except Propagate as p: result = p.result
            return self.coerce(copy.deepcopy(result), fn.attrs.get("return", VOID), fn)
        except RecursionError:
            raise Fault("R011", "Call stack exhausted", fn.token) from None
        finally:
            # The argument scope lives outside block(). Only by-value
            # parameters own storage here. Borrowed places outlive the call.
            if bindings and self.__dict__.get("_raw_allocations"):
                self.end_raw_allocations({p.value: bindings[p.value] for p in fn.attrs["params"]
                                          if p.value in bindings and not p.attrs["mutable"]
                                          and not p.attrs.get("readonly") and p.attrs["type"].name != "slice"})
            self.scopes = old_scopes
            self.type_maps.pop()
            self.count_sums = old_sums
            self.capabilities = old_caps
            self.depth -= 1
            self.return_scopes.pop()
            self.return_types.pop()
    _entry_locks = None

    def _invoke_entry(self, fn):
        # A trap ends the guest, but its interpreter host may stay alive.
        # Release only this entry's still-owned lock descriptions on abort.
        previous, self._entry_locks = self._entry_locks, set()
        try:
            with ProgramFrames(): return self.invoke(fn)
        except BaseException:
            if self._entry_locks:
                from crank_lang.interpreter.file_locks import _discard_candidate
                for handle in self._entry_locks: _discard_candidate(handle)
            raise
        finally:
            self._entry_locks = previous

    def run(self, name="main"):
        fn = self.checker.functions.get(name)
        if not fn: raise ValueError(f"No function named {name!r}")
        if fn.attrs["params"] or fn.attrs["using"]: raise ValueError("Entry function must have no parameters or using clause; bind capabilities inside it.")
        return self._invoke_entry(fn)
    def test(self, node):
        self.steps = 0
        self._invoke_entry(node)
