"""Plain aggregates copied out of ref places, on every backend; owners stay E122."""
import unittest

import test_arena_domains as helpers

TYPES = '''
import "base:mem"
pub error Error { include mem.Error }
type Inner { x: i32, y: i32 }
enum Tag { None, Some(u32) }
type P { a: i32, inner: Inner, arr: [2]u8, tag: Tag }
'''
BUFFER = TYPES + '''
fn field(p: ref P)->usize {
    let inner=p.inner
    let arr=p.arr
    return (inner.x as usize)+(arr[0] as usize)*10
}
fn whole(ps: ref Buffer(P), i: usize)->usize {
    mut p=ps[i]
    p.a=p.a+100
    p.inner.y=p.inner.y+1
    let inner=ps[i].inner
    let arr=ps[i].arr
    mut t:usize=0
    match ps[i].tag { Tag.None {} Tag.Some(v) { t=v as usize } }
    return (p.a as usize)+(p.inner.y as usize)*1000+(inner.y as usize)*10000+(arr[1] as usize)*100000+t*1000000
}
fn run()->Error!usize {
    mut heap = system_allocator()
    mut ps=try buffer.reserve(P,mut heap,2)
    try buffer.push(mut ps,P{a:1,inner:Inner{x:2,y:3},arr:[2]u8{4,5},tag:Tag.None})
    try buffer.push(mut ps,P{a:6,inner:Inner{x:7,y:8},arr:[2]u8{9,2},tag:Tag.Some(3)})
    let copied=whole(ps,1)
    let kept=(ps[1].a as usize)+(ps[1].inner.y as usize)
    let one=ps[0]
    return copied+kept*10000000+field(one)*1000000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
BUFFER_EXPECTED = 106 + 9 * 1000 + 8 * 10000 + 2 * 100000 + 3 * 1000000 + 14 * 10000000 + 42 * 1000000000
SLAB = '''
import "base:mem"
pub error Error { include mem.Error, include mem.SlabError }
enum Child { None, Some(Id(Node)) }
type Node { left: Child, right: Child }
fn build(nodes: mut Slab(Node), depth: i32) -> Error!Id(Node) {
    let id = try slab_push(mut nodes, Node {left: Child.None, right: Child.None})
    if depth > 0 {
        let left = try build(mut nodes, depth - 1)
        let right = try build(mut nodes, depth - 1)
        nodes[id].left = Child.Some(left)
        nodes[id].right = Child.Some(right)
    }
    return id
}
fn check(nodes: ref Slab(Node), id: Id(Node)) -> usize {
    let node = nodes[id]
    match node.left {
        Child.None { return 1 }
        Child.Some(left) {
            match nodes[id].right {
                Child.None { return 1 }
                Child.Some(right) { return 1 + check(nodes, left) + check(nodes, right) }
            }
        }
    }
}
fn run()->Error!usize {
    mut heap = system_allocator()
    mut nodes=try slab_reserve(Node,mut heap,31)
    let root=try build(mut nodes,4)
    return check(nodes,root)+nodes.len*1000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
OWNING = '''
import "base:mem"
pub error Error { include mem.Error }
type Inner { x: i32, y: i32 }
type Row { id: i32, inner: Inner, bytes: Buffer(u8) }
type Wrap { row: Row, inner: Inner }
'''

# A plain payload of a borrowed match and a for alias over a ref buffer of plain
# records both copy whole aggregates out; the copy is mutable and detached.
MATCH_FOR = '''
enum Box { Empty, Full(P) }
fn get(b: ref Box)->usize {
    match borrow b {
        Box.Empty { return 0 }
        Box.Full(p) {
            let inner=p.inner
            let arr=p.arr
            mut t:usize=0
            match p.tag { Tag.None {} Tag.Some(v) { t=v as usize } }
            return (inner.x as usize)+(arr[1] as usize)*10+t*100
        }
    }
}
fn sum(ps: ref Buffer(P))->usize {
    mut s:usize=0
    for p in ps {
        let i=p.inner
        let arr=p.arr
        mut q=p
        q.a=q.a+1
        s=s+(i.y as usize)+(arr[0] as usize)*10+(q.a as usize)*100
    }
    return s
}
fn run()->Error!usize {
    mut heap = system_allocator()
    mut ps=try buffer.reserve(P,mut heap,2)
    try buffer.push(mut ps,P{a:1,inner:Inner{x:2,y:3},arr:[2]u8{4,5},tag:Tag.None})
    try buffer.push(mut ps,P{a:6,inner:Inner{x:7,y:8},arr:[2]u8{9,2},tag:Tag.Some(3)})
    let b=Box.Full(ps[1])
    return sum(ps)+get(b)*1000+(ps[0].a as usize)*1000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
MATCH_FOR_EXPECTED = (3 + 40 + 200) + (8 + 90 + 700) + (7 + 20 + 300) * 1000 + 1000000
OWNING_FIELD = '''
fn idx(rows: ref Buffer(Row))->i32 { let i=rows[1].inner let w=rows[0].inner.y return i.x*100+w }
fn alias(rows: ref Buffer(Row))->i32 { mut s:i32=0 for r in rows { let i=r.inner s=s+i.x } return s }
fn run()->Error!i32 {
    mut heap = system_allocator()
    mut rows=try buffer.reserve(Row,mut heap,2)
    try buffer.push(mut rows,Row{id:1,inner:Inner{x:2,y:3},bytes:try buffer.reserve(u8,mut heap,1)})
    try buffer.push(mut rows,Row{id:4,inner:Inner{x:5,y:6},bytes:try buffer.reserve(u8,mut heap,1)})
    let local=rows[0].inner
    return idx(rows)*10+alias(rows)+local.x*100000
}
export extern "C" fn probe()->i32 {return run() catch 0}
'''


class RefPlainAggregateTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute
    reject = helpers.ArenaDomainTests.reject

    def test_plain_records_enums_and_arrays_copy_out_of_ref_buffer(self):
        self.compare(BUFFER, BUFFER_EXPECTED)

    def test_plain_nodes_copy_out_of_ref_slab(self):
        self.compare(SLAB, 31 + 31 * 1000)

    def test_owning_aggregates_through_ref_stay_rejected(self):
        for function in (
                'fn f(rows: ref Buffer(Row))->i32 { let r=rows[0] return r.id }',
                'fn f(rows: ref Buffer(Row))->usize { let b=rows[0].bytes return b.len }',
                'fn f(row: ref Row)->usize { let b=row.bytes return b.len }',
                'fn f(wrap: ref Wrap)->i32 { let r=wrap.row return r.id }',
                'fn take(row: Row) {} fn f(wrap: ref Wrap) { take(wrap.row) }'):
            with self.subTest(function=function):
                self.reject(OWNING + function, ('E122',))

    def test_plain_field_beside_an_owner_copies_out_of_ref_record(self):
        self.compile(OWNING + 'fn f(wrap: ref Wrap)->i32 { let i=wrap.inner return i.x+wrap.row.inner.y }')


    def test_plain_payload_copies_out_of_match_borrow(self):
        self.compare(TYPES + MATCH_FOR, MATCH_FOR_EXPECTED)

    def test_plain_field_of_owning_element_matches_the_for_alias(self):
        self.compare(OWNING + OWNING_FIELD, 503 * 10 + 7 + 2 * 100000)

    def test_owning_element_projections_stay_read_only(self):
        self.reject(OWNING + 'fn f(rows: ref Buffer(Row)) { rows[0].inner=Inner{x:1,y:1} }', ('E110',))
        self.reject(OWNING + 'fn f(rows: ref Buffer(Row)) { for r in rows { r.inner.x=1 } }', ('E110',))


if __name__ == '__main__':
    unittest.main()
