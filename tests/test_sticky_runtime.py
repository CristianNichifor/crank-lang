"""Sticky buffer_push and verify at run time, on every backend."""
from pathlib import Path
import tempfile
import unittest

from backend import build
from direct_wasm import build as build_direct
from frontend import Checker, Fault
from runtime import Interpreter
import test_arena_domains as helpers

SOURCE = '''
type Box { items: Buffer(u32) }
fn note(n: usize) {}
fn fill(out: mut Buffer(u32), n: u32) { mut i:u32=0 while i<n { buffer_push(mut out,i+1) i=i+1 } }
fn sum(n: u32, cap: usize)->!usize {
    mut b=try buffer_reserve(u32,cap)
    fill(mut b,n)
    try b.verify()
    mut total:usize=0
    mut i:usize=0
    while i<b.len { total=total+(b[i] as usize) i=i+1 }
    return total
}
fn header(n: u32, cap: usize)->!usize {
    mut b=try buffer_reserve(u32,cap)
    fill(mut b,n)
    let seen=b.len*10+buffer_capacity(b)
    b.verify() catch note(0)
    return seen
}
fn mixed(n: u32, cap: usize)->!usize {
    mut b=try buffer_reserve(u32,cap)
    fill(mut b,n)
    try buffer_push(mut b,9 as u32)
    try b.verify()
    return b.len
}
fn nested(n: usize, cap: usize)->!usize {
    mut outer=try buffer_reserve(Box,cap)
    mut i:usize=0
    while i<n {
        mut inner=try buffer_reserve(u32,2)
        buffer_push(mut inner,7 as u32)
        try Verify.verify(inner)
        buffer_push(mut outer,Box{items:move inner})
        i=i+1
    }
    return live_allocations()*10+outer.len
}
type Node { left: u32, right: u32 }
fn build(nodes: mut Buffer(Node), depth: u32)->usize {
    let index=nodes.len
    buffer_push(mut nodes,Node{left:0,right:0})
    if depth>0 {
        let l=build(mut nodes,depth-1)
        nodes[index].left=l as u32
        nodes[index].right=(l+1) as u32
        nodes[index]=Node{left:l as u32,right:depth}
    }
    return index
}
fn tree(depth: u32, cap: usize)->!usize {
    mut nodes=try buffer_reserve(Node,cap)
    let root=build(mut nodes,depth)
    let seen=nodes.len
    try nodes.verify()
    return seen*100+(nodes[root].left as usize)*10+(nodes[root].right as usize)
}
fn run()-> !usize {
    let built=try tree(3,4)
    let short=tree(3,2) catch 9
    let none=tree(2,0) catch 4
    assert_eq(built,413)
    assert_eq(short,9)
    assert_eq(none,4)
    let ok=try sum(3,4)
    let exact=try sum(4,4)
    let full=sum(5,4) catch 7
    let empty=sum(1,0) catch 8
    let seen=try header(6,2)
    let legacy=mixed(3,2) catch 5
    let room=try mixed(1,2)
    let owned=try nested(4,2)
    return ok+exact*100+full*10000+empty*100000+seen*1000000+legacy*100000000+room*1000000000+owned*10000000000
}
export fn probe()->usize {return run() catch 0}
'''
EXPECTED = 6 + 10 * 100 + 7 * 10000 + 8 * 100000 + 22 * 1000000 + 5 * 100000000 + 2 * 1000000000 + 32 * 10000000000


class StickyRuntimeTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def setUp(self):
        self.saved, Checker.sticky_verify = Checker.sticky_verify, True

    def tearDown(self):
        Checker.sticky_verify = self.saved

    def test_push_failure_and_verify_agree_across_backends(self):
        self.compare(SOURCE, EXPECTED)

    def test_out_of_range_store_still_traps_when_not_failed(self):
        source = ('fn run()->!usize { mut b=try buffer_reserve(u32,2) buffer_push(mut b,1 as u32) '
                  'b[1]=5 as u32 try b.verify() return b.len } '
                  'export fn probe()->usize {return run() catch 0}')
        ir = self.compile(source)
        with self.assertRaises(Fault) as caught:
            Interpreter(ir, limit=2000000).run('probe')
        self.assertEqual(caught.exception.diagnostic.code, 'R004')
        # Native shares the C of the Clang Wasm build; a trap there ends the process.
        for engine in ('direct', 'clang'):
            with tempfile.TemporaryDirectory() as directory:
                if engine == 'direct': build_direct(ir, directory, wasm_memory_pages=3)
                else: build(ir, directory, target='wasm', optimize=True, wasm_memory_pages=3)
                self.assertEqual(self.execute(Path(directory), [('probe', [])]), [{'trap': True}])


if __name__ == '__main__':
    unittest.main()
