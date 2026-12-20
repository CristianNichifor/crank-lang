"""Private W3 pair. Compare two Direct Wasm jobs with the ordinary scalar export.

The worker module imports only fixed shared memory. Page zero holds the
iteration count, barrier and sum at offsets 4, 8 and 12. Each page holds
its own generation-tagged ticket at offset 16, below the stack guard.
"""
from pathlib import Path

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_abi import STACK_BOTTOM
from crank_lang.backends.direct_wasm.wasm_binary import (
    BLOCK_VOID, OP, call, const, global_get, local_get, local_set, local_tee, memory_op,
)
from crank_lang.backends.direct_wasm.wasm_worker_stack import WorkerStacks
from crank_lang.frontend.modules import compile_path

# Private, naturally aligned i32 atomics, no immediate displacement.
NOTIFY = b'\xfe\x00\x02\x00'
WAIT = b'\xfe\x01\x02\x00'
ADD = b'\xfe\x1e\x02\x00'
CAS = b'\xfe\x48\x02\x00'


def i32(n):
    return const(n, 'i32')


class _FramedBackend(DirectWasmBackend):
    """Compile the trusted job with per-instance frames and no public reset."""

    def __init__(self, checker):
        super().__init__(checker, profile='freestanding')

    def validate(self):
        super().validate()
        if self.left_out is not None:
            return  # The separate diagnostic module is never shared.
        if (not self.memory or self.needs_allocator or self.arena_enabled or self.region_enabled
                or self.strings or self.tables or self.dyn_tables or self.identity_global is not None):
            raise ValueError('Direct framed worker requires stack storage only')
        if self.io_calls or any(self.graph.direct(name)[0] for name in self.ir.functions):
            raise ValueError('Direct framed worker refuses host effects')
        self.worker_stacks = WorkerStacks(self.module, 2, initial=(256).to_bytes(4, 'little'))


def build(output, path=Path(__file__).with_name('contribution.crk'), *, framed=False):
    _, checker, diagnostics, _ = compile_path(path, target='wasm')
    if diagnostics:
        raise ValueError(diagnostics)
    checker.include_tests = False  # Match crank build, including the scalar artifact.
    emitter = DirectWasmBackend(checker, profile='freestanding')
    scalar, manifest = emitter.generate()
    job = manifest.get('contribution')
    if (set(manifest) != {'contribution'} or job['params'] != ['u32'] or job['return'] != 'u32'):
        raise ValueError('Direct worker probe requires only a u32 contribution export')
    if framed:
        emitter = _FramedBackend(checker)
        emitter.generate()
        stacks = emitter.worker_stacks
    else:
        if emitter.memory or emitter.needs_allocator or emitter.io_calls:
            raise ValueError('Direct worker probe requires a pure memory-free u32 contribution')
        stacks = WorkerStacks(emitter.module, 2, initial=(256).to_bytes(4, 'little'))
    module = emitter.module
    entry = module.declare_function(('i32', 'i32', 'i64'), 'i32', export='entry')
    code = pair_job(stacks, emitter.functions[emitter.ir.exports['contribution']])
    module.define_function(entry, ('i32', 'i32', 'i32'), code)
    threaded = module.encode()
    (output / 'direct-scalar.wasm').write_bytes(scalar)
    (output / 'direct-threaded.wasm').write_bytes(threaded)


def pair_job(stacks, contribution):
    """entry(generation, first, timeout_ns) -> frame address, 0 stale, -1 timeout."""
    generation, first, timeout = map(local_get, range(3))
    saved, index, limit = 3, 4, 5
    sp = global_get(stacks.pointer)
    ticket = global_get(stacks.bottom) + i32(STACK_BOTTOM - 16) + OP['i32.sub']

    def transition(before, after):
        # Both phase bits travel with the generation in one compare-exchange.
        def phase(value):
            return generation + i32(2) + OP['i32.shl'] + i32(value) + OP['i32.or']
        return ticket + phase(before) + phase(after) + CAS + phase(before) + OP['i32.ne']

    reject = OP['if'] + BLOCK_VOID + i32(0) + OP['return'] + OP['end']
    code = sp + OP['i32.eqz'] + reject
    code += generation + i32(1) + OP['i32.sub'] + i32(65535) + OP['i32.ge_u'] + reject
    # A negative wait means forever to Wasm. Reject it as unsigned, and
    # snapshot the bounded iteration count once before claiming the job.
    code += timeout + const(5_000_000_000, 'i64') + OP['i64.gt_u'] + reject
    code += i32(4) + memory_op('i32.load') + local_tee(limit)
    code += i32(2) + OP['i32.sub'] + i32(1022) + OP['i32.gt_u'] + reject
    code += transition(1, 2) + reject
    code += stacks.enter(4, saved) + sp + first + memory_op('i32.store')

    # Publish one observable effect per participant before the rendezvous.
    # A missing peer leaves a partial sum, so replay would count it twice.
    code += i32(12) + first + call(contribution) + ADD + OP['drop']
    code += i32(8) + i32(1) + ADD + OP['if'] + BLOCK_VOID
    code += i32(8) + i32(1) + NOTIFY + OP['drop'] + OP['else']
    code += i32(8) + i32(1) + timeout + WAIT + i32(2) + OP['i32.eq']
    code += OP['if'] + BLOCK_VOID + stacks.leave(saved) + i32(-1) + OP['return'] + OP['end']
    code += OP['end']

    # Read the first index back from the live frame after both writes.
    code += i32(1) + local_set(index) + OP['loop'] + BLOCK_VOID
    code += i32(12) + sp + memory_op('i32.load') + local_get(index) + OP['i32.add']
    code += call(contribution) + ADD + OP['drop']
    code += local_get(index) + i32(1) + OP['i32.add'] + local_tee(index)
    code += local_get(limit) + OP['i32.lt_u'] + OP['br_if'] + b'\x00' + OP['end']
    code += sp + stacks.leave(saved) + transition(2, 3) + reject
    return code
