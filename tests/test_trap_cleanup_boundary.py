"""Ordinary errors unwind; runtime traps abandon guest cleanup."""
import json
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Interpreter
import test_direct_wasm as scalar


RUNNER = r'''
import {readFile} from 'node:fs/promises';
const {instantiate} = await import(process.argv[1]);
const directory = process.argv[2];
const manifest = JSON.parse(await readFile(directory + '/module.json', 'utf8'));
let output = '';
const guest = await instantiate(await readFile(directory + '/module.wasm'), s => {output += s;});
let trap = false;
try { guest.exports[manifest.probe.symbol](); }
catch (error) {
  if (!(error instanceof WebAssembly.RuntimeError)) throw error;
  trap = true;
}
console.log(JSON.stringify({trap, output}));
'''


class TrapCleanupBoundaryTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked

    def assert_bookkeeping_restored(self, vm):
        # These are host bookkeeping invariants, not permission to reuse a
        # trapped guest instance or a promise to reclaim abandoned owners.
        self.assertEqual(vm.scopes, [{}])
        self.assertEqual(vm.resource_scopes, [])
        self.assertEqual(vm.return_scopes, [])
        self.assertEqual(vm.return_types, [])
        self.assertEqual(vm.type_maps, [{}])
        self.assertEqual(vm.capabilities, [])
        self.assertEqual(vm.depth, 0)

    def wasm_output(self, ir, engine):
        if not scalar.NODE:
            self.skipTest('Node is not installed')
        with tempfile.TemporaryDirectory() as temp:
            if engine == 'direct':
                from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
                build_direct(ir, temp)
            else:
                build(ir, temp, target='wasm')
            result = subprocess.run(
                [scalar.NODE, '--input-type=module', '-e', RUNNER,
                 (scalar.ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), temp],
                capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def assert_boundary(self, source, output, trap=True, live=1, fault_code=None):
        ir = lower(self.checked(source))
        lines = []
        vm = Interpreter(ir, lines.append)
        if trap:
            with self.assertRaises(Fault) as caught:
                vm.run('probe')
            if fault_code:
                self.assertEqual(caught.exception.diagnostic.code, fault_code)
        else:
            vm.run('probe')
        self.assertEqual(''.join(line + '\n' for line in lines), output)
        self.assertEqual(vm.live, live)
        self.assert_bookkeeping_restored(vm)
        engines = ['direct'] + (['clang'] if scalar.CLANG else [])
        for engine in engines:
            with self.subTest(engine=engine):
                self.assertEqual(self.wasm_output(ir, engine), {'trap': trap, 'output': output})

    def test_bounds_assertion_overflow_skip_deferred_cleanup(self):
        for expression, code in [('print(data[2])', 'R004'), ('assert(false)', 'R010'),
                                 ('let x:i32 = 2147483647 let y = x + 1', 'R002')]:
            with self.subTest(expression=expression):
                self.assert_boundary('''
                    import "base:mem"
                    error Error { include mem.Error }
                    fn work() -> Error!void {
                        mut heap = system_allocator()
                        let data = try buffer(u8, mut heap, 1)
                        defer assert_equal(data.len, 1)
                        defer print("deferred")
                        EXPRESSION
                        return
                    }
                    export extern "C" fn probe() { work() catch print("caught") }
                '''.replace('EXPRESSION', expression), '', fault_code=code)

    def test_traps_abandon_pending_argument_and_condition_owners(self):
        for statement in ['consume(try buffer(u8, mut heap, 1), halt())',
                          'while consume(try buffer(u8, mut heap, 1), halt()) {}']:
            with self.subTest(statement=statement):
                self.assert_boundary('''
                    import "base:mem"
                    error Error { include mem.Error }
                    fn halt() -> i32 { assert(false) return 0 }
                    fn consume(data:Buffer(u8), value:i32) -> bool { return false }
                    fn work() -> Error!void {
                        mut heap = system_allocator()
                        let data = try buffer(u8, mut heap, 1)
                        defer assert_equal(data.len, 1)
                        defer print("deferred")
                        STATEMENT
                        return
                    }
                    export extern "C" fn probe() { work() catch print("caught") }
                '''.replace('STATEMENT', statement), '', live=2, fault_code='R010')

    def test_nested_callee_trap_skips_every_callers_cleanup(self):
        self.assert_boundary('''
            import "base:mem"
            error Error { include mem.Error }
            fn inner() -> Error!void {
                mut heap = system_allocator()
                let data = try buffer(u8, mut heap, 1)
                defer assert_equal(data.len, 1)
                defer print("inner")
                assert(false)
                return
            }
            fn outer() -> Error!void {
                mut heap = system_allocator()
                let data = try buffer(u8, mut heap, 1)
                defer assert_equal(data.len, 1)
                defer print("outer")
                try inner()
                return
            }
            export extern "C" fn probe() {
                defer print("entry")
                outer() catch print("caught")
            }
        ''', '', live=2)

    def test_trapping_defer_stops_remaining_defers_and_owner_release(self):
        self.assert_boundary('''
            import "base:mem"
            error Error { include mem.Error, OrdinaryError = "ordinary error" }
            fn work() -> Error!void {
                mut heap = system_allocator()
                let data = try buffer(u8, mut heap, 1)
                defer assert_equal(data.len, 1)
                defer print("skipped")
                defer assert(false)
                defer print("first")
                fail Error.OrdinaryError
            }
            export extern "C" fn probe() {
                defer print("entry")
                work() catch print("caught")
            }
        ''', 'first\n')

    def test_ordinary_failure_keeps_lifo_cleanup_and_releases_owners(self):
        self.assert_boundary('''
            import "base:mem"
            error Error { include mem.Error, OrdinaryError = "ordinary error" }
            fn inner() -> Error!void {
                mut heap = system_allocator()
                let data = try buffer(u8, mut heap, 1)
                defer assert_equal(data.len, 1)
                defer print("inner first")
                defer print("inner second")
                fail Error.OrdinaryError
            }
            fn outer() -> Error!void {
                mut heap = system_allocator()
                let data = try buffer(u8, mut heap, 1)
                defer assert_equal(data.len, 1)
                defer print("outer")
                try inner()
                return
            }
            export extern "C" fn probe() {
                outer() catch print("caught")
                assert_equal(live_allocations(), 0)
            }
        ''', 'inner second\ninner first\nouter\ncaught\n', trap=False, live=0)

    def test_host_abort_skips_guest_cleanup_and_restores_bookkeeping(self):
        ir = lower(self.checked('''
            import "base:mem"
            error Error { include mem.Error }
            fn work() -> Error!void {
                mut heap = system_allocator()
                let data = try buffer(u8, mut heap, 1)
                defer assert_equal(data.len, 1)
                defer print("deferred")
                print("abort")
                return
            }
            export extern "C" fn probe() { work() catch print("caught") }
        '''))
        lines = []
        def output(line):
            lines.append(line)
            raise KeyboardInterrupt()
        vm = Interpreter(ir, output)
        with self.assertRaises(KeyboardInterrupt):
            vm.run('probe')
        self.assertEqual(lines, ['abort'])
        self.assertEqual(vm.live, 1)
        self.assert_bookkeeping_restored(vm)


if __name__ == '__main__':
    unittest.main()
