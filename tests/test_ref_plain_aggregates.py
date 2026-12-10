"""Plain aggregates copied out of ref places, on every backend; owners stay E122."""
import unittest

import test_arena_domains as helpers

TYPES = '''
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
fn run()->!usize {
    mut ps=try buffer_reserve(P,2)
    try buffer_push(mut ps,P{a:1,inner:Inner{x:2,y:3},arr:[2]u8{4,5},tag:Tag.None()})
    try buffer_push(mut ps,P{a:6,inner:Inner{x:7,y:8},arr:[2]u8{9,2},tag:Tag.Some(3)})
    let copied=whole(ps,1)
    let kept=(ps[1].a as usize)+(ps[1].inner.y as usize)
    let one=ps[0]
    return copied+kept*10000000+field(one)*1000000000
}
export fn probe()->usize {return run() catch 0}
'''
BUFFER_EXPECTED = 106 + 9 * 1000 + 8 * 10000 + 2 * 100000 + 3 * 1000000 + 14 * 10000000 + 42 * 1000000000
SLAB = '''
enum Child { None, Some(Id(Node)) }
type Node { left: Child, right: Child }
fn build(nodes: mut Slab(Node), depth: i32) -> !Id(Node) {
    let id = try slab_push(mut nodes, Node {left: Child.None(), right: Child.None()})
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
fn run()->!usize {
    mut nodes=try slab_reserve(Node,31)
    let root=try build(mut nodes,4)
    return check(nodes,root)+nodes.len*1000
}
export fn probe()->usize {return run() catch 0}
'''
OWNING = '''
type Inner { x: i32, y: i32 }
type Row { id: i32, inner: Inner, bytes: Buffer(u8) }
type Wrap { row: Row, inner: Inner }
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
                # A plain field of an owning element keeps the scalar-only rule.
                'fn f(rows: ref Buffer(Row))->i32 { let i=rows[0].inner return i.x }',
                'fn f(row: ref Row)->usize { let b=row.bytes return b.len }',
                'fn f(wrap: ref Wrap)->i32 { let r=wrap.row return r.id }',
                'fn take(row: Row) {} fn f(wrap: ref Wrap) { take(wrap.row) }'):
            with self.subTest(function=function):
                self.reject(OWNING + function, ('E122',))

    def test_plain_field_beside_an_owner_copies_out_of_ref_record(self):
        self.compile(OWNING + 'fn f(wrap: ref Wrap)->i32 { let i=wrap.inner return i.x+wrap.row.inner.y }')


if __name__ == '__main__':
    unittest.main()
