"""Loop descriptor caching keeps the slice ABI, aliasing and cleanup behavior."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from direct_wasm import build as build_direct
from direct_wasm_memory import MemoryEmitter
from frontend import Fault
from runtime import Interpreter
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


if __name__=='__main__':unittest.main()
