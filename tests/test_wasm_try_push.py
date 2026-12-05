"""Immediate try-push fusion preserves the ordinary aggregate fallback."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from direct_wasm import build as build_direct
from direct_wasm_memory import MemoryEmitter
from frontend import Ty,VOID
import test_arena_domains as helpers


class TryPushTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    compare=helpers.ArenaDomainTests.compare
    execute=helpers.ArenaDomainTests.execute

    def test_success_and_stored_error_results_share_mutation_semantics(self):
        self.compare('''
            fn full()->!void {return fail("buffer full")}
            fn push(b:mut Buffer(u8),n:u8)->!void {try buffer_push(mut b,n) return}
            fn work()->!i32 {
                mut b=try buffer_reserve(u8,2)
                try push(mut b,17 as u8)
                try buffer_push(mut b,19 as u8)
                let result=buffer_push(mut b,23 as u8)
                assert(result==full()) assert_eq(b.len,2)
                assert_eq(b[0],17 as u8) assert_eq(b[1],19 as u8)
                return (try buffer_pop(mut b)) as i32
            }
            export fn probe()->i32 {let n=work() catch -1 assert_eq(live_allocations(),0) return n}
        ''',19)

    def test_owned_items_and_fixed_region_reset_reuse(self):
        raw='[256]u8{'+','.join(['85']*256)+'}'
        self.compare('''
            type Box {bytes:Buffer(u8)}
            fn work()->!i32 {
                mut raw=BACKING mut a=try arena_from_slice(mut raw)
                mut outer=try allocator_reserve(mut a,Box,1)
                mut child=try allocator_reserve(mut a,u8,1)
                try buffer_push(mut child,31 as u8)
                try buffer_push(mut outer,Box{bytes:move child})
                let Box{bytes:taken}=try buffer_pop(mut outer)
                let answer=taken[0] as i32
                arena_reset(mut a) assert_eq(live_allocations(),0)
                return answer
            }
            export fn probe()->i32 {let n=work() catch -1 assert_eq(live_allocations(),0) return n}
        '''.replace('BACKING',raw),31)

    def test_only_immediate_try_push_omits_local_error_union_slots(self):
        ir=self.compile('''
            fn immediate(b:mut Buffer(u8))->!void {try buffer_push(mut b,7 as u8) return}
            fn saved(b:mut Buffer(u8))->!void {let result=buffer_push(mut b,9 as u8) return result}
            fn work()->!i32 {
                mut b=try buffer_reserve(u8,2)
                try immediate(mut b) try saved(mut b)
                return b[0] as i32+b[1] as i32
            }
            export fn probe()->i32 {return work() catch -1}
        ''')
        slots={}
        original=MemoryEmitter.slot
        def observe(emitter,ty,alignment=None):
            if ty==Ty('error',VOID):slots[emitter.fn.value]=slots.get(emitter.fn.value,0)+1
            return original(emitter,ty,alignment)
        with tempfile.TemporaryDirectory() as temporary,patch.object(MemoryEmitter,'slot',observe):
            build_direct(ir,temporary,wasm_memory_pages=2)
            self.assertEqual(self.execute(Path(temporary),[('probe',[])]*3),[{'value':'16'}]*3)
        self.assertEqual(slots.get('immediate',0),0)
        self.assertGreater(slots.get('saved',0),0)


if __name__=='__main__':unittest.main()
