"""Hosted arena helpers. Header tags describe live blocks only."""
from wasm_binary import (OP, BLOCK_VOID, const, local_get as L, local_set as S,
                         local_tee as T, global_get, global_set, memory_op as M, call)


def install_arena(module, allocator, table):
    """Install arena helpers against an eight-entry zero-initialized slot table."""
    lookup = module.declare_function(('i64',), 'i32')
    create = module.declare_function(('i64',), 'i64')
    carve = module.declare_function(('i64', 'i64'), 'i32')
    remaining = module.declare_function(('i64',), 'i64')
    reset = module.declare_function(('i64',), None)
    destroy = module.declare_function(('i64',), None)
    alike = module.declare_function(('i32', 'i64'), 'i32')
    domain = module.declare_function(('i32',), 'i32')
    def trap(condition): return condition + OP['if'] + BLOCK_VOID + OP['unreachable'] + OP['end']
    def retzero(ty): return const(0,ty) + OP['return']
    # lookup(token), locals index, slot.
    c=L(0)+const(15,'i64')+OP['i64.and']+OP['i32.wrap_i64']+T(1)
    c+=OP['i32.eqz']+L(1)+const(8,'i32')+OP['i32.gt_u']+OP['i32.or']
    c+=L(0)+const(0x7fffffff,'i64')+OP['i64.gt_u']+OP['i32.or']
    c=trap(c)
    c+=const(table,'i32')+L(1)+const(1,'i32')+OP['i32.sub']+const(32,'i32')+OP['i32.mul']+OP['i32.add']+T(2)
    c+=M('i32.load',2,0)+OP['i32.eqz']
    c+=L(2)+M('i32.load',2,28)+L(0)+const(4,'i64')+OP['i64.shr_u']+OP['i32.wrap_i64']+OP['i32.ne']+OP['i32.or']
    c+=OP['if']+BLOCK_VOID+OP['unreachable']+OP['end']+L(2)
    module.define_function(lookup,('i32','i32'),bytes(c))
    # create(bytes), locals slot, end, backing. Scan all eight slots.
    c= L(0)+OP['i64.eqz']+L(0)+const(64*1024*1024,'i64')+OP['i64.gt_u']+OP['i32.or']
    c+=OP['if']+BLOCK_VOID+retzero('i64')+OP['end']
    c+=const(table,'i32')+S(1)+OP['block']+BLOCK_VOID+OP['loop']+BLOCK_VOID
    c+=L(1)+const(table+256,'i32')+OP['i32.ge_u']+OP['br_if']+b'\x01'
    c+=L(1)+M('i32.load',2,0)+OP['i32.eqz']
    c+=L(1)+M('i32.load',2,28)+const(0x7ffffff,'i32')+OP['i32.lt_u']+OP['i32.and']
    c+=OP['if']+BLOCK_VOID
    c+=L(0)+call(allocator.allocate)+T(3)+OP['i32.eqz']+OP['if']+BLOCK_VOID+retzero('i64')+OP['end']
    c+=L(1)+L(3)+M('i32.store',2,0)
    c+=L(1)+L(0)+M('i64.store',3,8)
    c+=L(1)+const(0,'i64')+M('i64.store',3,16)
    c+=L(1)+const(0,'i32')+M('i32.store',2,24)
    c+=L(1)+L(1)+M('i32.load',2,28)+const(1,'i32')+OP['i32.add']+T(2)+M('i32.store',2,28)
    c+=L(2)+const(4,'i32')+OP['i32.shl']
    c+=L(1)+const(table,'i32')+OP['i32.sub']+const(5,'i32')+OP['i32.shr_u']+const(1,'i32')+OP['i32.add']+OP['i32.or']+OP['i64.extend_i32_u']+OP['return']
    c+=OP['end']+L(1)+const(32,'i32')+OP['i32.add']+S(1)+OP['br']+b'\x00'+OP['end']+OP['end']+const(0,'i64')
    module.define_function(create,('i32','i32','i32'),bytes(c))
    # carve(token,bytes), locals slot:i32, charge:i64, header:i32.
    c=L(0)+call(lookup)+S(2)
    c+=L(1)+const(64*1024*1024,'i64')+OP['i64.gt_u']+OP['if']+BLOCK_VOID+retzero('i32')+OP['end']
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
        if is_destroy:
            c+=L(1)+M('i32.load',2,0)+call(allocator.release)
            c+=L(1)+const(0,'i32')+M('i32.store',2,0)
        c+=L(1)+const(0,'i64')+M('i64.store',3,16)
        module.define_function(handle,('i32',),bytes(c))
    c=L(0)+OP['if']+BLOCK_VOID
    c+=L(0)+const(4,'i32')+OP['i32.sub']+M('i32.load',2,0)+T(2)
    c+=OP['if']+BLOCK_VOID+L(2)+OP['i64.extend_i32_u']+L(1)+call(carve)+OP['return']+OP['end']+OP['end']
    c+=L(1)+call(allocator.allocate)
    module.define_function(alike,('i32',),bytes(c))
    c=L(0)+OP['if']+b'\x7f'
    c+=L(0)+const(4,'i32')+OP['i32.sub']+M('i32.load',2,0)
    c+=OP['else']+const(0,'i32')+OP['end']
    module.define_function(domain,(),bytes(c))
    allocator.allocation_domain=domain
    allocator.arena_lookup=lookup
    allocator.arena_create=create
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
