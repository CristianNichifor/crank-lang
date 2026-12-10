"""Verify typestate of sticky allocation: the static checks."""
import unittest
from pathlib import Path

from frontend import Checker, Fault, compile_source
from ir import lower

PREFIX = '''
type Node { left: u32, right: u32 }
type Pair { items: Buffer(u32), count: usize }
fn note(n: usize) {}
fn fill(out: mut Buffer(u32), n: u32) { mut i:u32=0 while i<n { buffer_push(mut out, i) i=i+1 } }
fn fill_checked(out: mut Buffer(u32), n: u32)->!void { fill(mut out, n) try buffer_verify(out) return }
fn first(items: mut Buffer(u32))->u32 { return items[0] }
fn store(items: mut Buffer(u32)) { items[0]=1 as u32 }
fn fill_pair(p: mut Pair) { buffer_push(mut p.items, 1 as u32) }
fn build(nodes: mut Buffer(Node), depth: u32)->usize {
    let index=nodes.len
    buffer_push(mut nodes, Node{left:0,right:0})
    if depth>0 { let l=build(mut nodes, depth-1) nodes[index].left=l as u32 }
    return index
}
'''
RUN = PREFIX + '''
fn run()->!usize {
    mut b=try buffer_reserve(u32,4)
    %s
}
export fn probe()->usize {return run() catch 0}
'''
LEGACY = '''
fn note(n: usize) {}
fn first(items: mut Buffer(u32))->u32 { return items[0] }
fn run()->!usize {
    mut b=try buffer_reserve(u32,4)
    %s
}
export fn probe()->usize {return run() catch 0}
'''

ACCEPT = {
    'verify before read': 'buffer_push(mut b,1 as u32) try buffer_verify(b) return b[0] as usize',
    'header and store unverified': 'buffer_push(mut b,1 as u32) let n=b.len+buffer_capacity(b) b[0]=2 as u32 try buffer_verify(b) return n',
    'callee leaves verified': 'try fill_checked(mut b,3) return b[0] as usize',
    'callee keeps state': 'store(mut b) return b[0] as usize',
    'branch join verified': 'if b.len==0 { buffer_push(mut b,1 as u32) try buffer_verify(b) } return b[0] as usize',
    'loop verifies in body': 'mut i:u32=0 while i<3 { buffer_push(mut b,i) try buffer_verify(b) i=i+b[0]+1 } return b.len',
    'move carries state': 'buffer_push(mut b,1 as u32) mut d=move b try buffer_verify(d) return d[0] as usize',
    'error return while unverified': 'buffer_push(mut b,1 as u32) let c=try buffer_reserve(u32,1) return c.len',
    'drop unverified': 'buffer_push(mut b,1 as u32) return 0',
    'defer header read': 'defer note(b.len) buffer_push(mut b,1 as u32) return 0',
    'recursion summary': 'mut t=try buffer_reserve(Node,8) let root=build(mut t,2) try buffer_verify(t) return t[root].left as usize',
    'field path': 'mut p=Pair{items: move b, count: 0} buffer_push(mut p.items,1 as u32) let n=p.count try buffer_verify(p.items) return n+(p.items[0] as usize)',
    'record passed mut': 'mut p=Pair{items: move b, count: 0} fill_pair(mut p) try buffer_verify(p.items) return p.items[0] as usize',
    'slab store then verify': 'mut s=try slab_reserve(Node,2) let id=slab_push(mut s,Node{left:1,right:2}) s[id].left=3 try slab_verify(s) return s[id].left as usize',
    'reset verifies': 'mut s=try slab_reserve(Node,2) let a=slab_push(mut s,Node{left:1,right:2}) slab_clear(mut s) let c=try slab_push(mut s,Node{left:1,right:2}) return s[c].left as usize',
    'poisoned then reset': 'mut s=try slab_reserve(Node,2) let a=slab_push(mut s,Node{left:1,right:2}) slab_verify(s) catch note(0) slab_clear(mut s) let c=try slab_push(mut s,Node{left:1,right:2}) return s[c].left as usize',
}
REJECT = {
    'read after push': ('buffer_push(mut b,1 as u32) return b[0] as usize', 'E280'),
    'read after call': ('fill(mut b,3) return b[0] as usize', 'E280'),
    'branch join': ('if b.len==0 { buffer_push(mut b,1 as u32) } return b[0] as usize', 'E280'),
    'match-free else join': ('if b.len==0 { buffer_push(mut b,1 as u32) try buffer_verify(b) } else { buffer_push(mut b,2 as u32) } return b[0] as usize', 'E280'),
    'loop fixpoint': ('mut i:u32=0 mut x:u32=0 while i<3 { if b.len>0 {x=b[0]} buffer_push(mut b,i) i=i+1 } return x as usize', 'E280'),
    'break keeps unverified': ('mut i:u32=0 while i<3 { buffer_push(mut b,i) if i==1 {break} try buffer_verify(b) i=i+1 } return b[0] as usize', 'E280'),
    'compound store': ('try buffer_push(mut b,1 as u32) buffer_push(mut b,2 as u32) b[0]+=1 as u32 return 0', 'E280'),
    'pop': ('buffer_push(mut b,1 as u32) let x=try buffer_pop(mut b) return x as usize', 'E280'),
    'iteration': ('buffer_push(mut b,1 as u32) mut n:usize=0 for x in b { n=n+1 } return n', 'E280'),
    'view': ('buffer_push(mut b,1 as u32) let v=b[0..1] return v.len', 'E280'),
    'defer read': ('defer note(b[0] as usize) buffer_push(mut b,1 as u32) return 0', 'E280'),
    'defer read on error return': ('try buffer_push(mut b,0 as u32) defer note(b[0] as usize) buffer_push(mut b,1 as u32) let c=try buffer_reserve(u32,1) try buffer_verify(b) return c.len', 'E280'),
    'recursion summary': ('mut t=try buffer_reserve(Node,8) let root=build(mut t,2) return t[root].left as usize', 'E280'),
    'field path': ('mut p=Pair{items: move b, count: 0} buffer_push(mut p.items,1 as u32) return p.items[0] as usize', 'E280'),
    'record passed mut': ('mut p=Pair{items: move b, count: 0} fill_pair(mut p) return p.items[0] as usize', 'E280'),
    'verify names its container': ('try slab_verify(b) return 0', 'E247'),
    'write into an element': ('mut outer=try buffer_reserve(Pair,1) try buffer_push(mut outer, Pair{items: move b, count: 0}) buffer_push(mut outer[0].items,1 as u32) return 0', 'E282'),
    'write through an iteration': ('mut outer=try buffer_reserve(Pair,1) try buffer_push(mut outer, Pair{items: move b, count: 0}) for mut x in outer { buffer_push(mut x.items,1 as u32) } return 0', 'E282'),
    'slab read': ('mut s=try slab_reserve(Node,2) let id=slab_push(mut s,Node{left:1,right:2}) return s[id].left as usize', 'E280'),
    'error path of a call': ('fill_checked(mut b,3) catch note(0) return b[0] as usize', 'E280'),
    'callee reads first': ('buffer_push(mut b,1 as u32) return first(mut b) as usize', 'E281'),
    'callee reads first in defer': ('defer store(mut b) buffer_push(mut b,1 as u32) return first(mut b) as usize', 'E281'),
    'stored in a record': ('buffer_push(mut b,1 as u32) let p=Pair{items: move b, count: 0} return p.count', 'E282'),
    'poisoned read': ('buffer_push(mut b,1 as u32) buffer_verify(b) catch note(0) return b[0] as usize', 'E284'),
    'poisoned header': ('buffer_push(mut b,1 as u32) buffer_verify(b) catch note(0) return b.len', 'E284'),
    'poisoned write': ('buffer_push(mut b,1 as u32) buffer_verify(b) catch note(0) buffer_push(mut b,2 as u32) return 0', 'E284'),
}
TREE = '''
enum Child { None, Some(Id(Node)) }
type Node { left: Child, right: Child }
fn note(n: usize) {}
fn build(nodes: mut Slab(Node), depth: i32) -> Id(Node) {
    let id = slab_push(mut nodes, Node {left: Child.None(), right: Child.None()})
    if depth > 0 {
        let left = build(mut nodes, depth - 1)
        let right = build(mut nodes, depth - 1)
        nodes[id].left = Child.Some(left)
        nodes[id].right = Child.Some(right)
    }
    return id
}
fn check(nodes: mut Slab(Node), id: Id(Node)) -> i64 {
    let node = nodes[id]
    match node.left {
        Child.None { return 1 }
        Child.Some(left) {
            match node.right {
                Child.None { return 1 }
                Child.Some(right) { return 1 + check(mut nodes, left) + check(mut nodes, right) }
            }
        }
    }
}
fn extend(nodes: mut Slab(Node), link: Child) -> usize {
    match link {
        Child.None { let id = slab_push(mut nodes, Node {left: Child.None(), right: Child.None()}) }
        Child.Some(id) { note(0) }
    }
    return nodes.len
}
fn tree_check(depth: i32) -> !i64 {
    mut nodes = try slab_reserve(Node, 64)
    let root = build(mut nodes, depth)
    %s
}
export fn probe() -> i64 { return tree_check(3) catch 0 }
'''
PROGRAMS = {
    'tree read before verify': (TREE % 'return check(mut nodes, root)', 'E281'),
    'match arm join': (TREE % 'try slab_verify(nodes) let n = extend(mut nodes, Child.None()) return check(mut nodes, root)', 'E281'),
    'tree verified': (TREE % 'try slab_verify(nodes) return check(mut nodes, root)', 'E289'),
    'export verifies': (PREFIX + 'export fn grow(out: mut Buffer(u32))->!void { buffer_push(mut out,1 as u32) try buffer_verify(out) return }', None),
    'returned unverified': (PREFIX + 'fn make()->!Buffer(u32) { mut b=try buffer_reserve(u32,1) buffer_push(mut b,1 as u32) return move b }\n'
                            'fn use()->!usize { let b=try make() return b.len }\nexport fn probe()->usize { return use() catch 0 }', 'E282'),
    'export leaves unverified': (PREFIX + 'export fn grow(out: mut Buffer(u32)) { buffer_push(mut out,1 as u32) }', 'E283'),
}


def codes(source, sticky=True):
    saved, Checker.sticky_verify = Checker.sticky_verify, sticky
    try:
        program, parser, checker, diagnostics = compile_source(source)
        if not diagnostics:
            try: lower(checker)
            except Fault as fault: diagnostics = [fault.diagnostic]
    finally: Checker.sticky_verify = saved
    return [d.code for d in diagnostics]


class StickyVerify(unittest.TestCase):
    def test_accepts_verified_reads(self):
        # Buffer forms are lowered; E289 stops the accepted slab forms until the scratch element exists.
        for name, body in ACCEPT.items():
            with self.subTest(name=name):
                self.assertEqual(codes(RUN % body), ['E289'] if 'slab_' in RUN % body else [])

    def test_rejects_each_rule(self):
        for name, (body, code) in REJECT.items():
            with self.subTest(name=name):
                self.assertEqual(codes(RUN % body), [code])
        for name, (source, code) in PROGRAMS.items():
            with self.subTest(name=name):
                self.assertEqual(codes(source), [code] if code else [])

    def test_fallible_forms_are_unchanged(self):
        source = LEGACY % 'try buffer_push(mut b,1 as u32) buffer_push(mut b,2 as u32) catch note(0) return first(mut b) as usize'
        self.assertEqual(codes(source), [])
        self.assertEqual(codes(source, sticky=False), [])

    def test_sticky_forms_need_the_flag(self):
        self.assertEqual(codes(LEGACY % 'buffer_push(mut b,1 as u32) return 0', sticky=False), ['E151'])
        self.assertEqual(codes(LEGACY % 'try buffer_verify(b) return 0', sticky=False), ['E101'])
        self.assertEqual(codes(LEGACY % 'try buffer_verify(b) return 0'), [])

    def test_existing_programs_pass_under_the_flag(self):
        root = Path(__file__).resolve().parent.parent
        for path in sorted((root / 'benchmarks').rglob('main_slab.uni')) + sorted((root / 'benchmarks').rglob('binary-trees/**/main.uni')):
            with self.subTest(path=path.name):
                self.assertEqual(codes(path.read_text()), [])


if __name__ == '__main__':
    unittest.main()
