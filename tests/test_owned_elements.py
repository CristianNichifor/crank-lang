"""Writes through owning buffer elements and owning field replacement, on four engines."""
import unittest

import test_arena_domains as helpers

ELEMENT_FIELDS = '''
import "base:mem"
pub error Error { include mem.Error }
type Inner { x: i32, y: i32 }
type Row { id: i32, inner: Inner, bytes: Buffer(u8) }
fn bump(rows: mut Buffer(Row)) { rows[1].inner.x=rows[1].inner.x+40 rows[0].id+=3 }
fn run()->Error!i32 {
    mut heap = system_allocator()
    mut rows=try buffer_reserve(Row,mut heap,2)
    try buffer_push(mut rows,Row{id:1,inner:Inner{x:2,y:3},bytes:try buffer_reserve(u8,mut heap,1)})
    try buffer_push(mut rows,Row{id:4,inner:Inner{x:5,y:6},bytes:try buffer_reserve(u8,mut heap,1)})
    rows[0].inner=Inner{x:7,y:8}
    rows[1].id=9
    bump(mut rows)
    try buffer_push(mut rows[0].bytes, 3)
    return rows[0].id*1000+rows[0].inner.x*100+rows[1].inner.x+rows[1].id*10000+(rows[0].bytes.len as i32)*100000
}
export extern "C" fn probe()->i32 {return run() catch 0}
'''

FIELD_REPLACE = '''
import "base:mem"
pub error Error { include mem.Error }
type Holder { id: i32, bytes: Buffer(u8) }
fn fill(n: usize)->Error!Buffer(u8) {
    mut heap = system_allocator()
    mut b=try buffer_reserve(u8,mut heap,n)
    mut i:usize=0
    while i<n { try buffer_push(mut b, 7) i+=1 }
    return move b
}
fn run()->Error!usize {
    mut h=Holder{id:1,bytes:try fill(2)}
    mut total:usize=0
    mut i:usize=0
    while i<5 {
        h.bytes=try fill(i+3)
        total+=h.bytes.len
        i+=1
    }
    let fresh=try fill(9)
    h.bytes=move fresh
    return total*100+h.bytes.len
}
export extern "C" fn probe()->usize {return run() catch 0}
'''

# Group-by over core.owned_list: one key lookup per row, then the group's
# counter and member buffer are updated in place through the element.
GROUP_BY = '''import "core:owned_list"
import "base:mem"
pub error Error { include mem.Error }
type Group { key: u8, count: i32, members: Buffer(u8) }
fn find(groups: ref owned_list.List(Group), key: u8)->usize {
    mut i:usize=0
    while i<groups.storage.len { if groups.storage[i].key==key { return i } i+=1 }
    return i
}
fn run()->Error!i32 {
    mut heap = system_allocator()
    mut groups=try owned_list.with_capacity(Group,mut heap,2)
    mut row:u8=0
    while row<20 {
        let key=row%3
        let at=find(groups,key)
        if at==groups.storage.len { try owned_list.push(Group,mut groups,Group{key:key,count:0,members:try buffer_reserve(u8,mut heap,8)}) }
        groups.storage[at].count+=1
        try buffer_push(mut groups.storage[at].members,row)
        row+=1
    }
    return groups.storage[0].count*10000+groups.storage[1].count*100+(groups.storage[2].members.len as i32)
}
export extern "C" fn probe()->i32 {return run() catch 0}
'''

# Replacement through a mut parameter and through a buffer element.
REPLACE_THROUGH = '''
import "base:mem"
pub error Error { include mem.Error }
type Holder { id: i32, bytes: Buffer(u8) }
fn fill(n: usize)->Error!Buffer(u8) {
    mut heap = system_allocator()
    mut b=try buffer_reserve(u8,mut heap,n)
    mut i:usize=0
    while i<n { try buffer_push(mut b, 1) i+=1 }
    return move b
}
fn regrow(h: mut Holder, n: usize)->Error!void { h.bytes=try fill(n) return }
fn run()->Error!usize {
    mut heap = system_allocator()
    mut h=Holder{id:1,bytes:try fill(1)}
    try regrow(mut h, 4)
    mut rows=try buffer_reserve(Holder,mut heap,2)
    try buffer_push(mut rows,Holder{id:2,bytes:try fill(2)})
    try buffer_push(mut rows,Holder{id:3,bytes:try fill(3)})
    rows[1].bytes=try fill(6)
    rows[0].bytes=try fill(5)
    return h.bytes.len*100+rows[0].bytes.len*10+rows[1].bytes.len
}
export extern "C" fn probe()->usize {return run() catch 0}
'''

# A mut element argument lets the callee write and replace fields of the element.
ELEMENT_ARGUMENT = '''import "base:mem"
pub error Error { include mem.Error }
type Holder { id: i32, bytes: Buffer(u8) }
fn fill(n: usize)->Error!Buffer(u8) { mut heap = system_allocator() mut b=try buffer_reserve(u8,mut heap,n) return move b }
fn regrow(h: mut Holder, n: usize)->Error!void { h.bytes=try fill(n) return }
fn bump(h: mut Holder) { h.id+=1 }
fn run()->Error!usize {
    mut heap = system_allocator()
    mut rows=try buffer_reserve(Holder,mut heap,2)
    try buffer_push(mut rows,Holder{id:2,bytes:try fill(2)})
    bump(mut rows[0])
    try regrow(mut rows[0], 5)
    return (rows[0].id as usize)*100+buffer_capacity(rows[0].bytes)
}
export extern "C" fn probe()->usize {return run() catch 0}
'''


# Arena-backed owners replaced in a local field, an element field and through
# a mut parameter. The probe adds the live allocation count, so a leaked or
# twice-destroyed old owner changes the answer on every engine.
ARENA_FIELD_REPLACE = '''import "base:mem"
pub error Error { include mem.Error, include mem.ArenaError }
type Holder { id: i32, bytes: Buffer(u8) }
fn fill(a: mut Arena, n: usize)->Error!Buffer(u8) {
    mut b=try buffer_reserve(u8,mut a,n)
    mut i:usize=0
    while i<n { try buffer_push(mut b, 7 as u8) i+=1 }
    return move b
}
fn regrow(h: mut Holder, a: mut Arena, n: usize)->Error!void { h.bytes=try fill(mut a,n) return }
fn run()->Error!usize {
    mut heap = system_allocator()
    mut a=try arena(mut heap, 4096)
    mut h=Holder{id:1,bytes:try fill(mut a,2)}
    let start=live_allocations()
    mut total:usize=0
    mut i:usize=0
    while i<4 {
        h.bytes=try fill(mut a,i+3)
        assert_equal(live_allocations(),start)
        total+=h.bytes.len
        i+=1
    }
    h.bytes=try buffer_reserve(u8,mut heap,5)
    assert_equal(live_allocations(),start)
    h.bytes=try fill(mut a,1)
    try regrow(mut h, mut a, 4)
    assert_equal(live_allocations(),start)
    mut rows=try buffer_reserve(Holder,mut heap,1)
    try buffer_push(mut rows,Holder{id:2,bytes:try fill(mut a,2)})
    rows[0].bytes=try fill(mut a,6)
    try regrow(mut rows[0], mut a, 3)
    return total*1000+h.bytes.len*100+rows[0].bytes.len*10
}
export extern "C" fn probe()->usize {let n=run() catch 1 return n+(live_allocations() as usize)}
'''


class OwnedElementTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute
    reject = helpers.ArenaDomainTests.reject

    def test_plain_fields_of_owning_elements_are_written_in_place(self):
        self.compare(ELEMENT_FIELDS, 4 * 1000 + 700 + 45 + 90000 + 100000)

    def test_owning_field_replacement_destroys_the_old_owner_once(self):
        # Interpreter live-owner count returning to zero shows each old owner died once.
        self.compare(FIELD_REPLACE, (3 + 4 + 5 + 6 + 7) * 100 + 9)

    def test_owning_fields_are_replaced_through_parameters_and_elements(self):
        self.compare(REPLACE_THROUGH, 4 * 100 + 5 * 10 + 6)

    def test_failed_replacement_keeps_the_old_owner(self):
        keep = '''fn attempt(h: mut Holder)->Error!usize { try regrow(mut h, 1152921504606846976) return 0 }
fn keep()->Error!usize {
    mut h=Holder{id:1,bytes:try fill(3)}
    let failed=attempt(mut h) catch 7
    return h.bytes.len*10+failed
}
export extern "C" fn probe()->usize {return keep() catch 0}
'''
        source = REPLACE_THROUGH[:REPLACE_THROUGH.index('export extern "C" fn probe')] + keep
        self.compare(source, 37)

    def test_arena_backed_field_replacement_destroys_the_old_owner_once(self):
        self.compare(ARENA_FIELD_REPLACE, (3 + 4 + 5 + 6) * 1000 + 4 * 100 + 3 * 10)

    def test_native_live_counter_sees_each_old_owner_destroyed_once(self):
        # Read uni_live_allocations through the native module only: equal
        # counts after each replacement mean no leak, and a second destroy of
        # the same owner would drop the count below the starting value.
        import tempfile
        from crank_lang.backends.c.backend import build, native_call
        source = ARENA_FIELD_REPLACE[:ARENA_FIELD_REPLACE.index('export extern "C" fn probe')] + '''fn steps()->Error!usize {
    mut heap = system_allocator()
    mut a=try arena(mut heap, 4096)
    mut h=Holder{id:1,bytes:try fill(mut a,2)}
    let start=live_allocations()
    mut same:usize=0
    mut i:usize=0
    while i<8 {
        h.bytes=try fill(mut a,i+1)
        if live_allocations()==start { same+=1 }
        i+=1
    }
    h.bytes=try buffer_reserve(u8,mut heap,3)
    // Read h after the count: an owner dies at its last use.
    let now=live_allocations()
    if now==start { same+=buffer_capacity(h.bytes)-2 }
    return same
}
export extern "C" fn probe()->usize {let same=steps() catch 0 return same*10+live_allocations()}
'''
        ir = self.compile(source)
        with tempfile.TemporaryDirectory() as directory:
            build(ir, directory, target='native', optimize=True)
            for _ in range(3):
                self.assertEqual(native_call(directory, 'probe', []), 90)

    def test_fixed_region_field_replacement_returns_blocks(self):
        raw = '[256]u8{' + ','.join(['0'] * 256) + '}'
        source = '''import "base:mem"
error Error { include mem.ArenaError }
type Holder { id: i32, bytes: Buffer(u8) }
fn run()->Error!usize {
    mut raw=BACKING
    mut a=try arena_from_slice(mut raw)
    mut h=Holder{id:1,bytes:try buffer_reserve(u8,mut a,4)}
    let start=live_allocations()
    mut i:usize=0
    while i<6 {
        h.bytes=try buffer_reserve(u8,mut a,i+1)
        assert_equal(live_allocations(),start)
        i+=1
    }
    return buffer_capacity(h.bytes)
}
export extern "C" fn probe()->usize {let n=run() catch 1 return n*10+(live_allocations() as usize)}
'''.replace('BACKING', raw)
        self.compare(source, 60)

    def test_failed_arena_replacement_keeps_the_old_owner(self):
        # The right-hand side fails before the old owner is destroyed: the
        # record keeps its storage and the live count does not move.
        source = ARENA_FIELD_REPLACE[:ARENA_FIELD_REPLACE.index('fn run()')] + '''fn attempt(h: mut Holder, a: mut Arena)->Error!usize { h.bytes=try fill(mut a,100000) return 0 }
fn keep()->Error!usize {
    mut heap = system_allocator()
    mut a=try arena(mut heap, 256)
    mut h=Holder{id:1,bytes:try fill(mut a,3)}
    let start=live_allocations()
    let failed=attempt(mut h, mut a) catch 7
    assert_equal(live_allocations(),start)
    return h.bytes.len*10+failed
}
export extern "C" fn probe()->usize {let n=keep() catch 1 return n*10+(live_allocations() as usize)}
'''
        self.compare(source, 370)

    def test_arena_field_replacement_records_the_destroyed_roots(self):
        from crank_lang.semantics.arena_provenance import ArenaCleanupVerifier, walk
        from crank_lang.frontend.frontend import Fault
        ir = self.compile(ARENA_FIELD_REPLACE)
        arena = next(identity for identity, info in ir.binding_info.items()
                     if info['kind'] == 'local' and info['type'].name == 'Arena')
        replaced = [n for n in walk(ir.functions['run']) if n.kind == 'assign' and n.attrs.get('replaces_owner')]
        self.assertTrue(replaced)
        for node in replaced:
            self.assertIn(arena, node.attrs.get('replaced_arena_roots', ()))
        # regrow destroys the caller's old owner: its calls are destruction points.
        calls = [n for n in walk(ir.functions['run']) if n.kind == 'call' and n.children[0].value == 'regrow']
        self.assertEqual(len(calls), 2)
        for node in calls:
            self.assertIn(arena, node.attrs.get('replaced_arena_roots', ()))
        # A replacement after its Arena was invalidated is refused.
        with self.assertRaises(Fault) as caught:
            ArenaCleanupVerifier(ir).replace(replaced[0], set())
        self.assertEqual(caught.exception.diagnostic.code, 'E172')

    def test_mut_element_argument_replaces_an_owning_field(self):
        self.compare(ELEMENT_ARGUMENT, 3 * 100 + 5)

    def test_owning_field_replacement_requires_a_move(self):
        types = 'error Error { Failed }\ntype Holder { id: i32, bytes: Buffer(u8) }\n'
        self.reject(types + 'fn f(h: mut Holder, b: Buffer(u8)) { h.bytes=b }', ('E160',))
        self.reject(types + 'fn f(h: ref Holder)->Error!void { mut heap = system_allocator() h.bytes=try buffer_reserve(u8,mut heap,1) }', ('E110', 'E160', 'E122'))

    def test_owned_list_group_by_updates_elements_in_place(self):
        self.compare(GROUP_BY, 7 * 10000 + 7 * 100 + 6)

    def test_owning_parts_of_elements_stay_read_only(self):
        types = 'error Error { Failed }\ntype Row { id: i32, bytes: Buffer(u8) }\n'
        for function in (
                'fn f(rows: ref Buffer(Row)) { rows[0].id=1 }',
                'fn f(rows: ref Buffer(Row))->Error!void { mut heap = system_allocator() rows[0].bytes=try buffer_reserve(u8,mut heap,1) }',
                'fn f(rows: mut Buffer(Row), b: Buffer(u8)) { rows[0].bytes=b }',
                'fn f(rows: mut Buffer(Row)) { for r in rows { r.id=1 } }'):
            with self.subTest(function=function):
                self.reject(types + function, ('E110', 'E160', 'E122'))


if __name__ == '__main__':
    unittest.main()
