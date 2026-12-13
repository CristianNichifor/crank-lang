"""Hosted/fixed Arena helpers. Header tags describe live blocks only."""
from crank_lang.backends.direct_wasm.wasm_binary import (OP, BLOCK_VOID, const, local_get as L, local_set as S,
                         local_tee as T, global_get, global_set, memory_op as M, call,
                         memory_fill)

GENERATION_MASK = 0x7ffffff
OWNED_BACKING = -2147483648
CAP = 64 * 1024 * 1024


def install_arena(module, allocator, table, *, region_only=False):
    """Install slot/carve helpers; region-only mode has no hosted allocator."""
    lookup = module.declare_function(('i64',), 'i32')
    create = None if region_only else module.declare_function(('i64',), 'i64')
    from_slice = module.declare_function(('i32', 'i64'), 'i64')
    carve = module.declare_function(('i64', 'i64'), 'i32')
    remaining = module.declare_function(('i64',), 'i64')
    reset = module.declare_function(('i64',), None)
    destroy = module.declare_function(('i64',), None)
    alike = module.declare_function(('i32', 'i64'), 'i32')
    domain = module.declare_function(('i32',), 'i32')
    allocate_from = module.declare_function(('i64', 'i64'), 'i32')
    def trap(condition): return condition + OP['if'] + BLOCK_VOID + OP['unreachable'] + OP['end']
    def retzero(ty): return const(0,ty) + OP['return']
    def generation(slot): return L(slot)+M('i32.load',2,28)+const(GENERATION_MASK,'i32')+OP['i32.and']
    def owned(slot): return L(slot)+M('i32.load',2,28)+const(OWNED_BACKING,'i32')+OP['i32.and']
    # lookup(token), locals index, slot.
    c=L(0)+const(15,'i64')+OP['i64.and']+OP['i32.wrap_i64']+T(1)
    c+=OP['i32.eqz']+L(1)+const(8,'i32')+OP['i32.gt_u']+OP['i32.or']
    c+=L(0)+const(0x7fffffff,'i64')+OP['i64.gt_u']+OP['i32.or']
    c=trap(c)
    c+=const(table,'i32')+L(1)+const(1,'i32')+OP['i32.sub']+const(32,'i32')+OP['i32.mul']+OP['i32.add']+T(2)
    c+=M('i32.load',2,0)+OP['i32.eqz']
    c+=generation(2)+L(0)+const(4,'i64')+OP['i64.shr_u']+OP['i32.wrap_i64']+OP['i32.ne']+OP['i32.or']
    c+=OP['if']+BLOCK_VOID+OP['unreachable']+OP['end']+L(2)
    module.define_function(lookup,('i32','i32'),bytes(c))
    # Each constructor scans slots, then publishes only after all checks/allocation.
    for handle,is_region in ((create,False),(from_slice,True)):
        if handle is None: continue
        budget=1 if is_region else 0
        slot=2 if is_region else 1
        gen=3 if is_region else 2
        backing=0 if is_region else 3
        c=L(budget)+OP['i64.eqz']+L(budget)+const(CAP,'i64')+OP['i64.gt_u']+OP['i32.or']
        if is_region:
            c+=L(0)+OP['i32.eqz']+OP['i32.or']
            c+=L(0)+const(15,'i32')+OP['i32.and']+OP['i32.eqz']+OP['i32.eqz']+OP['i32.or']
        c+=OP['if']+BLOCK_VOID+retzero('i64')+OP['end']
        c+=const(table,'i32')+S(slot)+OP['block']+BLOCK_VOID+OP['loop']+BLOCK_VOID
        c+=L(slot)+const(table+256,'i32')+OP['i32.ge_u']+OP['br_if']+b'\x01'
        c+=L(slot)+M('i32.load',2,0)+OP['i32.eqz']
        c+=OP['if']+BLOCK_VOID
        if not is_region:
            c+=L(budget)+call(allocator.allocate)+T(backing)+OP['i32.eqz']+OP['if']+BLOCK_VOID+retzero('i64')+OP['end']
        c+=L(slot)+L(backing)+M('i32.store',2,0)
        c+=L(slot)+L(budget)+M('i64.store',3,8)
        c+=L(slot)+const(0,'i64')+M('i64.store',3,16)
        c+=L(slot)+const(0,'i32')+M('i32.store',2,24)
        # After the last generation comes 1 again (c_arena_runtime.h).
        c+=L(slot)+generation(slot)+T(gen)+const(1,'i32')+OP['i32.add']+const(1,'i32')
        c+=L(gen)+const(GENERATION_MASK,'i32')+OP['i32.ne']+OP['select']+T(gen)
        if not is_region: c+=const(OWNED_BACKING,'i32')+OP['i32.or']
        c+=M('i32.store',2,28)
        c+=L(gen)+const(4,'i32')+OP['i32.shl']
        c+=L(slot)+const(table,'i32')+OP['i32.sub']+const(5,'i32')+OP['i32.shr_u']+const(1,'i32')+OP['i32.add']+OP['i32.or']+OP['i64.extend_i32_u']+OP['return']
        c+=OP['end']+L(slot)+const(32,'i32')+OP['i32.add']+S(slot)+OP['br']+b'\x00'+OP['end']+OP['end']+const(0,'i64')
        module.define_function(handle,('i32','i32') if is_region else ('i32','i32','i32'),bytes(c))
    # carve(token,bytes), locals slot:i32, charge:i64, header:i32.
    c=L(0)+call(lookup)+S(2)
    c+=L(1)+const(CAP,'i64')+OP['i64.gt_u']+OP['if']+BLOCK_VOID+retzero('i32')+OP['end']
    c+=L(1)+const(15,'i64')+OP['i64.add']+const(-16,'i64')+OP['i64.and']+const(16,'i64')+OP['i64.add']+T(3)
    c+=L(2)+M('i64.load',3,8)+L(2)+M('i64.load',3,16)+OP['i64.sub']+OP['i64.gt_u']
    c+=OP['if']+BLOCK_VOID+retzero('i32')+OP['end']
    c+=L(2)+M('i32.load',2,0)+L(2)+M('i64.load',3,16)+OP['i32.wrap_i64']+OP['i32.add']+S(4)
    c+=L(4)+const(0,'i32')+M('i32.store',2,0)
    c+=L(4)+L(3)+OP['i32.wrap_i64']+const(16,'i32')+OP['i32.sub']+M('i32.store',2,4)
    c+=L(4)+const(0,'i32')+M('i32.store',2,8)
    c+=L(4)+L(0)+OP['i32.wrap_i64']+M('i32.store',2,12)
    c+=L(2)+L(2)+M('i64.load',3,16)+L(3)+OP['i64.add']+M('i64.store',3,16)
    c+=L(2)+L(2)+M('i32.load',2,24)+const(1,'i32')+OP['i32.add']+M('i32.store',2,24)
    c+=global_get(allocator.live)+const(1,'i64')+OP['i64.add']+global_set(allocator.live)
    c+=L(4)+const(16,'i32')+OP['i32.add']
    module.define_function(carve,('i32','i64','i32'),bytes(c))
    c=L(0)+call(lookup)+S(1)+L(1)+M('i64.load',3,8)+L(1)+M('i64.load',3,16)+OP['i64.sub']
    module.define_function(remaining,('i32',),bytes(c))
    for handle,is_destroy in ((reset,False),(destroy,True)):
        c=b''
        if is_destroy: c+=L(0)+OP['i64.eqz']+OP['if']+BLOCK_VOID+OP['return']+OP['end']
        c+=L(0)+call(lookup)+S(1)+trap(L(1)+M('i32.load',2,24))
        # Only externally observable borrowed storage is scrubbed. The loan
        # excludes raw backing reads until actual destruction completes.
        c+=owned(1)+OP['i32.eqz']+OP['if']+BLOCK_VOID
        c+=L(1)+M('i32.load',2,0)+const(0,'i32')+L(1)+M('i64.load',3,16)+OP['i32.wrap_i64']+memory_fill()+OP['end']
        if is_destroy:
            if region_only: c+=trap(owned(1))
            else:
                c+=owned(1)+OP['if']+BLOCK_VOID
                c+=L(1)+M('i32.load',2,0)+call(allocator.release)+OP['end']
            c+=L(1)+const(0,'i32')+M('i32.store',2,0)
        c+=L(1)+const(0,'i64')+M('i64.store',3,16)
        module.define_function(handle,('i32',),bytes(c))
    c=L(0)+OP['if']+BLOCK_VOID
    c+=L(0)+const(4,'i32')+OP['i32.sub']+M('i32.load',2,0)+T(2)
    c+=OP['if']+BLOCK_VOID+L(2)+OP['i64.extend_i32_u']+L(1)+call(carve)+OP['return']+OP['end']+OP['end']
    c+=const(0,'i32') if region_only else L(1)+call(allocator.allocate)
    module.define_function(alike,('i32',),bytes(c))
    c=L(0)+OP['if']+b'\x7f'
    c+=L(0)+const(4,'i32')+OP['i32.sub']+M('i32.load',2,0)
    c+=OP['else']+const(0,'i32')+OP['end']
    module.define_function(domain,(),bytes(c))
    c=L(0)+OP['i64.eqz']+OP['if']+b'\x7f'
    c+=const(0,'i32') if region_only else L(1)+call(allocator.allocate)
    c+=OP['else']+L(0)+L(1)+call(carve)+OP['end']
    module.define_function(allocate_from,(),bytes(c))
    allocator.allocate_from=allocate_from
    allocator.allocation_domain=domain
    allocator.arena_lookup=lookup
    allocator.arena_create=create
    allocator.arena_from_slice=from_slice
    allocator.arena_allocate=carve
    allocator.arena_remaining=remaining
    allocator.arena_reset=reset
    allocator.arena_destroy=destroy
    allocator.allocate_like=alike


def domain_release(allocator):
    """Release interception with caller locals pointer0/header1/slot2."""
    c=L(1)+M('i32.load',2,12)+OP['if']+BLOCK_VOID
    c+=L(1)+M('i32.load',2,12)+OP['i64.extend_i32_u']+call(allocator.arena_lookup)+S(2)
    c+=L(2)+M('i32.load',2,24)+OP['i32.eqz']+OP['if']+BLOCK_VOID+OP['unreachable']+OP['end']
    c+=L(2)+L(2)+M('i32.load',2,24)+const(1,'i32')+OP['i32.sub']+M('i32.store',2,24)
    c+=L(1)+const(1,'i32')+M('i32.store',2,8)
    c+=global_get(allocator.live)+const(1,'i64')+OP['i64.sub']+global_set(allocator.live)+OP['return']+OP['end']
    return c
