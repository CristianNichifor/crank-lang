"""Fixed stacks for the Direct Wasm worker runner and private probes.

One instance claims one fixed 64 KiB page in fresh, zeroed shared memory.
The first word is the claim flag. An optional passive image initializes
the rest of page zero's header once, before other pages can be claimed.
Optional static bytes and the owner heap follow all stack pages. Discard trapped
instances and never recycle a slot in live memory.
"""
from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM, align
from crank_lang.backends.shared.resource_profile import STACK_TOP
from crank_lang.backends.shared.wasm_binary import (
    BLOCK_VOID, OP, const, global_get, global_set, local_get, local_tee, memory_init,
)


def _i32(value):
    return const(value, 'i32')


class WorkerStacks:
    """Install after function imports. Only a successful claim enables frames."""

    def __init__(self, module, slots, *, initial=b'', static=b'', heap_pages=0):
        """With initial bytes, own the module's one passive segment.

        Claim page zero first. Its flag advances from 0 to 1 (initializing)
        to 2 (published). Other claims fail without reserving their page
        until they observe 2. Without an image the claim order is free.
        """
        # Even the last exclusive top must fit the i32 stack pointer.
        if type(slots) is not int or slots < 1 or slots * STACK_TOP >= 1 << 32:
            raise ValueError('Worker stacks must fit the wasm32 address space')
        if static and not initial:
            raise ValueError('Worker static data requires an initializing claim')
        if not isinstance(initial, bytes) or len(initial) > STACK_BOTTOM - 4:
            raise ValueError('Worker image must be bytes that fit the first page header')
        static_base = slots * STACK_TOP
        self.pages = slots + (len(static) + STACK_TOP - 1) // STACK_TOP + heap_pages
        module.declare_memory(self.pages, self.pages, experimental_shared_import=True)
        self.pointer = module.declare_global('i32', 0)
        self.bottom = module.declare_global('i32', 0)
        claim = module.declare_function(('i32',), 'i32', export='claim_stack')
        reject = OP['if'] + BLOCK_VOID + _i32(0) + OP['return'] + OP['end']
        # Check before computing the address. A second call must never reset
        # an existing instance's pointer, including during a nested call.
        code = global_get(self.pointer) + reject
        code += local_get(0) + _i32(slots) + OP['i32.ge_u'] + reject
        if initial:
            # i32.atomic.load of the caller's claim flag.
            code += local_get(0) + OP['if'] + BLOCK_VOID
            code += _i32(0) + b'\xfe\x10\x02\x00' + _i32(2) + OP['i32.ne'] + reject + OP['end']
        code += local_get(0) + _i32(STACK_TOP) + OP['i32.mul'] + local_tee(1)
        # i32.atomic.rmw.cmpxchg at page offset zero. Only one instance can
        # observe a previous value of zero, even when workers race to start.
        code += _i32(0) + _i32(1) + b'\xfe\x48\x02\x00' + reject
        if initial:
            module.set_passive_data(initial + static)
            code += local_get(0) + OP['i32.eqz'] + OP['if'] + BLOCK_VOID
            code += _i32(4) + _i32(0) + _i32(len(initial)) + memory_init(module.passive_segment())
            if static:
                code += _i32(static_base) + _i32(len(initial)) + _i32(len(static))
                code += memory_init(module.passive_segment())
            # Publish only after memory.init, with i32.atomic.store.
            code += _i32(0) + _i32(2) + b'\xfe\x17\x02\x00' + OP['end']
        code += local_get(1) + _i32(STACK_BOTTOM) + OP['i32.add'] + global_set(self.bottom)
        code += local_get(1) + _i32(STACK_TOP) + OP['i32.add'] + global_set(self.pointer)
        module.define_function(claim, ('i32',), code + _i32(1))

    def enter(self, size, saved, *, frame=None):
        """Save the incoming pointer in an i32 local and reserve an aligned frame."""
        size = max(align(size), align(1))
        if size > STACK_TOP - STACK_BOTTOM:
            raise ValueError('Worker frame exceeds one stack')
        # bottom + size cannot wrap. Before claim both globals are zero, so
        # even an empty recursive frame fails before touching shared memory.
        return (global_get(self.pointer) + local_tee(saved)
                + global_get(self.bottom) + _i32(size) + OP['i32.add'] + OP['i32.lt_u']
                + OP['if'] + BLOCK_VOID + OP['unreachable'] + OP['end']
                + local_get(saved) + _i32(size) + OP['i32.sub']
                + (local_tee(frame) if frame is not None else b'') + global_set(self.pointer))

    def leave(self, saved):
        """Restore the saved pointer on normal return."""
        return local_get(saved) + global_set(self.pointer)
