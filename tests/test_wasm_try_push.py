"""Immediate try-push fusion preserves the ordinary aggregate fallback."""
from pathlib import Path
import tempfile
import subprocess
import sys
from functools import partial
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.frontend import VOID
import test_arena_domains as helpers


class TryPushTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    def compare(self,source,expected):
        with patch.object(helpers,'build_direct',partial(build_direct,fuse_try_push=True)):
            return helpers.ArenaDomainTests.compare(self,source,expected)
    execute=helpers.ArenaDomainTests.execute

    def test_success_and_stored_error_results_share_mutation_semantics(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.PopError }
            fn refused()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn push(b:mut Buffer(u8),n:u8)->Error!void {try buffer_push(mut b,n) return}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space = try arena(mut heap, 48)
                mut b=try buffer_reserve(u8,mut space,2)
                try push(mut b,17 as u8)
                try buffer_push(mut b,19 as u8)
                let result=buffer_push(mut b,23 as u8)
                assert(result==refused()) assert_equal(b.len,2)
                assert_equal(b[0],17 as u8) assert_equal(b[1],19 as u8)
                return (try buffer_pop(mut b)) as i32
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',19)

    def test_owned_items_and_fixed_region_reset_reuse(self):
        raw='[256]u8{'+','.join(['85']*256)+'}'
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.PopError }
            type Box {bytes:Buffer(u8)}
            fn work()->Error!i32 {
                mut raw=BACKING mut a=try arena_from_slice(mut raw)
                mut outer=try buffer_reserve(Box,mut a,1)
                mut child=try buffer_reserve(u8,mut a,1)
                try buffer_push(mut child,31 as u8)
                try buffer_push(mut outer,Box{bytes:move child})
                let Box{bytes:taken}=try buffer_pop(mut outer)
                let answer=taken[0] as i32
                arena_reset(mut a) assert_equal(live_allocations(),0)
                return answer
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''.replace('BACKING',raw),31)

    def test_only_immediate_try_push_omits_local_error_union_slots(self):
        ir=self.compile('''
            import "base:mem"
            error Error { include mem.Error }
            fn immediate(b:mut Buffer(u8))->Error!void {try buffer_push(mut b,7 as u8) return}
            fn saved(b:mut Buffer(u8))->Error!void {let result=buffer_push(mut b,9 as u8) return try result}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut b=try buffer_reserve(u8,mut heap,2)
                try immediate(mut b) try saved(mut b)
                return b[0] as i32+b[1] as i32
            }
            export extern "C" fn probe()->i32 {return work() catch -1}
        ''')
        slots={}
        original=MemoryEmitter.slot
        def observe(emitter,ty,alignment=None):
            if ty.name=='error' and ty.elem==VOID:slots[emitter.fn.value]=slots.get(emitter.fn.value,0)+1
            return original(emitter,ty,alignment)
        with tempfile.TemporaryDirectory() as temporary,patch.object(MemoryEmitter,'slot',observe):
            build_direct(ir,temporary,wasm_memory_pages=2,fuse_try_push=True)
            self.assertEqual(self.execute(Path(temporary),[('probe',[])]*3),[{'value':'16'}]*3)
        self.assertEqual(slots.get('immediate',0),0)
        self.assertGreater(slots.get('saved',0),0)

    def test_flag_is_validated_and_cli_misuse_preserves_output(self):
        ir=self.compile('fn main(){}')
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);output=root/'output';source=root/'input.crk'
            source.write_text('fn main(){}')
            for invalid in (None,1,'yes'):
                with self.assertRaises(ValueError):build_direct(ir,output,fuse_try_push=invalid)
                self.assertFalse(output.exists())
            cli=Path(__file__).resolve().parents[1]/'crank'
            for options in ([],['--target','native'],['--target','wasm'],['--target','both','--wasm-backend','direct']):
                run=subprocess.run([sys.executable,cli,'build',source,'-o',output,
                                    '--wasm-fuse-try-push',*options],capture_output=True,timeout=30)
                self.assertNotEqual(run.returncode,0)
                self.assertIn(b'--wasm-fuse-try-push',run.stderr)
                self.assertFalse(output.exists())
            run=subprocess.run([sys.executable,cli,'build',source,'-o',output,'--target','wasm',
                                '--wasm-backend','direct','--wasm-fuse-try-push'],capture_output=True,timeout=30)
            self.assertEqual(run.returncode,0,run.stderr.decode())
            self.assertTrue((output/'module.wasm').is_file())

    def test_default_and_opt_in_preserve_the_two_lowering_modes(self):
        ir=self.compile('''
            import "base:mem"
            error Error { include mem.Error }
            fn push(b:mut Buffer(u8))->Error!void {try buffer_push(mut b,7 as u8) return}
            fn work()->Error!i32 { mut heap = system_allocator() mut b=try buffer_reserve(u8,mut heap,1) try push(mut b) return b[0] as i32}
            export extern "C" fn probe()->i32 {return work() catch -1}''')
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        default,_=DirectWasmBackend(ir).generate()
        disabled,_=DirectWasmBackend(ir,fuse_try_push=False).generate()
        enabled,_=DirectWasmBackend(ir,fuse_try_push=True).generate()
        self.assertEqual(default,enabled)
        self.assertNotEqual(default,disabled)
        with tempfile.TemporaryDirectory() as temporary:
            for flag in (False,True):
                output=Path(temporary)/str(flag)
                build_direct(ir,output,fuse_try_push=flag)
                self.assertEqual(self.execute(output,[('probe',[])]*3),[{'value':'7'}]*3)


if __name__=='__main__':unittest.main()
