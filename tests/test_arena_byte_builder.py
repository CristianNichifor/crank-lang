"""Explicit arena ByteBuilder allocation, routing, and transfer boundaries."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import build, native_call
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
import test_direct_wasm as scalar


class ArenaByteBuilderTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    def compile(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'probe.crk'
            path.write_text(source)
            return checked(path)

    def compare(self, source, expected):
        ir = self.compile(source)
        vm = Interpreter(ir)
        for _ in range(3):
            self.assertEqual(vm.run('probe'), expected)
            self.assertEqual(vm.live, 0)
        with tempfile.TemporaryDirectory() as directory:
            build(ir, directory, target='both', optimize=True)
            for _ in range(3):
                self.assertEqual(native_call(directory, 'probe', []), expected)
            self.assertEqual(self.execute(Path(directory), [('probe', [])] * 3),
                             [{'value': str(expected)}] * 3)
        with tempfile.TemporaryDirectory() as directory:
            build_direct(ir, directory)
            self.assertEqual(self.execute(Path(directory), [('probe', [])] * 3),
                             [{'value': str(expected)}] * 3)

    def reject(self, source):
        with self.assertRaises(Fault) as caught:
            self.compile(source)
        self.assertEqual(caught.exception.diagnostic.code, 'E172')

    def test_zero_capacity_domain_survives_transfer_and_growth(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error, include mem.ArenaError }
            import "core:byte_builder"
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 128)
                let builder=try byte_builder.with_capacity(mut space,0)
                mut bytes=byte_builder.into_bytes(move builder)
                assert_equal(buffer.capacity(bytes),0)
                assert_equal(arena_remaining(mut space),112)
                assert_equal(live_allocations(),2)
                mut other=try arena(mut heap, 64)
                try buffer.grow(mut bytes,8)
                try buffer.push(mut bytes,17 as u8)
                assert_equal(arena_remaining(mut space),80)
                assert_equal(arena_remaining(mut other),64)
                let answer=bytes[0] as i32
                arena_reset(mut space)
                assert_equal(arena_remaining(mut space),128)
                return answer
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',17)

    def test_clear_empty_transfer_does_not_allocate_or_release_exhausted_slab(self):
        self.compare('''
            import "core:byte_builder"
            import "base:mem"
      error Error { include mem.ArenaError, include mem.PopError }
      fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 32)
                mut builder=try byte_builder.with_capacity(mut space,8)
                try byte_builder.append_slice(mut builder,[2]u8{4,5})
                byte_builder.clear(mut builder)
                mut bytes=byte_builder.into_bytes(move builder)
                assert_equal(arena_remaining(mut space),0)
                assert_equal(live_allocations(),2)
                assert_equal(buffer.capacity(bytes),0)
                assert_equal(buffer.grow(mut bytes,1),oom())
                assert_equal(arena_remaining(mut space),0)
                assert_equal(live_allocations(),2)
                assert_equal(bytes.len,0)
                assert_equal(buffer.capacity(bytes),0)
                arena_reset(mut space)
                assert_equal(arena_remaining(mut space),32)
                return 1
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',1)

    def test_growth_uses_original_domain_and_exact_fallback(self):
        self.compare('''
            error ProgramError { include mem.Error, include mem.ArenaError }
            import "core:byte_builder"
            import "base:mem"
            fn oom()->mem.Error!void {fail mem.Error.OutOfMemory}
            fn work()->ProgramError!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 96)
                mut builder=try byte_builder.with_capacity(mut space,24)
                let source=try buffer.fill(mut heap,24,7 as u8)
                try byte_builder.append_slice(mut builder,source)
                assert_equal(arena_remaining(mut space),48)
                mut other=try arena(mut heap, 128)
                try byte_builder.reserve(mut builder,1)
                assert_equal(byte_builder_capacity(builder),25)
                assert_equal(byte_builder_len(builder),24)
                assert_equal(arena_remaining(mut space),0)
                assert_equal(arena_remaining(mut other),128)
                assert_equal(byte_builder.reserve(mut builder,2),oom())
                assert_equal(byte_builder_capacity(builder),25)
                let bytes=byte_builder.into_bytes(move builder)
                assert_equal(bytes.len,24)
                let answer=bytes[23] as i32
                arena_reset(mut space)
                return answer
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',7)

    def test_header_only_constructor_can_fail_without_changing_budget(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn oom()->Error!void {fail Error.OutOfMemory}
            fn attempt(space:mut Arena)->Error!void {
                let builder=try byte_builder_with_capacity(mut space,0)
                assert_equal(byte_builder_capacity(builder),0)
                return
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 15)
                assert_equal(attempt(mut space),oom())
                assert_equal(arena_remaining(mut space),15)
                arena_reset(mut space)
                return 1
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',1)

    def test_local_escape_reset_and_deferred_uses_remain_rejected(self):
        for source in [
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn leak()->Error!ByteBuilder { mut heap = system_allocator() mut a=try arena(mut heap, 32) return try byte_builder_with_capacity(mut a,0)}',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn leak()->Error!Buffer(u8) { mut heap = system_allocator() mut a=try arena(mut heap, 32) let b=try byte_builder_with_capacity(mut a,0) return byte_builder_into_bytes(move b)}',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 32) let b=try byte_builder_with_capacity(mut a,0) arena_reset(mut a) print(byte_builder_len(b)) return}',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 32) let b=try byte_builder_with_capacity(mut a,0) defer print(byte_builder_len(b)) return}',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn make(a:mut Arena)->Error!ByteBuilder{return try byte_builder_with_capacity(mut a,0)} fn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 32) if byte_builder_len(try make(mut a))==0 {arena_reset(mut a)} return}',
        ]:
            with self.subTest(source=source): self.reject(source)


if __name__ == '__main__': unittest.main()
