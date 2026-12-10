"""Slab(T) and Id(T): append-only stores indexed by typed ids, on every backend."""
import unittest

import subprocess
import sys
import tempfile
from pathlib import Path

from frontend import Fault, compile_source

from test_arena_domains import Interpreter, build, build_direct, native_call

import test_arena_domains as helpers

SLAB = '''
type Node { left: u32, right: u32 }
fn fill(nodes: mut Slab(Node), n: u32)->!Id(Node) {
    mut last=try slab_push(mut nodes,Node{left:0,right:0})
    mut i:u32=1
    while i<n { last=try slab_push(mut nodes,Node{left:i,right:i*2}) i=i+1 }
    return last
}
fn run()->!usize {
    mut nodes=try slab_reserve(Node,4)
    let last=try fill(mut nodes,3)
    nodes[last].left=7
    let first=try slab_push(mut nodes,Node{left:5,right:6})
    mut full:usize=0
    let extra=slab_push(mut nodes,Node{left:9,right:9}) catch first
    if extra==first {full=1}
    let before=nodes.len
    let seen=(nodes[last].left as usize)+(nodes[last].right as usize)*10+(nodes[first].left as usize)*100
    slab_clear(mut nodes)
    let again=try slab_push(mut nodes,Node{left:1,right:2})
    return seen+id_index(last)*1000+id_index(first)*10000+before*100000+full*1000000
        +nodes.len*10000000+id_index(again)*100000000+(nodes[again].right as usize)*1000000000
}
export fn probe()->usize {return run() catch 0}
'''
STALE = '''
fn run()->!usize {
    mut items=try slab_reserve(u32,2)
    let a=try slab_push(mut items,3 as u32)
    let b=try slab_push(mut items,4 as u32)
    slab_clear(mut items)
    let c=try slab_push(mut items,5 as u32)
    return (items[b] as usize)+id_index(a)+id_index(c)
}
export fn probe()->usize {return run() catch 0}
'''
TREE = '''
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
fn check(nodes: mut Slab(Node), id: Id(Node)) -> usize {
    match nodes[id].left {
        Child.None { return 1 }
        Child.Some(left) {
            match nodes[id].right {
                Child.None { return 1 }
                Child.Some(right) { return 1 + check(mut nodes, left) + check(mut nodes, right) }
            }
        }
    }
}
fn run()->!usize {
    mut nodes=try slab_reserve(Node,64)
    let root=try build(mut nodes,4)
    return check(mut nodes,root)+nodes.len*1000
}
export fn probe()->usize {return run() catch 0}
'''
PREFIX = 'fn run()->!usize { mut s=try slab_reserve(u32,2) let a=try slab_push(mut s,1 as u32) '


class SlabTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_push_index_clear_and_full_agree_across_backends(self):
        expected = 7 + 4 * 10 + 5 * 100 + 2 * 1000 + 3 * 10000 + 4 * 100000 + 1000000 + 10000000 + 2 * 1000000000
        self.compare(SLAB, expected)

    def test_node_links_itself_through_ids(self):
        # Id(Node) is fixed-size, so Node is not a recursive value type (E121).
        self.compare(TREE, 31 + 31 * 1000)

    def test_stale_id_is_still_bounds_checked(self):
        # Brand analysis is not implemented yet, so slab[id] keeps its check.
        ir = self.compile(STALE)
        with self.assertRaises(Fault) as caught:
            Interpreter(ir, limit=2000000).run('probe')
        self.assertEqual(caught.exception.diagnostic.code, 'R004')
        with tempfile.TemporaryDirectory() as directory:
            build(ir, directory, target='native', optimize=True)
            # The native trap ends the process, so it runs in a child.
            child = subprocess.run(
                [sys.executable, '-c', 'import sys; sys.path[:0]=sys.argv[2:]\n'
                 'from test_arena_domains import native_call; native_call(sys.argv[1], "probe", [])',
                 directory, *sys.path], capture_output=True)
            self.assertLess(child.returncode, 0)
        for engine in ('direct', 'clang'):
            with tempfile.TemporaryDirectory() as directory:
                if engine == 'direct':
                    build_direct(ir, directory, wasm_memory_pages=3)
                else:
                    build(ir, directory, target='wasm', optimize=True, wasm_memory_pages=3)
                try:
                    outcome = self.execute(Path(directory), [('probe', [])])
                except Exception:
                    continue
                self.assertNotIn('value', outcome[0], engine)

    def test_ids_are_not_numbers(self):
        for body, code in (
                ('return s[0]', 'E240'),
                ('let b=try buffer_reserve(u32,1) return b[a] as usize', 'E240'),
                ('return (a as usize)', 'E249'),
                ('let b:Id(u32)=1 return 0', 'E103'),
                ('return id_index(a+a)', 'E249'),
                ('try buffer_push(mut s,1 as u32) return 0', 'E247'),
                ('let o=try slab_reserve(str,1) return 0', 'E246'),
                ('mut b=try buffer_reserve(u32,1) slab_clear(mut b) return 0', 'E247'),
                ('return id_index(1 as u32)', 'E248'),
                ('print(a) return 0', 'E249'),
                ('let c=try clone(s) return c.len', 'E243'),
                ('return buffer_capacity(s)', 'E247'),
                ('let v=s[0..1] return v.len', 'E243')):
            with self.subTest(body=body):
                diagnostics = [d for part in compile_source(PREFIX + body + ' }') if isinstance(part, list)
                               for d in part if hasattr(d, 'code')]
                self.assertIn(code, [d.code for d in diagnostics])


if __name__ == '__main__': unittest.main()
