"""core.text_intern and core.text_builder agree on all four backends."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tools.bench import benchmark_programs as bench
from native_exports import native_calls
from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Interpreter, Result
import test_direct_wasm as scalar


TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}


def lit(text):
    data = text.encode()
    return f'[{len(data)}]u8{{{",".join(map(str, data))}}}'


class TextInternTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    def compare(self, source, expected):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'probe.crk'
            path.write_text(source)
            ir = checked(path)
        vm = Interpreter(ir)
        for _ in range(2):
            self.assertEqual(vm.run('probe'), expected)
            self.assertEqual(vm.live, 0)
        with tempfile.TemporaryDirectory() as directory:
            build(ir, directory, target='both', optimize=True)
            self.assertEqual(native_calls(directory, [('probe', [])] * 2), [expected] * 2)
            self.assertEqual(self.execute(Path(directory), [('probe', [])] * 2), [{'value': str(expected)}] * 2)
        with tempfile.TemporaryDirectory() as directory:
            build_direct(ir, directory)
            self.assertEqual(self.execute(Path(directory), [('probe', [])] * 2), [{'value': str(expected)}] * 2)

    def refusing(self, source, expected, names, turns, first=1):
        """Runs probe once for each turn, refusing that turn's call of the named builtins."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'refused.crk'
            path.write_text(source)
            ir = checked(path)
        for turn in range(first, turns + 1):
            vm = Interpreter(ir)
            real_call, seen = vm.call, 0

            def refuse(node):
                nonlocal seen
                if vm.checker.call_parts(node)[0] in names:
                    seen += 1
                    if seen == turn:
                        return Result(error='allocation failed')
                return real_call(node)

            vm.call = refuse
            with self.subTest(turn=turn):
                self.assertEqual(vm.run('probe'), expected)
                self.assertGreaterEqual(seen, turn)
                self.assertEqual(vm.live, 0)

    def test_refused_push_leaves_the_three_buffers_equal(self):
        self.refusing('''
            import "core:text_intern"
            fn added(t: mut text_intern.Interner, name: []u8) -> bool {
                let id = text_intern.intern(mut t, name) catch { return false }
                return true
            }
            fn work() -> text_intern.Error!i32 {
                mut heap = system_allocator()
                mut t = try text_intern.new(mut heap, 2, 4)
                mut i: u8 = 0
                while i < 6 {
                    let name = [3]u8 { 110, 48 + i, 33 }
                    let symbols = text_intern.count(t)
                    let bytes = text_intern.byte_count(t)
                    if !added(mut t, name) {
                        assert_equal(text_intern.count(t), symbols)
                        assert_equal(text_intern.byte_count(t), bytes)
                    }
                    assert_equal((try text_intern.intern(mut t, name)) as usize, symbols)
                    assert_equal(text_intern.byte_count(t), bytes + 3)
                    i += 1
                }
                i = 0
                while i < 6 {
                    assert(text_intern.symbol_bytes(t, i as u32) == [3]u8 { 110, 48 + i, 33 })
                    i += 1
                }
                return text_intern.count(t) as i32
            }
            export extern "C" fn probe() -> i32 { return work() catch -1 }
            fn main() {}
        ''', 6, {'buffer.push', 'buffer.append'}, 18)

    def test_refused_index_growth_takes_the_symbol_back(self):
        # new fills the eight slots with the first buffer.extend; the fifth and
        # the ninth symbol each double the index with the next one.
        self.refusing('''
            import "core:text_intern"
            fn added(t: mut text_intern.Interner, name: []u8) -> bool {
                let id = text_intern.intern(mut t, name) catch { return false }
                return true
            }
            fn found(t: mut text_intern.Interner, name: []u8) -> bool {
                let id = text_intern.find(mut t, name) catch { return false }
                return true
            }
            fn work() -> text_intern.Error!i32 {
                mut heap = system_allocator()
                mut t = try text_intern.new(mut heap, 2, 4)
                mut refused: i32 = 0
                mut i: u8 = 0
                while i < 10 {
                    let name = [3]u8 { 110, 48 + i, 33 }
                    let symbols = text_intern.count(t)
                    let bytes = text_intern.byte_count(t)
                    if !added(mut t, name) {
                        refused += 1
                        assert_equal(text_intern.count(t), symbols)
                        assert_equal(text_intern.byte_count(t), bytes)
                        assert(!found(mut t, name))
                    }
                    assert_equal((try text_intern.intern(mut t, name)) as usize, symbols)
                    assert_equal(text_intern.byte_count(t), bytes + 3)
                    i += 1
                }
                assert_equal(refused, 1)
                i = 0
                while i < 10 {
                    let name = [3]u8 { 110, 48 + i, 33 }
                    assert_equal(try text_intern.find(mut t, name), i as u32)
                    assert(text_intern.symbol_bytes(t, i as u32) == name)
                    i += 1
                }
                return text_intern.count(t) as i32
            }
            export extern "C" fn probe() -> i32 { return work() catch -1 }
            fn main() {}
        ''', 10, {'buffer.extend'}, 3, first=2)

    def test_ids_are_dense_stable_and_survive_growth(self):
        self.compare(f'''
            import "base:mem"
            error Error {{ include text_intern.Error, include mem.ArenaError }}
            import "core:text_intern"
            fn work()->Error!i32 {{
                mut heap = system_allocator()
                mut space=try arena(mut heap, 65536)
                mut t=try text_intern.new(mut space,2,4)
                mut total: u64 = 0
                mut round: u8 = 0
                while round < 2 {{
                    mut i: u8 = 0
                    while i < 100 {{
                        total += try text_intern.intern(mut t,[3]u8{{110,48+i/10,48+i%10}}) as u64
                        i += 1
                    }}
                    round += 1
                }}
                assert_equal(text_intern.count(t),100)
                assert_equal(text_intern.byte_count(t),300)
                assert_equal(try text_intern.find(mut t,{lit('n42')}),42 as u32)
                assert_equal(try text_intern.intern(mut t,{lit('n99')}),99 as u32)
                let view=text_intern.symbol_bytes(t,57)
                assert_equal(view.len,3)
                assert_equal(view[2],55 as u8)
                assert_equal(view[1],53 as u8)
                return total as i32
            }}
            export extern "C" fn probe()->i32 {{let n=work() catch -1 assert_equal(live_allocations(),0) return n}}
        ''', 2 * sum(range(100)))

    def test_empty_name_unknown_lookup_and_invalid_utf8(self):
        self.compare(f'''
            import "base:mem"
            error ProgramError {{ include text_intern.Error, include mem.ArenaError }}
            import "core:text_intern"
            fn missing()->text_intern.Error!u32 {{fail text_intern.Error.UnknownSymbol}}
            fn work()->ProgramError!i32 {{
                mut heap = system_allocator()
                mut space=try arena(mut heap, 4096)
                mut t=try text_intern.new(mut space,4,16)
                let empty=try text_intern.intern(mut t,[0]u8{{}})
                let a=try text_intern.intern(mut t,{lit('a')})
                assert_equal(try text_intern.intern(mut t,[0]u8{{}}),empty)
                assert_equal(text_intern.find(mut t,{lit('b')}),missing())
                let bad=text_intern.intern(mut t,[2]u8{{195,40}}) catch 7 as u32
                assert_equal(bad,7 as u32)
                assert_equal(text_intern.count(t),2)
                return (empty*10+a) as i32
            }}
            export extern "C" fn probe()->i32 {{let n=work() catch -1 assert_equal(live_allocations(),0) return n}}
        ''', 1)

    def test_builder_appends_in_its_domain_and_validates(self):
        self.compare(f'''
            import "base:mem"
            import "core:utf8"
            error Error {{ include mem.Error, include utf8.Error, include mem.ArenaError }}
            import "core:text_builder"
            import "core:text" as core_text
            fn work()->Error!i32 {{
                mut heap = system_allocator()
                mut space=try arena(mut heap, 256)
                mut b=try text_builder.new(mut space,4)
                try text_builder.push_slice(mut b,{lit('id=')})
                try text_builder.push_u64(mut b,9070)
                try text_builder.push_byte(mut b,59 as u8)
                try text_builder.push_u64(mut b,0)
                let text=try text_builder.finish(move b)
                let view=core_text.as_bytes(text)
                assert_equal(view.len,9)
                assert_equal(view[3],57 as u8)
                assert_equal(view[8],48 as u8)
                mut bad=try text_builder.new(mut space,1)
                try text_builder.push_byte(mut bad,255 as u8)
                return take(move bad) catch 2
            }}
            fn take(b: text_builder.TextBuilder)->Error!i32 {{let t=try text_builder.finish(move b) return 1}}
            export extern "C" fn probe()->i32 {{let n=work() catch -1 assert_equal(live_allocations(),0) return n}}
        ''', 2)


@unittest.skipUnless(all(TOOLS[k] for k in ('clang', 'node')), 'clang and node required')
class IdentifierInternProgramTests(unittest.TestCase):
    """The count-gated workload agrees with its oracle on every backend and the C port."""

    def test_identifier_intern_program(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory)
            commands = bench.build_commands('identifier-intern', dest, TOOLS)
            commands = {key: commands[key] for key in ('unified-release', 'clang-wasm', 'direct-wasm', 'c')}
            for key, args in commands.items():
                (dest / key).mkdir(parents=True, exist_ok=True)
                bench.command(args, timeout=300)
            for case in bench.identifier_intern():
                if case.name == 'large':
                    continue
                for key in commands:
                    with self.subTest(case=case.name, engine=key):
                        bench.execute(dest, key, case, TOOLS)
                if len(case.data) <= 2048:
                    run = subprocess.run([sys.executable, bench.ROOT / 'crank', 'run', bench.source_path('identifier-intern'),
                                          '--steps', '2000000'], input=case.data, capture_output=True, timeout=300)
                    with self.subTest(case=case.name, engine='interpreter'):
                        bench.check_outcome(case, run.returncode, run.stdout, 'interpreter')


if __name__ == '__main__':
    unittest.main()
