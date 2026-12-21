"""Independent static lifetime and four-engine hosted arena checks."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.backends.c.backend import CBackend, build, native_call
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm import wasm_arena
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter
import test_direct_wasm as scalar


def native_probes(directory):
    """Repeat the probe in one process so leaked arena state stays visible."""
    if sys.platform != 'win32':
        return [native_call(directory, 'probe', []) for _ in range(3)]
    # Windows locks a mapped DLL until the process exits. Run all three
    # calls in one child that exits before the temporary directory closes.
    # Probes can print to stdout, so keep the return values separate.
    results = Path(directory) / "probe-values.json"
    result = subprocess.run(
        [sys.executable, '-c', """
import json, sys
from pathlib import Path
from crank_lang.backends.c.backend import native_call
values = [native_call(sys.argv[1], 'probe', []) for _ in range(3)]
Path(sys.argv[2]).write_text(json.dumps(values))
""", directory, results], cwd=scalar.ROOT, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise AssertionError(f"Native probe exited with {result.returncode}: {result.stderr}")
    return json.loads(results.read_text())


class ArenaDomainTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    def compile(self, source):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'probe.crk'
            path.write_text(source)
            return checked(path)

    def reject(self, source, codes=("E172",)):
        with self.assertRaises(Fault) as caught:
            self.compile(source)
        self.assertIn(caught.exception.diagnostic.code, codes)

    def compare(self, source, expected, pages=3, native=None):
        ir = self.compile(source)
        vm = Interpreter(ir, limit=2000000)
        for _ in range(3):
            self.assertEqual(vm.run('probe'), expected)
            self.assertEqual(vm.live, 0)
        with tempfile.TemporaryDirectory() as directory:
            build(ir, directory, target='native', optimize=True)
            self.assertEqual(native_probes(directory), [expected if native is None else native] * 3)
        for engine in ('direct', 'clang'):
            with tempfile.TemporaryDirectory() as directory:
                if engine == 'direct':
                    build_direct(ir, directory, wasm_memory_pages=pages)
                else:
                    build(ir, directory, target='wasm', optimize=True,
                          wasm_memory_pages=pages)
                self.assertEqual(self.execute(Path(directory), [('probe', [])] * 3),
                                 [{'value': str(expected)}] * 3)

    def test_reset_requires_actual_cleanup(self):
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn main() -> Error!void {
            mut heap = system_allocator()
            mut a = try arena(mut heap, 128)
            mut b = try buffer.reserve(u8, mut a, 2)
            try buffer.push(mut b, 7 as u8)
            arena_reset(mut a)
            assert_equal(b[0], 7 as u8)
            return
        }''')
        # Outer owners are cleaned after the compound statement, not at their
        # last use inside it. Reset inside the branch must not guess otherwise.
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn main() -> Error!void {
            mut heap = system_allocator()
            mut a = try arena(mut heap, 128)
            mut b = try buffer.reserve(u8, mut a, 2)
            try buffer.push(mut b, 7 as u8)
            if true { assert_equal(b[0], 7 as u8) arena_reset(mut a) }
            return
        }''')

    def test_views_pin_arena_until_finished(self):
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn main() -> Error!void {
            mut heap = system_allocator()
            mut a = try arena(mut heap, 128)
            mut b = try buffer.reserve(u8, mut a, 2)
            try buffer.push(mut b, 7 as u8)
            let v = view(b)
            arena_reset(mut a)
            assert_equal(v[0], 7 as u8)
            return
        }''')

    def test_local_domain_cannot_escape_or_be_contained(self):
        for source in [
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn leak() -> Error!Buffer(u8) { mut heap = system_allocator() mut a=try arena(mut heap, 128) return try buffer.reserve(u8,mut a,1) }',
            'import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\ntype Box { bytes:Buffer(u8) } fn leak()->Error!Box { mut heap = system_allocator() mut a=try arena(mut heap, 128) let b=try buffer.reserve(u8,mut a,1) return Box {bytes:move b} }',
        ]:
            with self.subTest(source=source): self.reject(source, ("E172", "E122", "E160"))

    def test_arena_cannot_transfer_or_reset_through_helper(self):
        for source in [
            'fn take(a:Arena) {}',
            'import "base:mem"\nfn make()->mem.ArenaError!Arena { mut heap = system_allocator() mut a = try arena(mut heap, 128) return move a }',
            'type Box { a:Allocator }',
            'fn zap(a:mut Arena) { arena_reset(mut a) }',
            'import "base:mem"\nerror Error { include mem.ArenaError }\nfn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 128) let b=move a return }',
            'import "base:mem"\nerror Error { include mem.ArenaError }\nfn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 128) let b=mut a arena_reset(mut b) return }',
            'import "base:mem"\nerror Error { include mem.ArenaError }\nfn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 128) defer arena_reset(mut a) return }',
        ]:
            with self.subTest(source=source): self.reject(source, ("E172", "E122", "E160"))

    def test_hosted_transfer_never_moves_an_active_or_borrowed_authority(self):
        prefix = '''import "base:mem"
type Packed { space: Arena }
fn make() -> mem.ArenaError!Arena {
    mut heap = system_allocator()
    return try arena(mut heap, 128)
}
fn pack() -> mem.ArenaError!Packed {
    return Packed { space: try make() }
}
'''
        for body in [
            'fn leak() -> mem.ArenaError!Arena { mut raw = [64]u8 { repeat 0 } return try arena_from_slice(mut raw) }',
            'fn leak() -> mem.ArenaError!Packed { mut raw = [64]u8 { repeat 0 } return Packed { space: try arena_from_slice(mut raw) } }',
            'fn leak() -> mem.ArenaError!Packed { mut a = try make() let b = try buffer.reserve(u8, mut a, 1) return Packed { space: move a } }',
            'fn leak() -> mem.ArenaError!Buffer(u8) { mut a = try make() return try buffer.reserve(u8, mut a, 1) }',
            'fn leak() -> mem.ArenaError!Buffer(u8) { let p = try pack() let Packed { space } = move p mut a = move space return try buffer.reserve(u8, mut a, 1) }',
            'fn leak() -> mem.ArenaError!void { mut p = try pack() let b = try buffer.reserve(u8, mut p.space, 1) let q = move p print(b.len) }',
            'fn leak() -> mem.ArenaError!void { mut p = try pack() arena_reset(mut p.space) }',
            'fn leak() -> mem.ArenaError!void { let p = try pack() let Packed { space } = move p mut a = move space mut b = move space }',
            'fn leak() -> mem.ArenaError!void { let p = try pack() let Packed { space } = move p mut a = move space let b = try buffer.reserve(u8, mut a, 1) arena_reset(mut a) print(b.len) }',
        ]:
            with self.subTest(body=body):
                self.reject(prefix + body, ("E172", "E160"))

    def test_rooted_defer_and_hidden_store_rejected(self):
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn main()->Error!void {
            mut heap = system_allocator()
            mut a=try arena(mut heap, 128)
            let b=try buffer.reserve(u8,mut a,1)
            defer print(b.len)
            return
        }''')
        self.reject('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            type Box { bytes:Buffer(u8) }
            fn stash(dst:mut Buffer(Box), b:Buffer(u8))->Error!void {
                try buffer.push(mut dst,Box{bytes:move b}) return
            }
            fn main()->Error!void {
                mut heap = system_allocator()
                mut dst=try buffer.reserve(Box,mut heap,1)
                mut a=try arena(mut heap, 128)
                let b=try buffer.reserve(u8,mut a,1)
                try stash(mut dst,move b)
                print(dst.len)
                return
            }
        ''')

    def test_budget_growth_zero_capacity_and_reset(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error, include mem.PopError }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 128)
                assert_equal(arena_remaining(mut a),128)
                mut b=try buffer.reserve(u8,mut a,2)
                try buffer.push(mut b,7 as u8)
                assert_equal(arena_remaining(mut a),96)
                try buffer.grow(mut b,8)
                assert_equal(arena_remaining(mut a),64)
                assert_equal(live_allocations(),2)
                let value=try buffer.pop(mut b)
                assert_equal(live_allocations(),1)
                arena_reset(mut a)
                assert_equal(arena_remaining(mut a),128)
                let empty=try buffer.reserve(u8,mut a,0)
                assert_equal(buffer.capacity(empty),0)
                assert_equal(arena_remaining(mut a),112)
                arena_reset(mut a)
                assert_equal(arena_remaining(mut a),128)
                return value as i32
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''', 7)

    def test_oom_preserves_prefix_and_bump(self):
        self.compare('''
            import "base:mem"
      error Error { include mem.ArenaError, include mem.PopError }
      fn allocation_error()->mem.Error!void { fail mem.Error.OutOfMemory }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut b=try buffer.reserve(u8,mut a,8)
                try buffer.push(mut b,19 as u8)
                let before=arena_remaining(mut a)
                let failed=buffer.grow(mut b,64)
                assert(failed==allocation_error())
                assert_equal(arena_remaining(mut a),before)
                assert_equal(buffer.capacity(b),8)
                assert_equal(b.len,1)
                let result=b[0]
                arena_reset(mut a)
                assert_equal(arena_remaining(mut a),64)
                return result as i32
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''', 19)

    def test_helper_return_retains_local_arena(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn allocate(a:mut Arena)->Error!Buffer(u8) {
                mut b=try buffer.reserve(u8,mut a,1)
                try buffer.push(mut b,41 as u8)
                return move b
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                let b=try allocate(mut a)
                return b[0] as i32
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',41)

    def test_lazy_move_does_not_discharge_outer_obligation(self):
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn independent()->Error!Buffer(u8) { mut heap = system_allocator() return try buffer(u8,mut heap,1) }
            fn main()->Error!void {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 128)
                let x=try buffer.reserve(u8,mut a,1)
                if true {
                    let y=independent() catch move x
                    print(y.len)
                    arena_reset(mut a)
                }
                return
            }
        ''')

    def test_recursive_allocation_helper_summary(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn first(a:mut Arena,n:usize)->Error!Buffer(u8) {
                if n==0 { return try buffer.reserve(u8,mut a,1) }
                return second(mut a,n-1)
            }
            fn second(a:mut Arena,n:usize)->Error!Buffer(u8) {
                return first(mut a,n)
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut b=try first(mut a,3)
                try buffer.push(mut b,29 as u8)
                return b[0] as i32
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',29)

    def test_independent_domains_and_default_clone(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut other=try arena(mut heap, 96)
                mut x=try buffer.reserve(u8,mut a,8)
                mut y=try buffer.reserve(u8,mut other,8)
                try buffer.push(mut x,11 as u8)
                try buffer.push(mut y,13 as u8)
                try buffer.grow(mut x,16)
                assert_equal(arena_remaining(mut a),0)
                assert_equal(arena_remaining(mut other),64)
                let copied=try clone(mut heap, x)
                let n=x[0] as i32
                arena_reset(mut a)
                assert_equal(copied[0],11 as u8)
                let result=n+y[0] as i32
                arena_reset(mut other)
                assert_equal(arena_remaining(mut other),96)
                return result
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',24)

    def test_creation_errors_slot_exhaustion_and_reuse(self):
        declarations='\n'.join(f'mut a{i}=try arena(mut heap,64)' for i in range(8))
        uses='\n'.join(f'assert_equal(arena_remaining(mut a{i}),64)' for i in range(8))
        self.compare('''
            import "base:mem"
      error Error { include mem.ArenaError, include mem.PopError }
      fn attempt(n:usize)->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, n) assert_equal(arena_remaining(mut a),n) return }
            fn invalid()->Error!void { fail Error.InvalidArenaSize }
            fn oom()->Error!void { fail Error.OutOfMemory }
            fn free()->Error!i32 { mut heap = system_allocator() mut a=try arena(mut heap, 64) let more=free() catch 0 assert_equal(arena_remaining(mut a),64) return more+1 }
            fn work()->Error!i32 {
                assert(attempt(0)==invalid())
                assert(attempt(67108865)==oom())
                assert(attempt(18446744073709551615)==oom())
                mut heap = system_allocator()
                DECLARATIONS
                let more=free() catch 0
                if more==0 { assert(attempt(64)==oom()) }
                USES
                try attempt(64)
                return 8+more
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        '''.replace('DECLARATIONS',declarations).replace('USES',uses),8,native=256)  # a native library has more slots

    def test_generations_wrap_while_other_slots_are_live(self):
        # With three generations, 40 arenas in the same slots go around many times.
        generate = CBackend.generate
        def worn(backend):
            source, manifest = generate(backend)
            wear = lambda text: re.sub(r'(#define UNI_ARENA_GENERATION_MAX) 0x7f+U', r'\1 3U', text)
            self.assertNotEqual(wear(source), source)
            backend.native_header = wear(backend.native_header)
            return wear(source), manifest
        fixed = '''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn cycle(i:i32)->Error!i32 {
                mut raw=[64]u8 { repeat 1 }
                mut a=try arena_from_slice(mut raw) mut b=try buffer.reserve(i32,mut a,2)
                try buffer.push(mut b,i) return b[0]
            }
            fn work()->Error!i32 {
                mut first=[64]u8 { repeat 1 } mut second=[64]u8 { repeat 1 }
                mut a=try arena_from_slice(mut first) mut kept=try buffer.reserve(i32,mut a,4) try buffer.push(mut kept,5)
                mut sum=0 as i32
                for i in 0 as i32..40 { sum+=try cycle(i) }
                mut c=try arena_from_slice(mut second) mut late=try buffer.reserve(i32,mut c,4)
                for i in 0 as i32..40 { sum+=try cycle(i) }
                try buffer.push(mut kept,6) try buffer.push(mut late,7)
                return sum+kept[0]+kept[1]+late[0]
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 return n }
        '''
        hosted = (fixed.replace('mut raw=[64]u8 { repeat 1 }', 'mut heap=system_allocator()').replace('mut first=[64]u8 { repeat 1 } mut second=[64]u8 { repeat 1 }', 'mut heap=system_allocator()')
                  .replace('arena_from_slice(mut raw)', 'arena(mut heap, 64)').replace('arena_from_slice(mut first)', 'arena(mut heap, 64)')
                  .replace('arena_from_slice(mut second)', 'arena(mut heap, 64)') + 'fn main()->i32 { return probe()-1578 }')
        with patch.object(CBackend, 'generate', worn), patch.object(wasm_arena, 'GENERATION_MASK', 3):
            for source in (fixed, hosted): self.compare(source, 1578)
            with tempfile.TemporaryDirectory() as directory:
                build(self.compile(hosted), directory, target='native', native_artifact='exe')
                self.assertIn('uni_arenas[8];', (Path(directory) / 'module.c').read_text())
                self.assertEqual(subprocess.run([Path(directory) / host_target().program_name]).returncode, 0)
            ir = self.compile(fixed)
            for engine in ('direct', 'clang'):
                with tempfile.TemporaryDirectory() as directory:
                    if engine == 'direct': build_direct(ir, directory, profile='freestanding', wasm_memory_pages=2)
                    else: build(ir, directory, target='wasm', profile='freestanding', wasm_memory_pages=2)
                    self.assertEqual(self.execute(Path(directory), [('probe', [])] * 3), [{'value': '1578'}] * 3)

    def test_freestanding_arena_is_rejected(self):
        ir=self.compile('''
            import "base:mem"
            error Error { include mem.ArenaError }
            fn work()->Error!i32 { mut heap = system_allocator() mut a=try arena(mut heap, 64) return arena_remaining(mut a) as i32 }
            export extern "C" fn probe()->i32 { return work() catch -1 }
        ''')
        for engine in ('direct','clang'):
            with tempfile.TemporaryDirectory() as directory:
                with self.assertRaises((Fault,ValueError)) as caught:
                    if engine=='direct': build_direct(ir,directory,profile='freestanding')
                    else: build(ir,directory,target='wasm',profile='freestanding')
                self.assertIn('arena',str(caught.exception).lower())

    def test_pending_rooted_address_cannot_hide_in_helper(self):
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn inc(x:mut u8) { defer print(x) }
            fn main()->Error!void {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut b=try buffer.reserve(u8,mut a,1)
                try buffer.push(mut b,1 as u8)
                inc(mut b[0])
                return
            }
        ''')

    def test_structured_exit_and_zero_growth_fixture(self):
        path=Path(__file__).resolve().parents[1]/'tests/pass/arena-domains.crk'
        self.compare(path.read_text(),20)

    def test_pending_compound_temporaries_block_reset(self):
        make='''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn make(a:mut Arena)->Error!Buffer(u8) {
            mut b=try buffer.reserve(u8,mut a,1)
            try buffer.push(mut b,1 as u8)
            return move b
        }'''
        for statement in [
            'if (try make(mut a)).len==1 { arena_reset(mut a) }',
            'for item in try make(mut a) { arena_reset(mut a) print(item) }',
            'with C=C{n:(try make(mut a)).len} { arena_reset(mut a) }',
            'if (try make(mut a)).len==1 { while true { arena_reset(mut a) break } }',
        ]:
            with self.subTest(statement=statement):
                self.reject(make+'context C{n:usize} fn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 64) '+statement+' return }')

    def test_condition_cleanup_and_early_exit_remain_valid(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error, Stop = "stop" }
            fn make(a:mut Arena)->Error!Buffer(u8) { return try buffer.reserve(u8,mut a,0) }
            fn stop()->Error!void {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                if (try make(mut a)).len==0 { fail Error.Stop }
                return
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                while (try make(mut a)).len==0 { arena_reset(mut a) break }
                assert_equal(arena_remaining(mut a),64)
                if (try make(mut a)).len==0 { return 37 }
                return 0
            }
            export extern "C" fn probe()->i32 {
                stop() catch assert(true)
                assert_equal(live_allocations(),0)
                let n=work() catch -1
                assert_equal(live_allocations(),0)
                return n
            }
        ''',37)



if __name__ == '__main__': unittest.main()
