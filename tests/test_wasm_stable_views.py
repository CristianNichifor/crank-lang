"""Immutable slice descriptors are read in place instead of snapshotted."""
from collections import Counter
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, build as build_direct
from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter, address_taken_bindings, stable_view_bindings
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
import test_arena_domains as helpers

VIEWS = '''pub error Error { Bad = "bad" }

type Pair { left: u8, right: u8 }
fn total(bytes:[]u8)->i32 {
    mut sum:i32=0
    for byte in bytes {sum+=byte as i32}
    return sum
}
fn forward(bytes:[]u8,depth:usize)->i32 {
    if depth==0 {return total(bytes)}
    let alias=bytes
    return forward(alias,depth-1)+bytes.len as i32
}
fn same(a:[]u8,b:[]u8)->bool {return a==b}
fn first(bytes:[]u8)->[]u8 {return bytes}
fn middle(bytes:[]u8)->[]u8 {let inner=bytes[1..bytes.len-1] return inner}
fn at(bytes:[]u8,index:usize)->u8 {return bytes[index]}
fn redirect(input:mut []u8,other:[]u8)->i32 {
    input[0]=5 as u8
    input=other
    return input[0] as i32
}
fn pairs(items:[]Pair)->i32 {
    mut sum:i32=0
    for item in items {sum+=item.left as i32*10+item.right as i32}
    return sum
}
fn rows(grid:[][2]u8)->i32 {let row=grid[1] return row[0] as i32+row[1] as i32}
fn note(trace:mut i32,bytes:[]u8){trace+=bytes.len as i32}
fn early(bytes:[]u8,trace:mut i32,bad:bool)->Error!i32 {
    defer note(mut trace,bytes)
    let view=bytes
    if bad {fail Error.Bad}
    return total(view)
}
export extern "C" fn probe()->i32 {
    mut data=[4]u8{1,2,3,4}
    let other=[2]u8{9,8}
    let view=view(data)
    assert_equal(forward(view,3),10+12)
    assert_equal(same(view,first(view)),true)
    assert_equal(same(view,view(other)),false)
    assert_equal(total(middle(view)),5)
    assert_equal(at(first(view),3),4 as u8)
    let records=[2]Pair{Pair{left:1,right:2},Pair{left:3,right:4}}
    assert_equal(pairs(view(records)),46)
    let grid=[2][2]u8{[2]u8{1,2},[2]u8{6,7}}
    assert_equal(rows(view(grid)),13)
    mut trace:i32=0
    assert_equal(early(view,mut trace,false) catch -1,10)
    assert_equal(early(view,mut trace,true) catch 40,40)
    assert_equal(trace,8)
    let written=redirect(mut data,view(other))
    assert_equal(data[0],5 as u8)
    return written+trace
}
export extern "C" fn bounds()->u8 {let bytes=[2]u8{7,8} let view=view(bytes) return at(first(view),2)}
'''

LOOKUP = '''
fn digest(bytes:[]u8)->u64 {
    mut h:u64=7
    for byte in bytes {h=(h*31+byte as u64)%1000003}
    return h
}
fn bucket(key:[]u8)->u64 {return digest(key)%8}
fn lookup(key:[]u8,stored:[]u8)->u64 {
    let b=bucket(key)
    if stored==key {return b}
    return 99
}
export extern "C" fn probe()->u64 {let key=[3]u8{1,2,3} return lookup(view(key),view(key))}
'''


def copy_counts(ir, names):
    """Count emitted memory.copy and frame bytes per function, by emitter call."""
    counts, active = {}, None
    initialize, generate, copy = MemoryEmitter.__init__, MemoryEmitter.generate, memory.memory_copy
    def counted():
        if active in names: counts[active]['memory.copy'] += 1
        return copy()
    def start(emitter, backend, fn):
        nonlocal active
        active = fn.value
        if active in names: counts[active] = Counter()
        initialize(emitter, backend, fn)  # parameter setup copies happen here
        active = None
    def record(emitter):
        nonlocal active
        active = emitter.fn.value
        code = generate(emitter)
        if active in names: counts[active]['frame_bytes'] = emitter.frame_size
        active = None
        return code
    with patch.object(memory, 'memory_copy', counted), patch.object(MemoryEmitter, 'generate', record), \
            patch.object(MemoryEmitter, '__init__', start):
        DirectWasmBackend(ir).generate()
    return {name: dict(counts[name]) for name in names}


class StableViewTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_forwarded_views_agree_across_backends(self):
        self.compare(VIEWS, 17)
        self.compare(LOOKUP, LOOKUP_EXPECTED)

    def test_conservative_snapshots_produce_identical_results(self):
        for source, expected in ((VIEWS, 17), (LOOKUP, LOOKUP_EXPECTED)):
            ir = self.compile(source)
            with tempfile.TemporaryDirectory() as temporary, patch('crank_lang.backends.direct_wasm.direct_wasm_memory.stable_view_bindings', return_value={}):
                build_direct(ir, temporary)
                self.assertEqual(self.execute(Path(temporary), [('probe', [])] * 2), [{'value': str(expected)}] * 2)

    def test_forwarded_view_bounds_still_trap(self):
        ir = self.compile(VIEWS)
        with self.assertRaises(Fault): Interpreter(ir).run('bounds')
        with tempfile.TemporaryDirectory() as temporary:
            build_direct(ir, temporary)
            self.assertEqual(self.execute(Path(temporary), [('bounds', []), ('probe', [])]), [{'trap': True}, {'value': '17'}])

    def test_forwarded_and_compared_views_emit_no_descriptor_copies(self):
        ir = self.compile(LOOKUP)
        names = ('digest', 'bucket', 'lookup')
        optimized = copy_counts(ir, names)
        with patch('crank_lang.backends.direct_wasm.direct_wasm_memory.stable_view_bindings', return_value={}):
            conservative = copy_counts(ir, names)
        # Parameter entry copies plus the argument and equality snapshots; the
        # loop-only digest parameter was already read through cached fields.
        self.assertEqual({name: conservative[name].get('memory.copy', 0) for name in names},
                         {'digest': 0, 'bucket': 2, 'lookup': 5})
        self.assertEqual({name: optimized[name].get('memory.copy', 0) for name in names},
                         {'digest': 0, 'bucket': 0, 'lookup': 0})
        for name in names:
            self.assertLessEqual(optimized[name]['frame_bytes'], conservative[name]['frame_bytes'])
        self.assertEqual(optimized['bucket']['frame_bytes'], 0)

    def test_only_immutable_unaddressed_views_are_stable(self):
        ir = self.compile(VIEWS)
        def stable(name, taken=None):
            fn = ir.functions[name]
            taken = address_taken_bindings(fn, ir) if taken is None else taken
            found = stable_view_bindings(fn, taken)
            return found, fn
        found, fn = stable('redirect')
        params = {p.value: p.attrs['binding'] for p in fn.attrs['params']}
        self.assertNotIn(params['input'], found)
        self.assertIn(params['other'], found)
        found, fn = stable('forward')
        params = {p.value: p.attrs['binding'] for p in fn.attrs['params']}
        self.assertIn(params['bytes'], found)
        self.assertEqual(len(found), 2)  # the parameter and its let alias
        found, _ = stable('forward', taken={params['bytes']})
        self.assertNotIn(params['bytes'], found)

    def test_owner_mutation_during_staged_view_is_rejected(self):
        with self.assertRaises(Fault) as caught:
            self.compile('''import "base:mem"

error Error { include mem.Error }

                fn grow(bytes:mut Buffer(u8))->Error!i32 {try buffer_push(mut bytes,9 as u8) return 0}
                fn observe(bytes:[]u8,ignored:i32)->i32 {return bytes.len as i32}
                export fn probe()->Error!i32 {
                    mut heap = system_allocator()
                    mut owner=try buffer(u8,mut heap,2)
                    try buffer_push(mut owner,3 as u8)
                    let view=view(owner)
                    return observe(view,try grow(mut owner))
                }
            ''')
        self.assertEqual(caught.exception.diagnostic.code, 'E172')


def _lookup_expected():
    h = 7
    for byte in (1, 2, 3): h = (h * 31 + byte) % 1000003
    return h % 8


LOOKUP_EXPECTED = _lookup_expected()


if __name__ == '__main__': unittest.main()
