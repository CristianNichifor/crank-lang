"""Dependency-free allocator helpers for direct Wasm modules."""

from crank_lang.backends.direct_wasm.wasm_binary import OP, BLOCK_VOID, VALTYPE, const, local_get, local_set, local_tee, global_get, global_set, memory_op, memory_copy, call

CAP = 64 * 1024 * 1024
PAGE = 65536
# Released blocks wait in lists by capacity: one list per multiple of 16 below
# 256, then one per power of two, [256, 512) up to CAP. List 0 is never used.
EXACT = 256
FREE_LISTS = 35
FREE_LIST_BYTES = (4 * FREE_LISTS + 15) // 16 * 16  # one 4-byte head per list
NEAR = 8  # blocks of its own list that a request looks at before the next list


def list_index(capacity):
    """Code that leaves the i64 list index of the capacity in an i64 local."""
    return (local_get(capacity) + const(EXACT, "i64") + OP["i64.lt_u"] + OP["if"] + VALTYPE["i64"]
            + local_get(capacity) + const(4, "i64") + OP["i64.shr_u"]
            + OP["else"] + const(71, "i64") + local_get(capacity) + OP["i64.clz"] + OP["i64.sub"] + OP["end"])


def install_enlarge(module, allocator, data, length, capacity, alignment=0):
    """Install enlarge(buffer, needed, width)->i32 for a Buffer with fields at the given offsets.

    It moves a full buffer to room for at least needed elements of width bytes,
    or answers 0 and leaves it. A buffer doubles, so repeated pushes and appends
    cost the same per element; when that much is refused, the exact need is
    tried once. With an alignment it serves elements aligned above 16: each
    block is alignment bytes longer and its payload starts as aligned_block's."""
    buffer, needed, width, limit, wider, old, fresh, raw, block = range(9)
    def allocate(count):
        code = local_get(count) + local_get(width) + OP["i64.mul"]
        if alignment: code += const(alignment, "i64") + OP["i64.add"]
        like = getattr(allocator, "allocate_like", None)
        code = local_get(block if alignment else old) + code + call(like) if like is not None else code + call(allocator.allocate)
        if alignment:
            code += local_tee(raw) + OP["if"] + VALTYPE["i32"]
            code += local_get(raw) + const(alignment, "i32") + OP["i32.add"] + const(-alignment, "i32") + OP["i32.and"]
            code += local_tee(fresh) + const(4, "i32") + OP["i32.sub"]
            code += local_get(fresh) + local_get(raw) + OP["i32.sub"] + memory_op("i32.store", 2)
            code += local_get(fresh) + OP["else"] + const(0, "i32") + OP["end"]
        return code + local_tee(fresh)
    c = const(CAP, "i64") + local_get(width) + OP["i64.div_u"] + local_set(limit)
    c += local_get(needed) + local_get(limit) + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"]
    c += local_get(buffer) + memory_op("i32.load", 2, data) + local_set(old)
    if alignment:
        c += local_get(old) + OP["if"] + VALTYPE["i32"] + local_get(old) + local_get(old) + const(4, "i32") + OP["i32.sub"]
        c += memory_op("i32.load", 2) + OP["i32.sub"] + OP["else"] + const(0, "i32") + OP["end"] + local_set(block)
    # A capacity is at most the limit, so twice it does not wrap.
    c += local_get(buffer) + memory_op("i64.load", 3, capacity) + const(1, "i64") + OP["i64.shl"] + local_tee(wider)
    c += local_get(limit) + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID + local_get(limit) + local_set(wider) + OP["end"]
    c += local_get(wider) + local_get(needed) + OP["i64.gt_u"] + OP["if"] + VALTYPE["i32"]
    c += allocate(wider) + OP["else"] + const(0, "i32") + OP["end"]
    c += OP["i32.eqz"] + OP["if"] + BLOCK_VOID + local_get(needed) + local_set(wider)
    c += allocate(needed) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"] + OP["end"]
    c += local_get(fresh) + local_get(old) + local_get(buffer) + memory_op("i64.load", 3, length)
    c += local_get(width) + OP["i64.mul"] + OP["i32.wrap_i64"] + memory_copy()
    c += local_get(buffer) + local_get(fresh) + memory_op("i32.store", 2, data)
    c += local_get(buffer) + local_get(wider) + memory_op("i64.store", 3, capacity)
    c += local_get(block if alignment else old) + call(allocator.release) + const(1, "i32")
    function = module.declare_function(("i32", "i64", "i64"), "i32")
    module.define_function(function, ("i64", "i64", "i32", "i32") + (("i32", "i32") if alignment else ()), bytes(c))
    if alignment: allocator.aligned_enlarge[alignment] = function
    else: allocator.enlarge = function


class AllocatorHandles:
    def __init__(self, allocate, release, live, live_bytes=None):
        self.allocate = allocate
        self.release = release
        self.live = live
        self.live_bytes = live_bytes  # counted only under --memory-limit


def install_allocator(module, heap_base, *, arena_table=None, memory_limit=None, owner_guard=b""):
    """Install allocate(i64)->i32, release(i32)->void and a live-count global.

    The heads of the free lists take the FREE_LIST_BYTES at heap_base, which
    must lie in the initial memory; blocks follow them.
    memory_limit bounds live block capacity in bytes (--memory-limit); None
    emits no accounting at all."""
    if type(heap_base) is not int or heap_base < PAGE or heap_base >= 1 << 32 or heap_base % 16:
        raise ValueError("heap_base must be 16-aligned wasm32 and at least 65536")
    live = module.declare_global("i64", 0, mutable=True)
    top = module.declare_global("i32", heap_base + FREE_LIST_BYTES, mutable=True)
    # Free-list nodes are stored in 16-byte headers (next pointer, payload capacity, free flag).
    # A release only pushes on the recent list. The next allocation takes the last
    # one released that has its size, as a loop that frees and allocates the same
    # things wants, and sorts those it passes into their lists.
    recent = module.declare_global("i32", 0, mutable=True)
    # Bit i is set while list i may hold a block; a search clears it when it finds the list empty.
    filled = module.declare_global("i64", 0, mutable=True)
    # No sorted block is larger than the bound, so memory that only grows skips the search.
    bound = module.declare_global("i64", 0, mutable=True)
    live_bytes = module.declare_global("i64", 0, mutable=True) if memory_limit is not None else None
    allocate = module.declare_function(("i64",), "i32")
    release = module.declare_function(("i32",), None)
    handles = AllocatorHandles(allocate, release, live, live_bytes)
    if arena_table is not None:
        from crank_lang.backends.direct_wasm.wasm_arena import install_arena
        install_arena(module, handles, arena_table)
    code = bytearray(owner_guard)
    # Null release is a no-op.
    code += local_get(0) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + OP["return"] + OP["end"]
    # Header occupies the 16 bytes immediately before the returned pointer.
    code += local_get(0) + const(16, "i32") + OP["i32.sub"] + local_set(1)
    # The flag detects repeated release of a valid allocated pointer.
    code += local_get(1) + memory_op("i32.load", 2, 8) + OP["if"] + BLOCK_VOID
    code += OP["unreachable"] + OP["end"]
    if arena_table is not None:
        from crank_lang.backends.direct_wasm.wasm_arena import domain_release
        code += domain_release(handles)
    code += local_get(1) + const(1, "i32") + memory_op("i32.store", 2, 8)
    if live_bytes is not None:
        code += (global_get(live_bytes) + local_get(1) + memory_op("i32.load", 2, 0) + OP["i64.extend_i32_u"]
                 + OP["i64.sub"] + global_set(live_bytes))
    # Push the block onto the recent list and decrement the live allocation count.
    code += local_get(1) + global_get(recent) + memory_op("i32.store", 2, 0)
    code += local_get(1) + global_set(recent)
    code += global_get(live) + const(1, "i64") + OP["i64.sub"] + global_set(live)
    module.define_function(release, (("i32", "i32") if arena_table is not None else ("i32",)), bytes(code))
    # Validate the full i64 request before narrowing it.
    end, capacity, node, link, required_pages, current_pages, index, near, rest = range(1, 10)
    c = bytearray(owner_guard)
    c += local_get(0) + OP["i64.eqz"] + OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"]
    c += local_get(0) + const(CAP, "i64") + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"]
    c += local_get(0) + const(15, "i64") + OP["i64.add"] + const(-16, "i64") + OP["i64.and"] + local_set(capacity)
    if live_bytes is not None:
        c += local_get(capacity) + const(memory_limit, "i64") + global_get(live_bytes) + OP["i64.sub"] + OP["i64.gt_u"]
        c += OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"]
    list_address = OP["i32.wrap_i64"] + const(2, "i32") + OP["i32.shl"] + const(heap_base, "i32") + OP["i32.add"]
    load_node = memory_op("i32.load", 2, 0) + local_tee(node)
    successor = local_get(node) + memory_op("i32.load", 2, 0)
    c += OP["block"] + BLOCK_VOID  # done: the block is out of its list, or new
    c += OP["block"] + BLOCK_VOID  # found: unlink node
    c += OP["block"] + BLOCK_VOID  # none: no released block fits
    c += global_get(recent) + local_tee(node) + OP["if"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
    c += successor + global_set(recent)
    c += local_get(node) + memory_op("i64.load32_u", 2, 4) + local_tee(end) + local_get(capacity)
    c += OP["i64.eq"] + OP["br_if"] + b"\x04"
    c += list_index(end) + local_set(index)
    c += global_get(filled) + const(1, "i64") + local_get(index) + OP["i64.shl"] + OP["i64.or"] + global_set(filled)
    c += local_get(node) + local_get(index) + list_address + local_tee(link) + memory_op("i32.load", 2, 0) + memory_op("i32.store", 2, 0)
    c += local_get(link) + local_get(node) + memory_op("i32.store", 2, 0)
    c += local_get(end) + global_get(bound) + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
    c += local_get(end) + global_set(bound) + OP["end"]
    c += global_get(recent) + local_tee(node) + OP["br_if"] + b"\x00" + OP["end"] + OP["end"]
    c += local_get(capacity) + global_get(bound) + OP["i64.gt_u"] + OP["br_if"] + b"\x00"
    # Only in a power-of-two list can a block be too small for a request of that
    # list. Look at the first few, then take the first block of the next filled
    # list: all of its blocks fit. Without one, look at the rest before memory
    # grows. link is the address that holds node: a list head or a block's next
    # field. rest is the block after which the search of the own list stopped.
    c += list_index(capacity) + local_tee(index) + list_address + local_set(link) + const(NEAR, "i32") + local_set(near)
    c += OP["loop"] + BLOCK_VOID
    c += local_get(link) + load_node + OP["if"] + BLOCK_VOID
    c += local_get(node) + memory_op("i32.load", 2, 4) + local_get(capacity) + OP["i32.wrap_i64"] + OP["i32.ge_u"]
    c += OP["br_if"] + b"\x03" + local_get(node) + local_set(link)
    c += local_get(near) + const(1, "i32") + OP["i32.sub"] + local_tee(near) + OP["br_if"] + b"\x01"
    c += local_get(node) + local_set(rest) + OP["end"]
    c += OP["loop"] + BLOCK_VOID
    c += global_get(filled) + const(-2, "i64") + local_get(index) + OP["i64.shl"] + OP["i64.and"] + local_tee(end)
    c += OP["i64.eqz"] + OP["if"] + BLOCK_VOID
    # near starts at zero now, so it does not stop the search again.
    c += local_get(rest) + local_tee(link) + OP["if"] + BLOCK_VOID
    c += const(0, "i32") + local_set(rest) + OP["br"] + b"\x03" + OP["end"]
    c += local_get(capacity) + const(16, "i64") + OP["i64.sub"] + global_set(bound) + OP["br"] + b"\x03" + OP["end"]
    c += local_get(end) + OP["i64.ctz"] + local_tee(index)
    c += list_address + local_tee(link) + load_node + OP["br_if"] + b"\x03"
    c += global_get(filled) + const(-2, "i64") + local_get(index) + OP["i64.rotl"] + OP["i64.and"] + global_set(filled)
    c += OP["br"] + b"\x00" + OP["end"] + OP["end"] + OP["end"]

    # No fit. Compute the bump in i64 and commit only after growth succeeds.
    c += global_get(top) + local_tee(node) + OP["i64.extend_i32_u"]
    c += const(16, "i64") + OP["i64.add"] + local_get(capacity) + OP["i64.add"] + local_tee(end)
    c += const(1 << 32, "i64") + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"]
    c += local_get(end) + const(PAGE - 1, "i64") + OP["i64.add"] + const(16, "i64") + OP["i64.shr_u"] + local_set(required_pages)
    c += OP["memory.size"] + b"\x00" + OP["i64.extend_i32_u"] + local_set(current_pages)
    c += local_get(required_pages) + local_get(current_pages) + OP["i64.gt_u"] + OP["if"] + BLOCK_VOID
    c += local_get(required_pages) + local_get(current_pages) + OP["i64.sub"] + OP["i32.wrap_i64"]
    c += OP["memory.grow"] + b"\x00" + const(-1, "i32") + OP["i32.eq"]
    c += OP["if"] + BLOCK_VOID + const(0, "i32") + OP["return"] + OP["end"] + OP["end"]
    c += local_get(end) + OP["i32.wrap_i64"] + global_set(top)
    c += local_get(node) + local_get(capacity) + OP["i32.wrap_i64"] + memory_op("i32.store", 2, 4)
    c += OP["br"] + b"\x01" + OP["end"]
    c += local_get(link) + successor + memory_op("i32.store", 2, 0) + OP["end"]

    # Both paths now own the entire block, including its original capacity.
    # A live block's next field is free; with a memory limit it notes the
    # charged request, since a reused block may be larger.
    c += local_get(node) + (local_get(capacity) + OP["i32.wrap_i64"] if live_bytes is not None else const(0, "i32"))
    c += memory_op("i32.store", 2, 0)
    c += local_get(node) + const(0, "i32") + memory_op("i32.store", 2, 8)
    if arena_table is not None:
        c += local_get(node) + const(0, "i32") + memory_op("i32.store", 2, 12)
    c += global_get(live) + const(1, "i64") + OP["i64.add"] + global_set(live)
    if live_bytes is not None:
        c += global_get(live_bytes) + local_get(capacity) + OP["i64.add"] + global_set(live_bytes)
    c += local_get(node) + const(16, "i32") + OP["i32.add"]
    module.define_function(allocate, ("i64", "i64", "i32", "i32", "i64", "i64", "i64", "i32", "i32"), bytes(c))
    return handles


def install_region_allocator(module, arena_table):
    """Fixed-region release/carve runtime: no heap/free-list/grow machinery."""
    live = module.declare_global("i64", 0, mutable=True)
    release = module.declare_function(("i32",), None)
    handles = AllocatorHandles(None, release, live)
    from crank_lang.backends.direct_wasm.wasm_arena import install_arena, domain_release
    install_arena(module, handles, arena_table, region_only=True)
    code = local_get(0) + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + OP["return"] + OP["end"]
    code += local_get(0) + const(16, "i32") + OP["i32.sub"] + local_set(1)
    code += local_get(1) + memory_op("i32.load", 2, 8) + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
    code += domain_release(handles)
    # A default-domain owner cannot exist in a proven region-only program.
    code += OP["unreachable"]
    module.define_function(release, ("i32", "i32"), bytes(code))
    return handles
