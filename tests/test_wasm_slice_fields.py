"""Loop descriptor caching keeps the slice ABI, aliasing and cleanup behavior."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
import test_arena_domains as helpers

LOOPS='''
pub error Error { Expected = "expected" }
fn bump(n:mut usize)->usize {let old=n n+=1 return old}
fn scan(input:[]u8)->i32 {
    mut i:usize=0 mut total:i32=0
    while i<input.len and input[i]!=0 {total+=input[bump(mut i)] as i32}
    for value in input {total+=value as i32}
    return total
}
fn note(trace:mut i32,n:i32){trace+=n}
fn checked(input:[]u8,trace:mut i32,bad:bool)->Error!i32 {
    defer note(mut trace,input.len as i32)
    mut i:usize=0 mut total:i32=0
    while i<input.len {
        if bad and i==1 {fail Error.Expected}
        total+=input[i] as i32 i+=1
    }
    return total
}
export extern "C" fn probe()->i32 {
    let input=[3]u8{1,2,3}
    assert_equal(scan(view([0]u8{})),0)
    assert_equal(scan(view(input)),12)
    mut trace:i32=0
    assert_equal(checked(view(input),mut trace,false) catch -1,6)
    assert_equal(trace,3)
    assert_equal(checked(view(input),mut trace,true) catch 40,40)
    assert_equal(trace,6)
    return 42
}
'''


LOCAL_LOOPS = """
fn scan(input: []u8) -> i32 {
    mut total = 0
    mut start: usize = 0
    while start < input.len {
        let once = input[start..]
        total += once[0] as i32
        let part = input[start..]
        mut pos: usize = 0
        while pos < part.len {
            total += part[pos] as i32
            pos += 1
        }
        let suffix = input[start + 1..]
        for byte in suffix { total += byte as i32 }
        start += 1
    }
    mut changing = input[0..]
    while changing.len > 0 {
        changing = changing[1..]
        total += 1
    }
    return total
}
export extern "C" fn probe() -> i32 {
    return scan("AB") + scan("")
}
"""


class SliceFieldTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    compare=helpers.ArenaDomainTests.compare
    execute=helpers.ArenaDomainTests.execute

    def test_loop_scan_tracks_operands_and_restores_depth_between_siblings(self):
        from crank_lang.frontend.frontend import Node, Ty
        from crank_lang.backends.direct_wasm.direct_wasm_memory import loop_slice_bindings

        def length(binding):
            view = Node("name", None, attrs={"binding": binding, "resolved": Ty("slice", Ty("u8"))})
            return Node("member", None, "len", [view])

        # The reverse traversal must leave both loops before looking at
        # the first statement. Fields and call arguments are both operands.
        record = Node("record", None, attrs={"fields": {"size": length(2)}})
        call = Node("call", None, children=[Node("name", None, "observe"), length(3)])
        inner = Node("while", None, attrs={"body": [call]})
        outer = Node("while", None, attrs={"body": [record, inner]})
        fn = Node("function", None, children=[length(1), outer])
        self.assertEqual(loop_slice_bindings(fn), {2, 3})
        self.assertEqual(loop_slice_bindings(fn, no_trap=True), {1, 2, 3})

    def test_local_slice_cache_requires_a_deeper_loop_and_stable_storage(self):
        from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
        from crank_lang.semantics.place_addresses import stable_view_bindings
        from crank_lang.ir.pass_verify import nodes
        ir = self.compile(LOCAL_LOOPS)
        fn = ir.functions["scan"]
        bindings = {n.value: n.attrs["binding"] for n in nodes(fn.children) if n.kind == "bind"}
        for no_trap in (False, True):
            used = memory.loop_slice_bindings(fn, no_trap=no_trap)
            self.assertNotIn(bindings["once"], used)
            stable = stable_view_bindings(fn, set())
            self.assertEqual({name for name, key in bindings.items() if key in stable and key in used},
                             {"part", "suffix"})
            self.assertNotIn(bindings["part"], stable_view_bindings(fn, {bindings["part"]}))
        self.assertEqual(Interpreter(ir, limit=2000).run("probe"), 396)

    def test_local_slice_cache_refreshes_at_each_binding(self):
        from crank_lang.ir import pass_verify
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        seen = []
        cache = MemoryEmitter.cache_slice
        def record(emitter, declaration, ty, address):
            if declaration.kind == "bind":
                seen.append(declaration.value)
            return cache(emitter, declaration, ty, address)
        with patch.object(MemoryEmitter, "cache_slice", record), pass_verify.verification("direct-wasm"):
            DirectWasmBackend(self.compile(LOCAL_LOOPS)).generate()
        self.assertEqual(set(seen), {"part", "suffix"})
        seen.clear()
        ir = self.compile(LOCAL_LOOPS)
        with patch.object(MemoryEmitter, "cache_slice", record), patch(
                "crank_lang.backends.direct_wasm.direct_wasm_memory.address_taken_bindings",
                return_value=set(ir.binding_info)):
            DirectWasmBackend(ir).generate()
        self.assertEqual(seen, [])
        self.compare(LOCAL_LOOPS, 396)

    def test_audit_checks_returned_cache_setup_and_descriptor_reads(self):
        from crank_lang.ir import pass_verify
        from crank_lang.ir.ir_verify import IRInvariantError
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        cache = MemoryEmitter.cache_slice
        lookup = MemoryEmitter.cached_slice

        def missing(emitter, binding, ty, address):
            code = cache(emitter, binding, ty, address)
            return b"" if binding.value == "part" else code

        with patch.object(MemoryEmitter, "cache_slice", missing), pass_verify.verification("direct-wasm"), \
                self.assertRaisesRegex(IRInvariantError, "does not load descriptor"):
            DirectWasmBackend(self.compile(LOCAL_LOOPS)).generate()

        # The first use of part reads .len. The only use of suffix is a for source.
        for name in ("part", "suffix"):
            first = True

            def wrong(emitter, source):
                nonlocal first
                fields = lookup(emitter, source)
                if fields and source.value == name and first:
                    first = False
                    return fields[::-1]
                return fields

            with self.subTest(name=name), patch.object(MemoryEmitter, "cached_slice", wrong), \
                    pass_verify.verification("direct-wasm"), self.assertRaisesRegex(IRInvariantError, "another descriptor"):
                DirectWasmBackend(self.compile(LOCAL_LOOPS)).generate()

    def test_returned_buffer_views_keep_backing_empty_views_and_cleanup(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error }
            fn note(trace:mut i32){trace+=1}
            fn borrow_bytes(input:ref Buffer(u8),trace:mut i32)->[]u8 {
                defer note(mut trace)
                return view(input)
            }
            fn forward(input:ref Buffer(u8),trace:mut i32)->[]u8 {
                return borrow_bytes(input,mut trace)
            }
            fn next(trace:mut i32)->usize {trace+=1 return 1}
            fn selected(input:ref [2][2]u8,trace:mut i32)->[]u8 {
                return view(input[next(mut trace)])
            }
            fn run()->Error!i32 {
                mut heap = system_allocator()
                mut bytes=try buffer(u8,mut heap,3)
                bytes[0]=7 as u8 bytes[1]=8 as u8 bytes[2]=9 as u8
                let empty=try buffer(u8,mut heap,0)
                mut trace=0
                let first=forward(bytes,mut trace)
                let second=borrow_bytes(bytes,mut trace)
                let none=borrow_bytes(empty,mut trace)
                assert_equal(none.len,0)
                assert_equal(first.len,3)
                assert_equal(trace,3)
                let arrays=[2][2]u8{[2]u8{1,2},[2]u8{4,5}}
                let chosen=selected(arrays,mut trace)
                assert_equal(chosen[0],4 as u8)
                assert_equal(trace,4)
                return first[0] as i32+second[2] as i32+trace
            }
            export extern "C" fn probe()->i32 {return run() catch 0}
        ''',20)

    def test_returned_view_writes_descriptor_without_frame_or_copy(self):
        from collections import Counter
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
        ir=self.compile('''
            import "base:mem"
            error Error { include mem.Error }
            fn borrow_bytes(input:ref Buffer(u8))->[]u8 {return view(input)}
            fn run()->Error!i32 {
                mut heap = system_allocator()
                let bytes=try buffer(u8,mut heap,0)
                return borrow_bytes(bytes).len as i32
            }
            export extern "C" fn probe()->i32 {return run() catch 0}
        ''')
        counts=Counter()
        active=False
        generate=MemoryEmitter.generate
        memory_op=memory.memory_op
        memory_copy=memory.memory_copy
        def operation(name,*args,**kwargs):
            if active:counts[name]+=1
            return memory_op(name,*args,**kwargs)
        def copy():
            if active:counts['memory.copy']+=1
            return memory_copy()
        def record(emitter):
            nonlocal active
            active=emitter.fn.value=='borrow_bytes'
            code=generate(emitter)
            if active:counts['frame_bytes']=emitter.frame_size
            active=False
            return code
        with patch.object(memory,'memory_op',operation), patch.object(memory,'memory_copy',copy), patch.object(MemoryEmitter,'generate',record):
            DirectWasmBackend(ir).generate()
        self.assertEqual(dict(counts),{'i32.load':1,'i64.load':1,'i32.store':1,'i64.store':1,'frame_bytes':0})

    def test_loops_short_circuit_evaluation_errors_and_deferred_capture(self):
        self.compare(LOOPS,42)
        ir=self.compile(LOOPS)
        with tempfile.TemporaryDirectory() as temporary, patch('crank_lang.backends.direct_wasm.direct_wasm_memory.loop_slice_bindings',return_value=set()):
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
            export extern "C" fn probe()->i32 {
                mut input=[3]u8{1,2,3} let other=[2]u8{8,9}
                let result=redirected(mut input,view(other))
                assert_equal(input[0],7 as u8) return result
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
            export extern "C" fn probe()->i32 {return sum(view([3]u8{1,2,3}))}
        ''',15)

    def test_descriptor_cache_keeps_fresh_instance_bounds_traps(self):
        ir=self.compile('''
            fn at(input:[]u8,index:usize)->u8 {
                mut i:usize=0 while i<input.len {i+=1}
                return input[index]
            }
            export extern "C" fn bounds()->u8 {let bytes=[1]u8{7} return at(view(bytes),1)}
        ''')
        with self.assertRaises(Fault):Interpreter(ir).run('bounds')
        with tempfile.TemporaryDirectory() as temporary:
            build_direct(ir,temporary)
            self.assertEqual(self.execute(Path(temporary),[('bounds',[])]),[{'trap':True}])

    def test_cached_slice_parameter_skips_shadow_descriptor_copy(self):
        source='''
            fn sum(input:[]u8)->i32 {
                mut i:usize=0 mut total:i32=0
                while i<input.len {total+=input[i] as i32 i+=1}
                return total
            }
            export extern "C" fn probe()->i32 {return sum(view([3]u8{1,2,3}))}
        '''
        self.compare(source,6)
        ir=self.compile(source)
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
        original_init=MemoryEmitter.__init__
        original_generate=MemoryEmitter.generate
        original_memory_op=memory.memory_op
        original_memory_copy=memory.memory_copy
        evidence={}
        active=None
        def count_memory_op(name,*args,**kwargs):
            if active=='sum' and name in {'i32.load','i64.load'}:
                evidence.setdefault(active,{}).setdefault(name,0)
                evidence[active][name]+=1
            return original_memory_op(name,*args,**kwargs)
        def count_memory_copy():
            if active=='sum':
                evidence.setdefault(active,{}).setdefault('memory_copy',0)
                evidence[active]['memory_copy']+=1
            return original_memory_copy()
        def record(emitter):
            nonlocal active
            active=emitter.fn.value
            code=original_generate(emitter)
            evidence.setdefault(active,{})['frame_bytes']=emitter.frame_size
            active=None
            return code
        def initialize(emitter,backend,fn):
            nonlocal active
            active=fn.value
            original_init(emitter,backend,fn)
            active=None
        with patch.object(memory,'memory_op',count_memory_op), patch.object(memory,'memory_copy',count_memory_copy), patch.object(MemoryEmitter,'__init__',initialize), patch.object(MemoryEmitter,'generate',record):
            DirectWasmBackend(ir).generate()
        cached=dict(evidence['sum'])
        evidence.clear()
        # Disable both descriptor reuse paths to compare with the snapshot fallback.
        with patch('crank_lang.backends.direct_wasm.direct_wasm_memory.loop_slice_bindings',return_value=set()), patch('crank_lang.backends.direct_wasm.direct_wasm_memory.stable_view_bindings',return_value={}), patch.object(memory,'memory_op',count_memory_op), patch.object(memory,'memory_copy',count_memory_copy), patch.object(MemoryEmitter,'__init__',initialize), patch.object(MemoryEmitter,'generate',record):
            DirectWasmBackend(ir).generate()
        uncached=dict(evidence['sum'])
        self.assertEqual({key:cached.get(key,0) for key in ('i32.load','i64.load','memory_copy')},{'i32.load':1,'i64.load':1,'memory_copy':0})
        self.assertEqual({key:uncached.get(key,0) for key in ('i32.load','i64.load','memory_copy')},{'i32.load':1,'i64.load':2,'memory_copy':1})
        self.assertLess(cached['frame_bytes'],uncached['frame_bytes'])
        with tempfile.TemporaryDirectory() as temporary, patch('crank_lang.backends.direct_wasm.direct_wasm_memory.loop_slice_bindings',return_value=set()):
            build_direct(ir,temporary)
            self.assertEqual(self.execute(Path(temporary),[('probe',[])]),[{'value':'6'}])

    def test_slice_parameter_snapshot_survives_later_argument_mutation_and_recursion(self):
        source='''
            fn recurse(bytes:[]u8,n:usize)->i32 {
                mut i:usize=0 mut total:i32=0
                while i<bytes.len {total+=bytes[i] as i32 i+=1}
                if n==0 {return total}
                return total+recurse(bytes,n-1)
            }
            export extern "C" fn probe()->i32 {return recurse(view([1]u8{9}),3)}
        '''
        self.compare(source,36)
        ir=self.compile(source)
        observed={}
        generate=MemoryEmitter.generate
        def record(emitter):
            code=generate(emitter)
            observed[emitter.fn.value]=dict(emitter.slice_fields)
            return code
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        with patch.object(MemoryEmitter,'generate',record):
            DirectWasmBackend(ir).generate()
        self.assertTrue(observed['recurse'])
        # A later argument cannot mutate the owner whose earlier view argument
        # has already been staged; this protects the caller-frame snapshot
        # contract relied on by the callee fast path.
        with self.assertRaises(Fault) as caught:
            self.compile('''
                import "base:mem"
                error Error { include mem.Error }
                fn grow(bytes:mut Buffer(u8))->Error!i32 {try buffer.push(mut bytes,9 as u8) return 0}
                fn observe(bytes:[]u8,ignored:i32)->i32 {
                    mut i:usize=0 mut total:i32=0
                    while i<bytes.len {total+=bytes[i] as i32 i+=1}
                    return total
                }
                export fn probe()->Error!i32 {
                    mut heap = system_allocator()
                    mut owner=try buffer(u8,mut heap,2)
                    try buffer.push(mut owner,3 as u8)
                    return observe(view(owner),try grow(mut owner))
                }
            ''')
        self.assertEqual(caught.exception.diagnostic.code,'E172')

    def test_fixed_region_owner_cleanup_and_raw_backing_view(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError }
            fn sum(input:[]u8)->i32 {
                mut total:i32=0 mut i:usize=0
                while i<input.len {total+=input[i] as i32 i+=1}
                return total
            }
            fn work()->Error!i32 {
                mut raw=BACKING mut a=try arena_from_slice(mut raw)
                mut bytes=try buffer.reserve(u8,mut a,1)
                try buffer.push(mut bytes,9 as u8)
                assert_equal(sum(view(bytes)),9)
                arena_reset(mut a)
                assert_equal(live_allocations(),0)
                return sum(view(raw))
            }
            export extern "C" fn probe()->i32 {return work() catch -1}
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
        with tempfile.TemporaryDirectory() as temporary, patch('crank_lang.backends.direct_wasm.direct_wasm_memory.address_taken_bindings',return_value=bindings), patch.object(MemoryEmitter,'generate',record):
            build_direct(ir,temporary)
            self.assertEqual(self.execute(Path(temporary),[('probe',[])]),[{'value':'42'}])
        self.assertFalse(observed['scan'])


if __name__=='__main__':unittest.main()
