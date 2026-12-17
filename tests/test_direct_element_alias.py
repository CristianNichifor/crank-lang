"""Immutable elements of shared slice parameters are bound in place."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
import test_arena_domains as helpers
from test_wasm_stable_views import copy_counts

ELEMENTS = '''
type Node { left: usize, right: usize }
type Padded { tag: u8, value: u32 }
impl Equal for Padded from fields
fn check(nodes:[]Node,index:usize)->i64 {
    let node=nodes[index]
    if node.left==0 {return 1}
    return 1+check(nodes,node.left)+check(nodes,node.right)
}
fn rows(grid:[][2]u8,index:usize)->i32 {let row=grid[index] return row[0] as i32*10+row[1] as i32}
fn rewrite(nodes:mut []Node)->usize {
    let before=nodes[0]
    nodes[0].left=40
    return before.left*100+nodes[0].left
}
fn shadow(nodes:[]Node)->usize {
    mut copy=nodes[1]
    copy.left+=5
    return copy.left*100+nodes[1].left
}
fn same(a:Padded,b:Padded)->bool {return a==b}
export extern "C" fn probe()->i64 {
    let nodes=[5]Node{Node{left:1,right:4},Node{left:2,right:3},Node{left:0,right:0},Node{left:0,right:0},Node{left:0,right:0}}
    let grid=[2][2]u8{[2]u8{1,2},[2]u8{6,7}}
    mut owned=[2]Node{Node{left:7,right:8},Node{left:3,right:0}}
    assert_equal(rows(view(grid),1),67)
    assert_equal(rewrite(mut owned),740)
    assert_equal(shadow(view(owned)),803)
    assert_equal(same(Padded{tag:1,value:2},Padded{tag:1,value:2}),true)
    return check(view(nodes),0)*1000+(owned[0].left as i64)
}
export extern "C" fn bounds()->i64 {let nodes=[1]Node{Node{left:0,right:0}} return check(view(nodes),1)}
'''


class ElementAliasTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_aliased_elements_agree_across_backends(self):
        self.compare(ELEMENTS, 5040)

    def test_copied_elements_produce_identical_results(self):
        ir = self.compile(ELEMENTS)
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(MemoryEmitter, 'element_alias', lambda *args: False):
            build_direct(ir, temporary)
            self.assertEqual(self.execute(Path(temporary), [('probe', [])]), [{'value': '5040'}])

    def test_aliased_element_bounds_still_trap(self):
        ir = self.compile(ELEMENTS)
        with self.assertRaises(Fault): Interpreter(ir).run('bounds')
        with tempfile.TemporaryDirectory() as temporary:
            build_direct(ir, temporary)
            self.assertEqual(self.execute(Path(temporary), [('bounds', []), ('probe', [])]),
                             [{'trap': True}, {'value': '5040'}])

    def test_only_immutable_bindings_of_shared_slices_alias(self):
        ir = self.compile(ELEMENTS)
        names = ('check', 'rows', 'rewrite', 'shadow')
        counts = copy_counts(ir, names)
        with patch.object(MemoryEmitter, 'element_alias', lambda *args: False):
            conservative = copy_counts(ir, names)
        copies = lambda found: {name: found[name].get('memory.copy', 0) for name in names}
        # A snapshot and a binding copy per element read; a mutable slice
        # parameter and a mutable binding keep both. A two-byte row moves as
        # one load and one store, never as memory.copy.
        self.assertEqual(copies(conservative), {'check': 2, 'rows': 0, 'rewrite': 3, 'shadow': 2})
        self.assertEqual(copies(counts), {'check': 0, 'rows': 0, 'rewrite': 3, 'shadow': 2})
        self.assertEqual(counts['check']['frame_bytes'], 0)


if __name__ == '__main__': unittest.main()
