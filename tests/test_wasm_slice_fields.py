"""Loop descriptor caching keeps the slice ABI, aliasing and cleanup behavior."""
import copy
from contextlib import nullcontext
from hashlib import sha256
import subprocess
import resource
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from direct_wasm import DirectWasmBackend, build as build_direct
from direct_wasm_memory import MemoryEmitter
from frontend import Fault, Node, Ty
from runtime import Interpreter
from backend import build
from conformance import checked
from wasm_binary import local_get
import direct_wasm_memory as memory
import test_borrowing_workload as borrowing
import test_arena_domains as helpers

LOOPS='''
fn bump(n:mut usize)->usize {let old=n n+=1 return old}
fn scan(input:[]u8)->i32 {
    mut i:usize=0 mut total:i32=0
    while i<input.len and input[i]!=0 {total+=input[bump(mut i)] as i32}
    for value in input {total+=value as i32}
    return total
}
fn note(trace:mut i32,n:i32){trace+=n}
fn checked(input:[]u8,trace:mut i32,bad:bool)->!i32 {
    defer note(mut trace,input.len as i32)
    mut i:usize=0 mut total:i32=0
    while i<input.len {
        if bad and i==1 {return fail("expected")}
        total+=input[i] as i32 i+=1
    }
    return total
}
export fn probe()->i32 {
    let input=[3]u8{1,2,3}
    assert_eq(scan([0]u8{}.view()),0)
    assert_eq(scan(input.view()),12)
    mut trace:i32=0
    assert_eq(checked(input.view(),mut trace,false) catch -1,6)
    assert_eq(trace,3)
    assert_eq(checked(input.view(),mut trace,true) catch 40,40)
    assert_eq(trace,6)
    return 42
}
'''


class SliceFieldTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    compare=helpers.ArenaDomainTests.compare
    execute=helpers.ArenaDomainTests.execute

    def test_loops_short_circuit_evaluation_errors_and_deferred_capture(self):
        self.compare(LOOPS,42)
        ir=self.compile(LOOPS)
        with tempfile.TemporaryDirectory() as temporary, patch('direct_wasm_memory.loop_slice_bindings',return_value=set()):
            build_direct(ir,temporary)
            self.assertEqual(self.execute(Path(temporary),[('probe',[])]*3),[{'value':'42'}]*3)

    def test_mutable_parameter_redirect_and_data_write_use_fallback(self):
        self.compare('''
            fn redirected(input:mut []u8,other:[]u8)->i32 {
                input[0]=7 as u8
                mut i:usize=0 mut total:i32=0
                while i<input.len {
                    if i==0 {input=other}
                    total+=input[i] as i32 i+=1
                }
                return total
            }
            export fn probe()->i32 {
                mut input=[3]u8{1,2,3} let other=[2]u8{8,9}
                let result=redirected(mut input,other.view())
                assert_eq(input[0],7 as u8) return result
            }
        ''',17)

    def test_view_alias_and_shadowed_name_keep_their_own_binding_storage(self):
        self.compare('''
            fn sum(input:[]u8)->i32 {
                let alias=input mut i:usize=0 mut total:i32=0
                while i<input.len {total+=alias[i] as i32 i+=1}
                if true {let input=[1]u8{9} total+=input[0] as i32}
                return total
            }
            export fn probe()->i32 {return sum([3]u8{1,2,3}.view())}
        ''',15)

    def test_descriptor_cache_keeps_fresh_instance_bounds_traps(self):
        ir=self.compile('''
            fn at(input:[]u8,index:usize)->u8 {
                mut i:usize=0 while i<input.len {i+=1}
                return input[index]
            }
            export fn bounds()->u8 {let bytes=[1]u8{7} return at(bytes.view(),1)}
        ''')
        with self.assertRaises(Fault):Interpreter(ir).run('bounds')
        with tempfile.TemporaryDirectory() as temporary:
            build_direct(ir,temporary)
            self.assertEqual(self.execute(Path(temporary),[('bounds',[])]),[{'trap':True}])

    def test_fixed_region_owner_cleanup_and_raw_backing_view(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        self.compare('''
            fn sum(input:[]u8)->i32 {
                mut total:i32=0 mut i:usize=0
                while i<input.len {total+=input[i] as i32 i+=1}
                return total
            }
            fn work()->!i32 {
                mut raw=BACKING mut a=try arena_from_slice(mut raw)
                mut bytes=try allocator_reserve(mut a,u8,1)
                try buffer_push(mut bytes,9 as u8)
                assert_eq(sum(bytes.view()),9)
                arena_reset(mut a)
                assert_eq(live_allocations(),0)
                return sum(raw.view())
            }
            export fn probe()->i32 {return work() catch -1}
        '''.replace('BACKING',raw),32*85)

    def test_address_taken_and_mutable_parameters_do_not_cache_descriptors(self):
        ir=self.compile(LOOPS)
        generate=MemoryEmitter.generate
        observed={}
        def record(emitter):
            code=generate(emitter)
            observed[emitter.fn.value]=dict(emitter.slice_fields)
            return code
        with tempfile.TemporaryDirectory() as temporary, patch.object(MemoryEmitter,'generate',record):
            build_direct(ir,temporary)
        self.assertTrue(observed['scan'])
        # Force the existing address-taking proof to withhold promotion. This
        # uses the same checked program and exercises the conservative emitter.
        bindings=set(ir.binding_info)
        with tempfile.TemporaryDirectory() as temporary, patch('direct_wasm_memory.address_taken_bindings',return_value=bindings), patch.object(MemoryEmitter,'generate',record):
            build_direct(ir,temporary)
            self.assertEqual(self.execute(Path(temporary),[('probe',[])]),[{'value':'42'}])
        self.assertFalse(observed['scan'])


LOCAL_OWNING = '''
import core.text.{Text,from_slice,as_bytes}
type Parcel { id:i32, label:Text }
fn inspect(parcel:ref Parcel)->i32 {
    let bytes=as_bytes(parcel.label)
    return parcel.id+(bytes[0] as i32)
}
fn note(total:mut i32,parcel:ref Parcel) {total+=inspect(parcel)}
fn work()->!i32 {
    let a=try from_slice([1]u8{4}.view())
    let b=try from_slice([1]u8{5}.view())
    let rows=[2]Parcel{Parcel{id:10,label:move a},Parcel{id:20,label:move b}}
    let view=rows.view()
    let copy=view
    mut total=0
    for row in view {defer note(mut total,row) total+=inspect(row)}
    for row in copy {total+=inspect(row)}
    assert_eq(total,117)
    return total
}
export fn probe()->i32 {assert_eq(work() catch -1,117) assert_eq(live_allocations(),0) return 42}
'''
LOCAL_REFRESH = '''
fn choose(a:[]Buffer(u8),b:[]Buffer(u8),n:usize,calls:mut i32)->[]Buffer(u8) {
    calls+=1 if n%2==0 {return a} return b
}
fn work()->!i32 {
    let a=[1]Buffer(u8){try buffer_fill(1,2 as u8)}
    let b=[2]Buffer(u8){try buffer_fill(1,3 as u8),try buffer_fill(1,5 as u8)}
    mut calls=0 mut n:usize=0 mut total=0
    while n<4 {
        let selected=choose(a.view(),b.view(),n,mut calls)
        mut repeats:usize=0
        while repeats<2 {
            for row in selected {total+=row[0] as i32}
            repeats+=1
        }
        if n%2==0 {
            let selected=b.view()
            for row in selected {total+=row[0] as i32}
        }
        n+=1
    }
    assert_eq(calls,4) assert_eq(total,56)
    for row in choose(a.view(),b.view(),1,mut calls) {total+=row[0] as i32}
    assert_eq(calls,5) assert_eq(total,64)
    let empty=a[0..0]
    for row in empty {assert(false)}
    return total
}
export fn probe()->i32 {assert_eq(work() catch -1,64) assert_eq(live_allocations(),0) return 42}
'''
LOCAL_SNAPSHOT = '''
fn scan(input:mut []u8,other:[]u8)->i32 {
    let original=input
    input=other
    let copy=original
    mut i:usize=0 mut total=0
    while i<copy.len {total+=copy[i] as i32 i+=1}
    for value in input {total+=value as i32}
    return total
}
export fn probe()->i32 {mut a=[3]u8{1,2,3} return scan(mut a,[2]u8{8,9}.view())}
'''
LOCAL_TRY_INIT = '''
fn select(input:[]u8,index:usize)->[]u8 {return input[index..input.len]}
fn start(bad:bool,calls:mut i32)->!usize {calls+=1 if bad{return fail("expected")} return 1}
fn note(trace:mut i32,view:[]u8) {trace+=view[0] as i32}
fn work(bad:bool,calls:mut i32,trace:mut i32)->!i32 {
    let bytes=try buffer_fill(3,7 as u8)
    defer assert_eq(bytes.len,3)
    let view=select(bytes.view(),try start(bad,mut calls))
    defer note(mut trace,view)
    mut total=0 for value in view {total+=value as i32}
    if calls==2 {try start(true,mut calls)}
    return total
}
export fn probe()->i32 {
    mut calls=0 mut trace=0
    assert_eq(work(true,mut calls,mut trace) catch 40,40)
    assert_eq(calls,1) assert_eq(trace,0) assert_eq(live_allocations(),0)
    assert_eq(work(false,mut calls,mut trace) catch 40,40)
    assert_eq(calls,3) assert_eq(trace,7) assert_eq(live_allocations(),0)
    assert_eq(work(false,mut calls,mut trace) catch -1,14)
    assert_eq(trace,14) assert_eq(live_allocations(),0)
    return 42
}
'''
LOCAL_EXITS = '''
fn note(trace:mut i32,row:ref Buffer(u8)) {trace=trace*10+(row[0] as i32)}
fn work(mode:i32,trace:mut i32)->!i32 {
    let rows=[3]Buffer(u8){try buffer_fill(1,1 as u8),try buffer_fill(1,2 as u8),try buffer_fill(1,3 as u8)}
    let view=rows.view()
    for row in view {
        defer note(mut trace,row)
        if row[0]==1 as u8 {continue}
        if mode==1 {break}
        if mode==2 {return 7}
        if mode==3 {return fail("expected")}
    }
    return 9
}
export fn probe()->i32 {
    mut trace=0 assert_eq(work(0,mut trace) catch -1,9) assert_eq(trace,123) assert_eq(live_allocations(),0)
    trace=0 assert_eq(work(1,mut trace) catch -1,9) assert_eq(trace,12) assert_eq(live_allocations(),0)
    trace=0 assert_eq(work(2,mut trace) catch -1,7) assert_eq(trace,12) assert_eq(live_allocations(),0)
    trace=0 assert_eq(work(3,mut trace) catch 40,40) assert_eq(trace,12) assert_eq(live_allocations(),0)
    return 42
}
'''
LOCAL_ENUM = '''
enum Item {Empty,Data(Buffer(u8))}
fn work()->!i32 {
    let rows=[3]Item{Item.Empty(),Item.Data(try buffer_fill(2,3 as u8)),Item.Data(try buffer_fill(1,5 as u8))}
    let view=rows.view()
    mut total=0
    for row in view {match borrow row {Item.Empty {} Item.Data(bytes) {total+=bytes.len as i32 total+=bytes[0] as i32}}}
    assert_eq(total,11)
    return total
}
export fn probe()->i32 {assert_eq(work() catch -1,11) assert_eq(live_allocations(),0) return 42}
'''


def slice_nodes(value):
    """Walk structured IR without assuming locals occur at function top level."""
    if isinstance(value, Node):
        yield value
        yield from slice_nodes(value.children)
        yield from slice_nodes(value.attrs)
    elif isinstance(value, dict):
        for item in value.values(): yield from slice_nodes(item)
    elif isinstance(value, (tuple, list)):
        for item in value: yield from slice_nodes(item)


class LocalSliceFieldTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    compare=helpers.ArenaDomainTests.compare
    execute=helpers.ArenaDomainTests.execute
    # Existing parameter tests remain in SliceFieldTests, not repeated here.
    def compare_local(self, source, expected=42):
        self.compare(source, expected)
        ir = self.compile(source)
        with tempfile.TemporaryDirectory() as temporary, patch.object(memory, 'local_slice_bindings', return_value=set()):
            build_direct(ir, temporary)
            self.assertEqual(self.execute(Path(temporary), [('probe', [])] * 3),
                             [{'value': str(expected)}] * 3)

    def generate_observed(self, ir, disabled=False):
        observed = {}
        generate = MemoryEmitter.generate
        def record(emitter):
            code = generate(emitter)
            observed[emitter.fn.value] = {
                'fields': dict(emitter.slice_fields),
                'locals': set(emitter.local_slice_candidates),
                'body': code, 'frame': emitter.frame_size,
            }
            return code
        control = patch.object(memory, 'local_slice_bindings', return_value=set()) if disabled else nullcontext()
        with control, patch.object(MemoryEmitter, 'generate', record):
            binary, _ = DirectWasmBackend(ir).generate()
        return binary, observed

    def test_local_owning_record_text_and_independent_descriptor_copies(self):
        self.compare_local(LOCAL_OWNING)
        ir = self.compile(LOCAL_OWNING)
        _, observed = self.generate_observed(ir)
        bindings = {n.attrs['binding'] for n in slice_nodes(ir.functions['work'])
                    if n.kind == 'bind' and n.value in {'view', 'copy'}}
        self.assertEqual(observed['work']['locals'], bindings)
        self.assertTrue(bindings <= observed['work']['fields'].keys())

    def test_dynamic_local_refresh_branches_shadowing_and_computed_fallback(self):
        self.compare_local(LOCAL_REFRESH)
        ir = self.compile(LOCAL_REFRESH)
        _, observed = self.generate_observed(ir)
        selected = {n.attrs['binding'] for n in slice_nodes(ir.functions['work'])
                    if n.kind == 'bind' and n.value == 'selected'}
        self.assertEqual(len(selected), 2)
        self.assertTrue(selected <= observed['work']['fields'].keys())

    def test_local_descriptor_copy_keeps_snapshot_after_source_redirect(self):
        self.compare_local(LOCAL_SNAPSHOT, 23)

    def test_try_operand_fails_before_initialization_and_later_error_defers(self):
        self.compare_local(LOCAL_TRY_INIT)

    def test_local_readonly_alias_exits_and_per_iteration_deferred_borrows(self):
        self.compare_local(LOCAL_EXITS)

    def test_local_owning_enum_payloads_remain_borrowed(self):
        self.compare_local(LOCAL_ENUM)

    def test_owned_iterator_uses_address_without_copy_clear_or_drop(self):
        watched = []
        aliases = []
        loops = []
        original_for = MemoryEmitter.for_loop
        original_block = MemoryEmitter.block
        def for_loop(emitter, node):
            element = node.children[0].attrs['resolved'].elem
            if not emitter.owns(element): return original_for(emitter, node)
            self.assertTrue(node.attrs.get('borrow_alias'))
            loops.append((node, element))
            try: return original_for(emitter, node)
            finally: loops.pop()
        def block(emitter, body):
            if loops and body is loops[-1][0].attrs['body']:
                value = emitter.env[loops[-1][0].value]
                # A captured i32 address, not a copied owning aggregate slot.
                self.assertIsInstance(value, bytes)
                self.assertTrue(any(value == local_get(i) for i in range(emitter.param_count + len(emitter.locals))))
                aliases.append(value)
            return original_block(emitter, body)
        def watch(method):
            original = getattr(MemoryEmitter, method)
            def invoke(emitter, *args, **kwargs):
                ty = args[-1]
                if loops and ty == loops[-1][1]: watched.append(method)
                return original(emitter, *args, **kwargs)
            return invoke
        for source, count in ((LOCAL_OWNING, 2), (LOCAL_REFRESH, 4), (LOCAL_ENUM, 1)):
            ir = self.compile(source)
            aliases.clear()
            watched.clear()
            with self.subTest(source=source), patch.object(MemoryEmitter, 'for_loop', for_loop), \
                 patch.object(MemoryEmitter, 'block', block), patch.object(MemoryEmitter, 'read', watch('read')), \
                 patch.object(MemoryEmitter, 'write', watch('write')), patch.object(MemoryEmitter, 'clear', watch('clear')), \
                 patch.object(MemoryEmitter, 'destroy', watch('destroy')):
                DirectWasmBackend(ir).generate()
                self.assertEqual(len(aliases), count)
                self.assertEqual(watched, [])

    def test_ordinary_local_selection_and_whole_binding_address_fallback(self):
        source = '''
            fn size(v:[]u8)->usize {return v.len}
            export fn probe()->i32 {
                let a=[2]u8{4,5}
                let eligible=a.view()
                let escaped=a.view()
                let unused=a.view()
                mut total=0
                for value in eligible {total+=value as i32}
                for value in escaped {total+=value as i32}
                total+=size(move escaped) as i32
                total+=unused.len as i32
                return total
            }
        '''
        self.compare_local(source, 22)
        ir = self.compile(source)
        fn = ir.functions['probe']
        bindings = {n.value: n for n in slice_nodes(fn) if n.kind == 'bind'}
        eligible, escaped, unused = (bindings[name].attrs['binding'] for name in ('eligible', 'escaped', 'unused'))
        _, observed = self.generate_observed(ir)
        self.assertIn(eligible, observed['probe']['fields'])
        self.assertNotIn(escaped, observed['probe']['fields'])
        self.assertNotIn(unused, observed['probe']['fields'])
        # These descriptor modes cannot be introduced by current source syntax.
        # Exercise the selector defensively without pretending they are valid IR.
        for attribute in ('mutable', 'readonly', 'borrow_alias', 'alias_mutable'):
            altered = copy.deepcopy(fn)
            declaration = next(n for n in slice_nodes(altered) if n.kind == 'bind' and n.value == 'eligible')
            declaration.attrs[attribute] = True
            with self.subTest(attribute=attribute):
                self.assertNotIn(eligible, memory.local_slice_bindings(altered, ir))
        with patch.object(memory, 'address_taken_bindings', return_value={eligible}):
            self.assertNotIn(eligible, memory.local_slice_bindings(fn, ir))
        # Lowering can remove an alias prefix. Named initializer roots still
        # disqualify an otherwise ordinary source descriptor.
        for attribute in ('borrow_alias', 'readonly'):
            altered = copy.deepcopy(fn)
            declaration = next(n for n in slice_nodes(altered) if n.kind == 'bind' and n.value == 'unused')
            declaration.attrs[attribute] = True
            declaration.children = [Node('name', declaration.token, 'eligible', attrs={'binding': eligible, 'resolved': Ty('slice', Ty('u8'))})]
            with self.subTest(lowered_attribute=attribute):
                self.assertNotIn(eligible, memory.local_slice_bindings(altered, ir))

    def test_parameter_owning_alias_and_mutable_traversal_bodies_stay_identical(self):
        source = '''
            fn sum(input:[]Buffer(u8))->i32 {
                mut i:usize=0 mut total=0
                while i<input.len {total+=input[i].len as i32 i+=1}
                for row in input {total+=row[0] as i32}
                return total
            }
            fn write(input:mut []u8)->i32 {
                for mut byte in input {byte+=1 as u8}
                mut total=0 for byte in input {total+=byte as i32}
                return total
            }
            fn work()->!i32 {
                let rows=[1]Buffer(u8){try buffer_fill(2,7 as u8)}
                mut bytes=[2]u8{1,2}
                return sum(rows.view())+write(mut bytes)
            }
            export fn probe()->i32 {let result=work() catch -1 assert_eq(live_allocations(),0) return result}
        '''
        self.compare_local(source, 14)
        ir = self.compile(source)
        enabled, a = self.generate_observed(ir)
        disabled, b = self.generate_observed(ir, disabled=True)
        self.assertEqual(enabled, disabled)
        self.assertTrue(a['sum']['fields'])
        self.assertFalse(a['sum']['locals'])
        self.assertFalse(a['write']['fields'])
        for name in ('sum', 'write'):
            self.assertEqual(a[name]['body'], b[name]['body'])

    def test_cached_indices_evaluate_once_left_to_right(self):
        self.compare_local('''
            fn next(n:mut usize,trace:mut i32)->usize {let old=n n+=1 trace=trace*10+(old as i32)+1 return old}
            export fn probe()->i32 {
                let bytes=[3]u8{2,3,5} let view=bytes.view()
                mut index:usize=0 mut trace=0 mut total=0
                while index<view.len {
                    total+=view[next(mut index,mut trace)] as i32
                }
                assert_eq(index,3) assert_eq(trace,123) assert_eq(total,10)
                index=0 trace=0
                total=(view[next(mut index,mut trace)] as i32)*10+(view[next(mut index,mut trace)] as i32)
                assert_eq(trace,12) assert_eq(total,23)
                return 42
            }
        ''')

    def test_local_bounds_trap_fresh_instances_and_empty_end_slice(self):
        body = '''let bytes=[3]u8{2,3,5} let view=bytes.view()
            for byte in view {assert(byte>0 as u8)} return view[INDEX]'''
        cases = {'end': ('usize', '3'), 'negative': ('i32', '-1'), 'wide': ('usize', '4294967296'),
                 'huge': ('usize', '18446744073709551615')}
        source = '\n'.join('export fn '+name+'()->u8 {let index:'+ty+'='+index+' '+body.replace('INDEX', 'index')+'}'
                           for name, (ty, index) in cases.items())
        source += '''
            export fn zero()->u8 {let bytes=[0]u8{} let view=bytes.view() for byte in view {} return view[0]}
            export fn probe()->i32 {let bytes=[3]u8{2,3,5} let view=bytes[3..3] for byte in view {assert(false)} return view.len as i32}
        '''
        self.compare_local(source, 0)
        ir = self.compile(source)
        for name in (*cases, 'zero'):
            with self.subTest(engine='interpreter', name=name), self.assertRaises(Fault):
                Interpreter(ir).run(name)
        with tempfile.TemporaryDirectory() as native:
            build(ir, native, target='native')
            for name in (*cases, 'zero'):
                result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'uni.py'), 'call', native, name], capture_output=True, timeout=20,
                                        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
                self.assertNotEqual(result.returncode, 0, name)
        for engine in ('direct', 'direct-baseline', 'clang'):
            with self.subTest(engine=engine), tempfile.TemporaryDirectory() as directory:
                control = patch.object(memory, 'local_slice_bindings', return_value=set()) if engine == 'direct-baseline' else nullcontext()
                with control:
                    if engine == 'clang': build(ir, directory, target='wasm')
                    else: build_direct(ir, directory)
                # Each execute creates a fresh instance; no recovery or cleanup
                # claim is made after a bounds trap.
                for name in (*cases, 'zero'):
                    self.assertEqual(self.execute(Path(directory), [(name, [])]), [{'trap': True}], (engine, name))

    def test_local_fixed_region_view_keeps_owner_and_backing_lifetimes(self):
        raw = '[64]u8{' + ','.join(['85'] * 64) + '}'
        self.compare_local('''
            fn sum(input:[]u8)->i32 {
                let view=input mut total=0
                for byte in view {total+=byte as i32}
                return total
            }
            fn work()->!i32 {
                mut raw=BACKING mut arena=try arena_from_slice(mut raw)
                mut bytes=try allocator_reserve(mut arena,u8,1)
                try buffer_push(mut bytes,9 as u8)
                assert_eq(sum(bytes.view()),9)
                arena_reset(mut arena)
                assert_eq(live_allocations(),0)
                return sum(raw.view())
            }
            export fn probe()->i32 {return work() catch -1}
        '''.replace('BACKING', raw), 32 * 85)
        rejects = [
            '''fn work()->!void {
                mut arena=try arena(64) let owner=try arena_reserve(mut arena,u8,1)
                let view=owner.view() arena_reset(mut arena)
                for byte in view {assert_eq(byte,0 as u8)} return
            }''',
            '''fn consume(owner:Buffer(u8)) {} fn work()->!void {
                let owner=try buffer_fill(1,1 as u8) let view=owner.view()
                consume(move owner) for byte in view {assert_eq(byte,1 as u8)} return
            }''',
            '''fn leak()->[]u8 {let owner=[1]u8{1} let view=owner.view()
                for byte in view {assert_eq(byte,1 as u8)} return view}''',
        ]
        for source in rejects:
            with self.subTest(source=source), self.assertRaises(Fault): self.compile(source)

    def test_canonical_owning_workload_selects_both_local_alias_consumers(self):
        ir = checked(borrowing.SOURCE)
        enabled, a = self.generate_observed(ir)
        disabled, b = self.generate_observed(ir, disabled=True)
        self.assertNotEqual(sha256(enabled).digest(), sha256(disabled).digest())
        for name in ('read_phase', 'read_phase_clone'):
            fn = next(fn for fn in ir.functions.values() if fn.value == name)
            binding = next(n.attrs['binding'] for n in slice_nodes(fn) if n.kind == 'bind' and n.value == 'parcels')
            self.assertIn(binding, a[name]['locals'])
            self.assertIn(binding, a[name]['fields'])
            self.assertNotIn(binding, b[name]['fields'])
            self.assertNotEqual(a[name]['body'], b[name]['body'])
            self.assertLessEqual(a[name]['frame'], b[name]['frame'])
        # Existing parameter caching has its complete emitted body unchanged.
        self.assertEqual(a['bytes_digest']['fields'], b['bytes_digest']['fields'])
        self.assertTrue(a['bytes_digest']['fields'])
        self.assertEqual(a['bytes_digest']['body'], b['bytes_digest']['body'])
        for disabled_control in (False, True):
            with tempfile.TemporaryDirectory() as directory:
                control = patch.object(memory, 'local_slice_bindings', return_value=set()) if disabled_control else nullcontext()
                with control: build_direct(ir, directory)
                calls = [('verify', ['1']), ('verify_clone', ['17'])]
                self.assertEqual(self.execute(Path(directory), calls),
                                 [{'value': str(borrowing.expected_digest(n))} for n in (1, 17)])


if __name__=='__main__':unittest.main()
