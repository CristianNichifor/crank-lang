"""An isolated WASI 0.2 resource proof; production components still reject imports."""
import importlib.util
import os
import sys
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import Module, _read_uleb, call, local_get
from crank_lang.backends.shared.wasm_component import encode_component


FIXTURE = Path(__file__).parent / 'fixtures' / 'wasi-pollable-import.wat'

# This mock represents the lowered canonical ABI boundary, not a component
# resource table. The actual component validator test below is independent.
HOST = '''import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
const bytes = await readFile(process.argv[2]);
const alive = new Map([[1, true], [2, false]]);
const calls = [];
const poll = {
    ready(handle) {
        assert(alive.has(handle), 'borrow of invalid or dropped resource');
        calls.push(['ready', handle]);
        return Number(alive.get(handle));
    },
    drop(handle) {
        assert(alive.delete(handle), 'invalid or duplicate drop');
        calls.push(['drop', handle]);
    },
};
const {instance} = await WebAssembly.instantiate(bytes, {poll});
const consume = instance.exports.consume;
assert.equal(consume(1), 1);
assert.equal(consume(2), 0);
assert.deepEqual(calls, [['ready', 1], ['drop', 1], ['ready', 2], ['drop', 2]]);
assert.equal(alive.size, 0);
assert.throws(() => consume(1), /invalid or dropped resource/);
assert.throws(() => consume(99), /invalid or dropped resource/);
assert.equal(calls.length, 4);
'''


def guest_binary():
    """The core function in the fixture, using the existing core encoder."""
    module = Module()
    ready = module.import_function('poll', 'ready', ('i32',), 'i32')
    drop = module.import_function('poll', 'drop', ('i32',), None)
    consume = module.declare_function(('i32',), 'i32', 'consume')
    module.define_function(consume, (), local_get(0) + call(ready) + local_get(0) + call(drop))
    return module.encode()


def embedded_core(component):
    """Read the fixture's single core module from a component binary."""
    at, modules = 8, []
    while at < len(component):
        kind = component[at]
        length, start = _read_uleb(component, at + 1)
        at = start + length
        if kind == 1:
            modules.append(component[start:at])
    if len(modules) != 1:
        raise ValueError('The fixture must contain exactly one core module')
    return modules[0]


class WasiResourceImportTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_real_clock_pollable(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        store = wasmtime.Store(engine)
        store.set_wasi(wasmtime.WasiConfig())
        wat = FIXTURE.with_name('wasi-pollable-clock.wat').read_text(encoding='utf-8')
        loaded = component.Component(engine, wasmtime.wat2wasm(wat))
        run = linker.instantiate(store, loaded).get_func(store, 'run')
        for _ in range(3):
            self.assertIs(run(store), True)
            run.post_return(store)

        # The real provider must not receive another borrow after the drop.
        stale = wat.replace('call $drop))', 'call $drop local.get $owner call $check drop))')
        self.assertNotEqual(stale, wat)
        invalid = component.Component(engine, wasmtime.wat2wasm(stale))
        run = linker.instantiate(store, invalid).get_func(store, 'run')
        with self.assertRaisesRegex(wasmtime.WasmtimeError, 'unknown handle index'):
            run(store)

    @unittest.skipUnless(sys.platform == 'linux' and importlib.util.find_spec('wasmtime'),
                         'needs Linux pipes and Wasmtime Python bindings')
    def test_real_input_and_deadline_poll(self):
        helper = FIXTURE.parents[1] / 'support/wasi-pollable-input.py'
        # Without a read, buffered data stays ready. A single-byte read must
        # distinguish all byte values from a deadline or an actual stream end.
        cases = [
            (b'', False, False, 1_000_000, [2] * 3),
            (b'x', False, False, 5_000_000_000, [1] * 3),
            (b'', True, False, 1_000_000, [256] * 3),
            (b'\x00\x80\xff', True, False, 5_000_000_000, [0, 128, 255]),
            (b'x', True, True, 5_000_000_000, [120, 257, 257]),
        ]
        for data, consume, close, delay, expected in cases:
            rd, wr = os.pipe()
            with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
                with self.subTest(data=data, consume=consume):
                    writer.write(data)
                    if close:
                        writer.close()
                    command = [sys.executable, str(helper), str(delay)]
                    if consume:
                        command.append('--read')
                    result = subprocess.run(command, stdin=reader, text=True, capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(), list(map(str, expected)))

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_input_stream_cannot_close_with_a_live_subscription(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        store = wasmtime.Store(engine)
        store.set_wasi(wasmtime.WasiConfig())
        wat = FIXTURE.with_name('wasi-pollable-input.wat').read_text(encoding='utf-8')
        leaked = wat.replace('(call $drop (i32.load (i32.const 0)))', '')
        self.assertNotEqual(leaked, wat)
        invalid = component.Component(engine, wasmtime.wat2wasm(leaked))
        run = linker.instantiate(store, invalid).get_func(store, 'run')
        with self.assertRaisesRegex(wasmtime.WasmtimeError, 'resource has children'):
            run(store, 1_000_000, True)

    def run_guest(self, binary):
        with tempfile.TemporaryDirectory() as directory:
            module = Path(directory) / 'guest.wasm'
            host = Path(directory) / 'host.mjs'
            module.write_bytes(binary)
            host.write_text(HOST, encoding='utf-8')
            done = subprocess.run(['node', str(host), str(module)], capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_existing_component_encoder_still_rejects_imports(self):
        with self.assertRaisesRegex(ValueError, 'without imports'):
            encode_component(guest_binary(), [])

    @unittest.skipUnless(shutil.which('node'), 'needs node for the core Wasm guest')
    def test_core_guest_borrows_then_drops_once(self):
        self.run_guest(guest_binary())

    @unittest.skipUnless(shutil.which('wasm-tools') or importlib.util.find_spec('wasmtime'),
                         'needs a component validator (wasm-tools or wasmtime Python bindings)')
    def test_component_resource_import_validates(self):
        if shutil.which('wasm-tools'):
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / 'pollable.component.wasm'
                for command in (['wasm-tools', 'parse', str(FIXTURE), '-o', str(output)],
                                ['wasm-tools', 'validate', '--features', 'component-model', str(output)]):
                    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                binary = output.read_bytes()
        else:
            import wasmtime
            from wasmtime import component
            binary = wasmtime.wat2wasm(FIXTURE.read_text(encoding='utf-8'))
            component.Component(wasmtime.Engine(), binary)
        # Execute the core code from the validated fixture as well as the
        # hand-built core proof, when the local environment supports Node.
        if shutil.which('node'):
            self.run_guest(embedded_core(binary))


    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_imported_resource_ownership_in_component_runtime(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        wat = FIXTURE.read_text(encoding='utf-8')
        loaded = component.Component(engine, wasmtime.wat2wasm(wat))
        # The subset's import must also match Wasmtime's genuine WASI 0.2
        # interface. The controlled host below makes destruction observable.
        wasi = component.Linker(engine)
        wasi.add_wasip2()
        wasi.instantiate(wasmtime.Store(engine), loaded)

        alive = {1: True, 2: False, 3: True}
        calls = []
        resource_type = 77

        def ready(store, resource):
            self.assertFalse(resource.owned)
            host = resource.to_host(store)
            self.assertFalse(host.owned)
            self.assertEqual(host.type, resource_type)
            calls.append(('ready', host.rep))
            return alive[host.rep]

        def drop(store, rep):
            calls.append(('drop', rep))
            del alive[rep]

        linker = component.Linker(engine)
        with linker.root() as root:
            with root.add_instance('wasi:io/poll@0.2.3') as poll:
                poll.add_resource('pollable', component.ResourceType.host(resource_type), drop)
                poll.add_func('[method]pollable.ready', ready)

        store = wasmtime.Store(engine)
        instance = linker.instantiate(store, loaded)
        consume = instance.get_func(store, 'consume')
        for rep, expected in ((1, True), (2, False)):
            owner = component.ResourceHost.own(rep, resource_type).to_any(store)
            self.assertIs(consume(store, owner), expected)
            consume.post_return(store)
            self.assertNotIn(rep, alive)
            with self.assertRaises(ValueError):
                consume(store, owner)
        self.assertEqual(calls, [('ready', 1), ('drop', 1), ('ready', 2), ('drop', 2)])

        # Ownership and resource identities are checked at the lifted entry
        # point, before either host function is called. Use a fresh instance
        # after each expected failure because a trapped call may poison it.
        for value, error in ((component.ResourceHost.borrow(3, resource_type), 'borrow.*own'),
                             (component.ResourceHost.own(3, resource_type + 1), 'mismatched resource types')):
            with self.subTest(error=error):
                store = wasmtime.Store(engine)
                consume = linker.instantiate(store, loaded).get_func(store, 'consume')
                with self.assertRaisesRegex(wasmtime.WasmtimeError, error):
                    consume(store, value)
                self.assertEqual(len(calls), 4)
                self.assertEqual(alive, {3: True})

        # The same valid component type can wrap a buggy core implementation.
        # A second drop must trap in the actual canonical resource table, even
        # though the first drop already reached the host destructor.
        double_drop = wat.replace('call $drop)', 'call $drop\n      local.get $resource\n      call $drop)')
        self.assertNotEqual(double_drop, wat)
        invalid = component.Component(engine, wasmtime.wat2wasm(double_drop))
        store = wasmtime.Store(engine)
        consume = linker.instantiate(store, invalid).get_func(store, 'consume')
        with self.assertRaisesRegex(wasmtime.WasmtimeError, 'unknown handle index'):
            consume(store, component.ResourceHost.own(3, resource_type))
        self.assertEqual(calls[-2:], [('ready', 3), ('drop', 3)])
        self.assertEqual(alive, {})


if __name__ == '__main__':
    unittest.main()
