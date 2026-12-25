"""Slab(T) and Id(T): append-only stores indexed by typed ids, on every backend."""
import re
import unittest

import subprocess
import sys
import tempfile
from pathlib import Path

from crank_lang.frontend.frontend import Fault, Ty, compile_source, niche_tag, NICHE_EMPTY
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.shared.backend_layouts import BackendLayouts
from crank_lang.backends.direct_wasm import wasm_allocator

from test_arena_domains import Interpreter, build, build_direct
from test_checked_mul64_differential import subprocess_outcomes

import test_arena_domains as helpers

ROOT = Path(__file__).resolve().parents[1]
SLAB = '''
import "base:mem"
pub error Error { include mem.Error, include mem.SlabError }
type Node { left: u32, right: u32 }
fn fill(nodes: mut Slab(Node), n: u32)->Error!Id(Node) {
    mut last=try slab_push(mut nodes,Node{left:0,right:0})
    mut i:u32=1
    while i<n { last=try slab_push(mut nodes,Node{left:i,right:i*2}) i=i+1 }
    return last
}
fn run()->Error!usize {
    mut heap = system_allocator()
    mut nodes=try slab_reserve(Node,mut heap,4)
    let last=try fill(mut nodes,3)
    nodes[last].left=7
    let first=try slab_push(mut nodes,Node{left:5,right:6})
    mut full:usize=0
    let extra=slab_push(mut nodes,Node{left:9,right:9}) catch first
    if extra==first {full=1}
    let before=nodes.len
    let seen=(nodes[last].left as usize)+(nodes[last].right as usize)*10+(nodes[first].left as usize)*100
        +id_index(last)*1000+id_index(first)*10000
    slab_clear(mut nodes)
    let again=try slab_push(mut nodes,Node{left:1,right:2})
    return seen+before*100000+full*1000000
        +nodes.len*10000000+id_index(again)*100000000+(nodes[again].right as usize)*1000000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
STALE = '''
import "base:mem"
pub error Error { include mem.Error, include mem.SlabError }
fn run()->Error!usize {
    mut heap = system_allocator()
    mut items=try slab_reserve(u32,mut heap,2)
    let a=try slab_push(mut items,3 as u32)
    let b=try slab_push(mut items,4 as u32)
    slab_clear(mut items)
    let c=try slab_push(mut items,5 as u32)
    return (items[b] as usize)+id_index(a)+id_index(c)
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
TREE = '''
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
fn run()->Error!usize {
    mut heap = system_allocator()
    mut nodes=try slab_reserve(Node,mut heap,64)
    let root=try build(mut nodes,4)
    return check(mut nodes,root)+nodes.len*1000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
READERS = '''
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
fn count(nodes: ref Slab(Node), id: Id(Node)) -> usize {
    let node = nodes[id]
    match node.left {
        Child.None { return 1 }
        Child.Some(left) {
            match node.right {
                Child.None { return 1 }
                Child.Some(right) { return 1 + count(nodes, left) + count(nodes, right) }
            }
        }
    }
}
fn sum(items: ref Buffer(usize), at: usize) -> usize {
    if at >= items.len { return 0 }
    return items[at] + sum(items, at + 1)
}
fn element(items: ref Buffer(usize), at: usize) -> usize { return items[at] }
fn size(part: []usize) -> usize { return part.len }
fn viewed(items: ref Buffer(usize)) -> usize { return size(view(items)) }
fn room(items: ref Buffer(usize)) -> usize { return buffer.capacity(items) }
fn forwarded(items: ref Buffer(usize), at: usize) -> usize {
    if at > 0 { return forwarded(items, at - 1) }
    return room(items) + element(items, at)
}
fn many(items: ref Buffer(usize), a: usize, b: usize, c: usize, d: usize, e: usize) -> usize {
    return items[a] + items[b] + items[c] + items[d] + items[e]
}
fn run() -> Error!usize {
    mut heap = system_allocator()
    mut nodes = try slab_reserve(Node, mut heap, 64)
    let root = try build(mut nodes, 4)
    mut items = try buffer.reserve(usize, mut heap, 3)
    try buffer.push(mut items, 3)
    try buffer.push(mut items, 5)
    return count(nodes, root) + sum(items, 0) * 100 + element(items, 1) * 10000 + viewed(items) * 100000
        + forwarded(items, 2) * 1000000 + many(items, 0, 1, 0, 1, 0) * 10000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
GRAPH = '''
import "base:mem"
pub error Error { include mem.Error, include mem.SlabError }
enum Link { None, Some(Id(Item)) }
type Item { value: u32, next: Link }
fn prepend(items: mut Slab(Item), head: Link, value: u32)->Error!Link {
    let id=try slab_push(mut items,Item{value:value,next:head})
    return Link.Some(id)
}
fn total(items: mut Slab(Item), head: Link)->usize {
    mut sum:usize=0
    mut at=head
    mut going=true
    while going {
        match at {
            Link.None { going=false }
            Link.Some(id) { sum=sum*3+(items[id].value as usize) at=items[id].next }
        }
    }
    return sum
}
fn bump(items: mut Slab(Item), id: Id(Item)) { items[id].value=items[id].value+1 }
fn run()->Error!usize {
    mut heap = system_allocator()
    mut evens=try slab_reserve(Item,mut heap,8)
    mut odds=try slab_reserve(Item,mut heap,3)
    mut even=Link.None
    mut odd=Link.None
    mut i:u32=0
    mut dropped:usize=0
    while i<10 {
        if i%2==0 { even=try prepend(mut evens,even,i) }
        else { odd=prepend(mut odds,odd,i) catch odd if odds.len==3 and i>5 {dropped=dropped+1} }
        i=i+1
    }
    let first=try slab_push(mut evens,Item{value:40,next:even})
    bump(mut evens,first)
    evens[first].next=Link.Some(first)
    let cycle=evens[first].next
    mut hops:usize=0
    match cycle { Link.None {} Link.Some(id) { hops=(evens[id].value as usize) } }
    mut late=Link.None
    mut round:usize=0
    while round<2 {
        match late { Link.None {} Link.Some(id) { hops=hops+(evens[id].value as usize)-41 } }
        late=cycle
        round=round+1
    }
    return total(mut evens,even)+total(mut odds,odd)*1000+hops*100000+dropped*10000000+evens.len*100000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
GRAPH_EXPECTED = (((((8 * 3 + 6) * 3 + 4) * 3 + 2) * 3 + 0) + ((5 * 3 + 3) * 3 + 1) * 1000
                  + 41 * 100000 + 2 * 10000000 + 6 * 100000000)
PREFIX = 'import "base:mem"\nerror Error { include mem.Error, include mem.SlabError }\nfn run()->Error!usize { mut heap = system_allocator() mut s=try slab_reserve(u32,mut heap,2) let a=try slab_push(mut s,1 as u32) '


class SlabTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_push_index_clear_and_full_agree_across_backends(self):
        expected = 7 + 4 * 10 + 5 * 100 + 2 * 1000 + 3 * 10000 + 4 * 100000 + 1000000 + 10000000 + 2 * 1000000000
        self.compare(SLAB, expected)

    def test_slab_push_bound_with_forwarded_allocators(self):
        source = '''
import "base:mem"
error Error { include mem.Error, include mem.ArenaError, include mem.SlabError }

fn push(items: mut Slab(u8), value: u8) -> mem.SlabError!usize {
    let id = try slab_push(mut items, value)
    return id_index(id)
}

fn check(space: mut Allocator) -> Error!usize {
    mut empty = try slab_reserve(u8, mut space, 0)
    assert_equal(push(mut empty, 3) catch 9, 9)
    assert_equal(empty.len, 0)
    mut items = try slab_reserve(u8, mut space, 2)
    assert_equal(try push(mut items, 7), 0)
    let last = try slab_push(mut items, 11 as u8)
    assert_equal(push(mut items, 13) catch 9, 9)
    assert_equal(items.len, 2)
    assert_equal(items[last], 11 as u8)
    return id_index(last)
}

fn run() -> Error!usize {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    return try check(mut heap) + try check(mut space)
}

export extern "C" fn probe() -> usize { return run() catch 0 }
'''
        self.compare(source, 2)
        with tempfile.TemporaryDirectory() as directory:
            build(self.compile(source), directory, target='native', optimize=False)
            self.assertEqual(helpers.native_probes(directory), [2] * 3)

    def test_node_links_itself_through_ids(self):
        # Id(Node) is fixed-size, so Node is not a recursive value type (E121).
        self.compare(TREE, 31 + 31 * 1000)

    def test_branching_recursion_propagates_slab_full_after_a_successful_child(self):
        source = TREE.split("fn run()", 1)[0] + """
fn run() -> Error!usize {
    mut heap = system_allocator()
    mut nodes = try slab_reserve(Node, mut heap, 5)
    let id = try slab_push(mut nodes, Node { left: Child.None, right: Child.None })
    let root = build(mut nodes, 2) catch |code| {
        assert_equal(error_name(code), "Error.SlabFull")
        assert_equal(nodes.len, 5)
        return check(mut nodes, id) + nodes.len * 1000
    }
    return check(mut nodes, root)
}
export extern "C" fn probe() -> usize { return run() catch 0 }
"""
        self.compare(source, 5001)

    def test_readers_take_data_and_length_unless_they_need_the_descriptor(self):
        self.compare(READERS, 31 + 8 * 100 + 5 * 10**4 + 2 * 10**5 + 6 * 10**6 + 19 * 10**7)
        with tempfile.TemporaryDirectory() as directory:
            build(self.compile(READERS), directory, target='native', optimize=False)
            c = re.sub(r'(?m)^#line .*\n', '', (Path(directory) / 'module.c').read_text())
        for name, by_words in (('count', True), ('sum', True), ('element', True), ('viewed', True),
                               ('room', False), ('forwarded', False), ('many', False)):
            with self.subTest(name=name):
                signature = re.search(rf'u_function_{name}_\w+\((.*?)\);', c).group(1)
                self.assertEqual('uni_u64 len_' in signature, by_words, signature)
        for name, preserves_registers in (('build', False), ('count', True), ('sum', False), ('element', False),
                                            ('forwarded', False)):
            with self.subTest(name=name):
                signatures = re.findall(rf"(?m)^static inline [^\n]* u_function_{name}_\w+\([^\n]*\);?$", c)
                self.assertEqual(len(signatures), 2)
                self.assertTrue(all(('UNI_PRESERVE_RECURSIVE ' in signature) == preserves_registers
                                    for signature in signatures))
        # The buffer readers keep their checks against the length they were given.
        for name in ('sum', 'element'):
            body = re.search(rf'u_function_{name}_\w+\([^;]*\)\n\{{.*?\n\}}', c, re.S).group(0)
            self.assertRegex(body, r'uni_index\([^\n]*\(arg_items\)\.len')

    def test_a_task_passes_data_and_length_to_its_reader(self):
        source = '''
import "base:mem"
error Error { include mem.Error, include task.Error }
fn sum(items: ref Buffer(usize), at: usize) -> usize {
    if at >= items.len { return 0 }
    return items[at] + sum(items, at + 1)
}
fn run() -> Error!usize {
    mut heap = system_allocator()
    mut items = try buffer.reserve(usize, mut heap, 2)
    try buffer.push(mut items, 3)
    try buffer.push(mut items, 5)
    mut total: usize = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn tasks, sum(items, 0)
        let b = try spawn tasks, sum(items, 1)
        total = try task.join(move a) + try task.join(move b)
    }
    return total
}
fn main() -> Error!void { print(try run()) }
'''
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            (directory / 'main.crk').write_text(source)
            for threads in ((), ('--threads', '4')):
                with self.subTest(threads=threads):
                    out = directory / f'out{len(threads)}'
                    subprocess.run([sys.executable, ROOT / 'crank', 'build', directory / 'main.crk', '--target', 'native',
                                    *threads, '-o', out], check=True, capture_output=True, cwd=ROOT)
                    run = subprocess.run([out / host_target().program_name], check=True, capture_output=True)
                    self.assertEqual(run.stdout, b'13\n')

    def test_a_bare_id_enum_is_no_c_union(self):
        # A union member may alias the slab's data pointer, which each store would then reload.
        with tempfile.TemporaryDirectory() as directory:
            build(self.compile(TREE), directory, target='native', optimize=False)
            c = (Path(directory) / 'module.c').read_text()
        self.assertRegex(c, r'typedef struct \{ struct \{ uni_u32 v_2; \} payload; \} uni_type_\w+;')
        self.assertNotRegex(c, r'union \{ uni_u32 v_2; \}')

    def test_element_past_the_length_still_traps(self):
        source = READERS.replace('element(items, 1) * 10000', 'element(items, 2) * 10000')
        self.assertNotEqual(source, READERS)
        with tempfile.TemporaryDirectory() as directory:
            build(self.compile(source), directory, target='native', optimize=True)
            expected = [{'trap': True}]
            self.assertEqual(subprocess_outcomes(Path(directory), [('probe', ())], expected), expected)

    reject = helpers.ArenaDomainTests.reject

    def test_stale_id_after_clear_is_rejected(self):
        # H4: slab_clear ends the brand, so the id never reaches the unchecked index.
        self.reject(STALE, ('E242',))

    def test_brand_rules_reject(self):
        two = ('import "base:mem"\npub error Error { include mem.Error, include mem.SlabError }\nfn run()->Error!usize { mut heap = system_allocator() mut s=try slab_reserve(u32,mut heap,2) mut t=try slab_reserve(u32,mut heap,2) '
               'let a=try slab_push(mut s,1 as u32) let b=try slab_push(mut t,2 as u32) ')
        link = ('import "base:mem"\npub error Error { include mem.Error, include mem.SlabError }\nenum Child { None, Some(Id(Node)) }\ntype Node { next: Child }\n'
                'fn run()->Error!usize { mut heap = system_allocator() mut s=try slab_reserve(Node,mut heap,2) mut t=try slab_reserve(Node,mut heap,2) '
                'let a=try slab_push(mut s,Node{next:Child.None}) let b=try slab_push(mut t,Node{next:Child.None}) ')
        tail = '\nexport extern "C" fn probe()->usize {return run() catch 0}\n'
        cases = (
            (two + 'return t[a] as usize }', 'E240'),
            (two + 'mut c=a if s.len>1 {c=b} return s[c] as usize }', 'E240'),
            ('fn pick(s: mut Slab(u32), t: mut Slab(u32), a: Id(u32))->usize { return (s[a] as usize)+(t[a] as usize) }\n'
             + two + 'return pick(mut s,mut t,a) }', 'E240'),
            ('fn get(s: mut Slab(u32), a: Id(u32))->usize { return s[a] as usize }\n' + two + 'return get(mut t,a) }', 'E240'),
            (link + 's[a].next=Child.Some(b) return 0 }', 'E241'),
            (link + 'let c=try slab_push(mut s,Node{next:Child.Some(b)}) return 0 }', 'E241'),
            ('fn wipe(s: mut Slab(u32)) { slab_clear(mut s) }\n' + two + 'wipe(mut s) return s[a] as usize }', 'E242'),
            (two + 'mut n:usize=0 while n<2 { n=n+(s[a] as usize) slab_clear(mut s) } return n }', 'E242'),
            ('fn make()->Error!Id(u32) { mut heap = system_allocator() mut s=try slab_reserve(u32,mut heap,1) return try slab_push(mut s,1 as u32) }\n'
             + two + 'let c=try make() return 0 }', 'E242'),
            (two + 'mut c=a mut n:usize=0 while n<2 { mut u=try slab_reserve(u32,mut heap,1) if n==1 {n=n+(u[c] as usize)} '
             'c=try slab_push(mut u,1 as u32) n=n+1 } return n }', ('E240', 'E242')),
        )
        for source, code in cases:
            with self.subTest(source=source[-90:]):
                self.reject(source + tail, (code,) if isinstance(code, str) else code)

    def test_proven_indexes_lose_their_check_and_no_other(self):
        source = TREE.replace('return check(mut nodes,root)+nodes.len*1000',
                              'mut plain=try buffer.reserve(usize,mut heap,1) try buffer.push(mut plain,nodes.len)\n'
                              '    return check(mut nodes,root)+plain[0]*1000')
        ir = self.compile(source)
        seen = []

        def walk(node):
            if node.kind == 'index': seen.append((node.children[0].attrs['resolved'].size, node.attrs.get('proof')))
            for child in list(node.children) + list(node.attrs.get('body', ())) + list(node.attrs.get('else', ())):
                walk(child)
        for function in ir.functions.values():
            for node in function.children: walk(node)
        self.assertEqual(sorted(seen, key=str), sorted([('slab', 'slab-brand')] * 4 + [(None, None)], key=str))
        with tempfile.TemporaryDirectory() as directory:
            build(ir, directory, target='native', optimize=False)
            c = (Path(directory) / 'module.c').read_text()
        body = c[c.rindex('uni_index(uni_i64'):] if False else c
        calls = [line for line in body.splitlines() if 'uni_index(' in line and 'static' not in line and 'define' not in line]
        self.assertEqual(len(calls), 1, calls)
        self.assertNotIn('arg_nodes', calls[0])
        self.assertEqual(c.count('.data[(uni_u64)u_v_'), 4)
        # Only the slab push, inside its success arm, gets the bound. The
        # ordinary buffer push above may grow and keeps its original path.
        c = re.sub(r'(?m)^#line .*\n', '', c)
        self.assertEqual(c.count(' < UNI_ALLOCATION_LIMIT);'), 1)
        self.assertRegex(c, r'} else \{\s+(?:UNI_HIDDEN )?uni_usize (u_v_\d+) = (u_buffer_\d+)->len;\s+'
                            r'#ifndef __wasm__\s+UNI_ASSUME\(\1 < UNI_ALLOCATION_LIMIT\);\s+'
                            r'#endif\s+\2->data\[\1\] = ')
        # Direct Wasm: the same module built without the proof is larger by the four checks.
        sizes = []
        for proven in (True, False):
            other = self.compile(source)
            if not proven:
                def strip(node):
                    node.attrs.pop('proof', None)
                    for child in list(node.children) + list(node.attrs.get('body', ())) + list(node.attrs.get('else', ())):
                        strip(child)
                for function in other.functions.values():
                    for node in function.children: strip(node)
            with tempfile.TemporaryDirectory() as directory:
                build_direct(other, directory, wasm_memory_pages=3)
                sizes.append(sum(path.stat().st_size for path in Path(directory).glob('*.wasm')))
                self.assertEqual(self.execute(Path(directory), [('probe', [])])[0]['value'], str(31 + 31 * 1000))
        self.assertLess(sizes[0], sizes[1])
        self.compare(source, 31 + 31 * 1000)

    def test_verifier_rejects_an_unproven_unchecked_index(self):
        from crank_lang.ir.ir_verify import verify_ir
        for proof, slab in (('trust-me', True), ('slab-brand', False)):
            ir = self.compile(TREE.replace('return check(mut nodes,root)+nodes.len*1000',
                                           'mut plain=try buffer.reserve(usize,mut heap,1) try buffer.push(mut plain,nodes.len)\n'
                                           '    return check(mut nodes,root)+plain[0]*1000'))
            marked = []

            def mark(node):
                if node.kind == 'index' and (node.children[0].attrs['resolved'].size == 'slab') == slab and not marked:
                    node.attrs['proof'] = proof
                    marked.append(node)
                for child in list(node.children) + list(node.attrs.get('body', ())) + list(node.attrs.get('else', ())):
                    mark(child)
            for function in ir.functions.values():
                for node in function.children: mark(node)
            self.assertTrue(marked)
            with self.assertRaises(Exception) as caught:
                verify_ir(ir)
            self.assertIn('unchecked index without a recognised proof', str(caught.exception))

    def test_two_slabs_and_linked_ids_agree_across_backends(self):
        self.compare(GRAPH, GRAPH_EXPECTED)

    def test_ids_are_not_numbers(self):
        for body, code in (
                ('return s[0]', 'E240'),
                ('let b=try buffer.reserve(u32, mut heap,1) return b[a] as usize', 'E240'),
                ('return (a as usize)', 'E249'),
                ('let b:Id(u32)=1 return 0', 'E103'),
                ('return id_index(a+a)', 'E249'),
                ('try buffer.push(mut s,1 as u32) return 0', 'E247'),
                ('let o=try slab_reserve(ByteBuilder, mut heap,1) return 0', 'E246'),
                ('mut b=try buffer.reserve(u32, mut heap,1) slab_clear(mut b) return 0', 'E247'),
                ('return id_index(1 as u32)', 'E248'),
                ('print(a) return 0', 'E249'),
                ('let c=try clone(mut heap, s) return c.len', 'E243'),
                ('return buffer.capacity(s)', 'E247'),
                ('let v=s[0..1] return v.len', 'E243')):
            with self.subTest(body=body):
                diagnostics = [d for part in compile_source(PREFIX + body + ' }') if isinstance(part, list)
                               for d in part if hasattr(d, 'code')]
                self.assertIn(code, [d.code for d in diagnostics])

NICHE = '''
import "base:mem"
pub error Error { include mem.Error, include mem.SlabError, No = "no" }
enum Link { None, Some(Id(Item)) }
enum Back { At(Id(Item)), Absent }
enum Wide { None, Some(Id(Item)), Other }
enum Count { None, Some(u32) }
enum Ring { End, To(Id(Ring)) }
type Item { value: u32, next: Link, prev: Back }
type Pair { a: Link, b: Back }
fn pass(l: Link)->Link { return l }
fn wrap(l: Link, ok: bool)->Error!Link { if ok { return l } fail Error.No }
fn score(l: Link)->usize {
    match l { Link.None { return 7 } Link.Some(id) { return id_index(id)+10 } }
}
fn ring(r: Ring)->usize {
    match r { Ring.End { return 7 } Ring.To(id) { return id_index(id)+10 } }
}
fn back(b: Back)->usize {
    match b { Back.At(id) { return id_index(id)+20 } Back.Absent { return 3 } }
}
fn run()->Error!usize {
    mut heap = system_allocator()
    mut items=try slab_reserve(Item,mut heap,3)
    let zero=try slab_push(mut items,Item{value:1,next:Link.None,prev:Back.Absent})
    let one=try slab_push(mut items,Item{value:2,next:Link.Some(zero),prev:Back.At(zero)})
    let top=try slab_push(mut items,Item{value:3,next:Link.Some(one),prev:Back.Absent})
    mut full:usize=0
    let extra=slab_push(mut items,Item{value:4,next:Link.None,prev:Back.Absent}) catch zero
    if extra==zero {full=1}
    items[zero].next=Link.Some(top)
    items[top].prev=Back.At(top)
    mut rings=try slab_reserve(Ring,mut heap,2)
    let r0=try slab_push(mut rings,Ring.End)
    let r1=try slab_push(mut rings,Ring.To(r0))
    let pair=Pair{a:items[zero].next,b:items[top].prev}
    let arr=[3]Link{Link.Some(zero),Link.None,pass(pair.a)}
    let kept=try wrap(arr[2],true)
    let lost=wrap(arr[0],false) catch Link.None
    if score(arr[1])!=7 or full!=1 or id_index(top)+1!=items.len {return 0}
    return score(items[zero].next)+score(items[top].next)*100+score(items[one].next)*10000
        +ring(rings[r0])*1000000+ring(rings[r1])*100000000+back(pair.b)*10000000000
        +back(items[one].prev)*1000000000000+back(items[zero].prev)*100000000000000
        +score(kept)*10000000000000000+score(lost)*1000000000000000000
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
NICHE_EXPECTED = (12 + 11 * 100 + 10 * 10**4 + 7 * 10**6 + 10 * 10**8 + 22 * 10**10
                  + 20 * 10**12 + 3 * 10**14 + 12 * 10**16 + 7 * 10**18)
NICHE_EQUAL = '''
import "base:mem"
pub error Error { include mem.Error, include mem.SlabError }
enum Link { None, Some(Id(u32)) }
impl Equal for Link from fields
fn run()->Error!usize {
    mut heap = system_allocator()
    mut s=try slab_reserve(u32,mut heap,2)
    let a=try slab_push(mut s,1 as u32)
    let b=try slab_push(mut s,2 as u32)
    mut n:usize=0
    if Link.Some(a)==Link.Some(a) {n=n+1}
    if Link.Some(a)!=Link.Some(b) {n=n+10}
    if Link.Some(a)!=Link.None {n=n+100}
    if Link.None==Link.None {n=n+1000}
    return n
}
export extern "C" fn probe()->usize {return run() catch 0}
'''
CAP = '''
import "base:mem"
pub error Error { include mem.Error }
fn fits(n: usize)->Error!usize { mut heap = system_allocator() mut s=try slab_reserve(u8,mut heap,n) return s.len+1 }
export extern "C" fn probe()->usize {
    return (fits(8) catch 0)+(fits(67108865) catch 0)*10+(fits(4294967295) catch 0)*100
        +(fits(4294967296) catch 0)*1000
}
'''


class NicheTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute
    reject = helpers.ArenaDomainTests.reject

    def test_layout_is_one_id_word_only_for_the_niche_shape(self):
        ir = self.compile(NICHE)
        layouts = BackendLayouts(ir.records)
        for target in ('native64', 'wasm32'):
            with self.subTest(target=target):
                sizes = {name: layouts.layout(Ty(name), target).size
                         for name in ('Link', 'Back', 'Ring', 'Wide', 'Count', 'Item')}
                self.assertEqual(sizes, {'Link': 4, 'Back': 4, 'Ring': 4, 'Wide': 8, 'Count': 8, 'Item': 12})
        self.assertEqual([niche_tag(ir.records[name]) for name in ('Link', 'Back', 'Wide', 'Count')],
                         [2, 1, 0, 0])

    def test_round_trips_agree_across_backends(self):
        # Covers id 0 (the all-zero word is Some), the last id of a full slab,
        # records, slab and array elements, arguments and results.
        self.compare(NICHE, NICHE_EXPECTED)

    def test_equality_compares_the_word(self):
        self.compare(NICHE_EQUAL, 1111)

    def test_match_stays_exhaustive(self):
        head = 'enum Link { None, Some(Id(u32)) }\nfn f(l: Link)->usize { match l { '
        self.reject(head + 'Link.None { return 1 } } }', codes=('E192',))
        self.reject(head + 'Link.Some(id) { return id_index(id) } } }', codes=('E192',))

    def test_no_slab_can_mint_the_reserved_id(self):
        # Every element occupies at least one byte, so a capacity, and with it
        # every id, stays below the allocation limit on each backend.
        self.assertLess(wasm_allocator.CAP, NICHE_EMPTY)
        header = (Path(helpers.__file__).parent.parent / 'runtime/c/c_runtime.h').read_text()
        self.assertIn('#define UNI_ALLOCATION_LIMIT (64ULL * 1024ULL * 1024ULL)', header)
        self.assertEqual(NICHE_EMPTY, 2**32 - 1)
        self.compare(CAP, 1)


if __name__ == '__main__': unittest.main()
