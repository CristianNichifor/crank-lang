"""An isolated WASI 0.2 resource proof; the generic component encoder still rejects imports."""
import importlib.util
import os
import sys
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.wasm_binary import Module, _read_uleb, call, const, local_get, local_tee
from crank_lang.backends.shared.wasm_component import encode_component
from crank_lang.backends.shared.wasm_input_component import (
    encode_cancellable_reader, encode_chunk_reader, encode_fill_reader, encode_filter, encode_input, input_guest,
)
from crank_lang.backends.shared.wasm_pollable_component import encode_clock, encode_consumer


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


def guest_binary(*, extra_import=False, double_drop=False):
    """The core function in the fixture, using the existing core encoder."""
    module = Module()
    ready = module.import_function('poll', 'ready', ('i32',), 'i32')
    drop = module.import_function('poll', 'drop', ('i32',), None)
    if extra_import:
        module.import_function('poll', 'start', ('i64',), 'i32')
    consume = module.declare_function(('i32',), 'i32', 'consume')
    release = local_get(0) + call(drop)
    module.define_function(consume, (), local_get(0) + call(ready) + release + (release if double_drop else b''))
    return module.encode()


def clock_binary(*, stale=False):
    """Use the ordinary core encoder for a timer, with no WAT translation."""
    module = Module()
    start = module.import_function('host', 'start', ('i64',), 'i32')
    wait = module.import_function('host', 'wait', ('i32',), None)
    check = module.import_function('host', 'check', ('i32',), 'i32')
    drop = module.import_function('host', 'drop', ('i32',), None)
    run = module.declare_function((), 'i32', 'run')
    code = (const(1_000_000, 'i64') + call(start) + local_tee(0) + call(wait)
            + local_get(0) + call(check) + local_get(0) + call(drop))
    if stale:
        code += local_get(0) + call(check) + b'\x1a'  # discard the second result
    module.define_function(run, ('i32',), code)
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
    def test_generated_component_import_scope(self):
        consumer = encode_consumer(guest_binary())
        clock = encode_clock(clock_binary())
        self.assertEqual(embedded_core(consumer), guest_binary())
        self.assertEqual(embedded_core(clock), clock_binary())
        self.assertNotIn(b'wasi:clocks/', consumer)
        self.assertNotIn(b'[method]pollable.block', consumer)
        self.assertIn(b'wasi:clocks/monotonic-clock@0.2.3', clock)
        for binary in (consumer, clock):
            self.assertIn(b'wasi:io/poll@0.2.3', binary)

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_generated_clock_component(self):
        import wasmtime
        from wasmtime import component

        self.check_clock(encode_clock(clock_binary()), encode_clock(clock_binary(stale=True)))
        # Adding just one extra core import must fail validation even if
        # the module would never call the requested function.
        with self.assertRaises(wasmtime.WasmtimeError):
            component.Component(wasmtime.Engine(), encode_consumer(guest_binary(extra_import=True)))

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_real_clock_pollable(self):
        import wasmtime

        wat = FIXTURE.with_name('wasi-pollable-clock.wat').read_text(encoding='utf-8')
        stale = wat.replace('call $drop))', 'call $drop local.get $owner call $check drop))')
        self.assertNotEqual(stale, wat)
        self.check_clock(wasmtime.wat2wasm(wat), wasmtime.wat2wasm(stale))

    def check_clock(self, binary, stale):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        store = wasmtime.Store(engine)
        store.set_wasi(wasmtime.WasiConfig())
        loaded = component.Component(engine, binary)
        run = linker.instantiate(store, loaded).get_func(store, 'run')
        for _ in range(3):
            self.assertIs(run(store), True)
            run.post_return(store)

        # The real provider must not receive another borrow after the drop.
        invalid = component.Component(engine, stale)
        run = linker.instantiate(store, invalid).get_func(store, 'run')
        with self.assertRaisesRegex(wasmtime.WasmtimeError, 'unknown handle index'):
            run(store)

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_input_component_import_scope(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        loaded = component.Component(engine, encode_input(input_guest()))
        chunks = component.Component(engine, encode_chunk_reader())
        fill = component.Component(engine, encode_fill_reader())
        self.assertEqual(set(chunks.type.imports(engine)), set(loaded.type.imports(engine)))
        self.assertEqual(set(fill.type.imports(engine)), set(loaded.type.imports(engine)))
        cancellable = component.Component(engine, encode_cancellable_reader())
        self.assertEqual(set(cancellable.type.imports(engine)), set(loaded.type.imports(engine)))
        self.assertEqual(set(loaded.type.imports(engine)), {
            'wasi:cli/stdin@0.2.3', 'wasi:clocks/monotonic-clock@0.2.3',
            'wasi:io/error@0.2.3', 'wasi:io/poll@0.2.3', 'wasi:io/streams@0.2.3',
        })
        with self.assertRaises(wasmtime.WasmtimeError):
            component.Component(engine, encode_clock(input_guest()))
        with self.assertRaisesRegex(ValueError, 'without imports'):
            encode_component(input_guest(), [])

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
        for mode in ('--binary', '--wat'):
            for data, consume, close, delay, expected in cases:
                with self.subTest(data=data, consume=consume, mode=mode):
                    rd, wr = os.pipe()
                    with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
                        writer.write(data)
                        if close:
                            writer.close()
                        command = [sys.executable, str(helper), str(delay), mode]
                        if consume:
                            command.append('--read')
                        result = subprocess.run(command, stdin=reader, text=True, capture_output=True, timeout=15)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.splitlines(), list(map(str, expected)))

    @unittest.skipUnless(sys.platform == 'linux' and importlib.util.find_spec('wasmtime'),
                         'needs Linux pipes and Wasmtime Python bindings')
    def test_chunk_reads_preserve_bounds_and_prior_results(self):
        helper = FIXTURE.parents[1] / 'support/wasi-pollable-input.py'
        maximum = bytes(range(256)) * 16
        cases = [
            # Invalid limits must leave the following bytes untouched. Keep
            # earlier lists alive through later calls that overwrite scratch.
            (b'\x00\xffabcde', [0, 2, 4097, 3, 0xffffffff, 128, 128],
             ['invalid-length', '00ff', 'invalid-length', '616263', 'invalid-length', '6465', 'closed']),
            (maximum, [4096, 4096], [maximum.hex(), 'closed']),
        ]
        for data, limits, expected in cases:
            with self.subTest(limits=limits):
                command = [sys.executable, str(helper), '5000000000', '--chunks', *map(str, limits)]
                result = subprocess.run(command, input=data, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.decode().splitlines(), expected)

    @unittest.skipUnless(sys.platform == 'linux' and importlib.util.find_spec('wasmtime'),
                         'needs Linux pipes and Wasmtime Python bindings')
    def test_chunk_read_deadline_with_writer_open(self):
        helper = FIXTURE.parents[1] / 'support/wasi-pollable-input.py'
        rd, wr = os.pipe()
        with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb'):
            result = subprocess.run([sys.executable, str(helper), '1000000', '--chunks', '4096', '32'],
                                    stdin=reader, text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['deadline', 'deadline'])

    @unittest.skipUnless(sys.platform == 'linux' and importlib.util.find_spec('wasmtime'),
                         'needs Linux pipes and Wasmtime Python bindings')
    def test_fill_reads_retain_partial_data(self):
        helper = FIXTURE.parents[1] / 'support/wasi-pollable-input.py'
        maximum = bytes(range(256)) * 16
        cases = [
            (maximum, [0, 4097, 4096, 1], ['invalid-length:', 'invalid-length:',
                                          'complete:' + maximum.hex(), 'closed:']),
            (maximum[:600], [257, 512], ['complete:' + maximum[:257].hex(), 'closed:' + maximum[257:600].hex()]),
        ]
        for data, limits, expected in cases:
            with self.subTest(limits=limits):
                command = [sys.executable, str(helper), '5000000000', '--fill', *map(str, limits)]
                result = subprocess.run(command, input=data, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.decode().splitlines(), expected)

        # Leave the writer open after a short input. The read must return
        # the prefix on timeout without waiting for the writer to close.
        rd, wr = os.pipe()
        with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
            writer.write(maximum[:300])
            result = subprocess.run([sys.executable, str(helper), '500000000', '--fill', '512'],
                                    stdin=reader, text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ['deadline:' + maximum[:300].hex()])

    @unittest.skipUnless(sys.platform == 'linux' and importlib.util.find_spec('wasmtime'),
                         'needs Linux pipes and Wasmtime Python bindings')
    def test_fill_with_independent_cancellation_pollable(self):
        helper = FIXTURE.parents[1] / 'support/wasi-pollable-input.py'
        # Wasmtime supplies a second timer owned by the caller. Keep the
        # pipe open, so an exhausted prefix cannot be mistaken for EOF.
        prefix = bytes(range(256)) + b'xyz'
        cases = [
            (5_000_000_000, 500_000_000, 'cancelled'),
            (500_000_000, 5_000_000_000, 'deadline'),
        ]
        for deadline, signal, status in cases:
            with self.subTest(status=status):
                rd, wr = os.pipe()
                with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
                    writer.write(prefix)
                    command = [sys.executable, str(helper), str(deadline), '--cancel', str(signal), '0', '512', '32']
                    result = subprocess.run(command, stdin=reader, text=True, capture_output=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines(),
                                     ['invalid-length:', status + ':' + prefix.hex(), status + ':'])

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_fill_uses_one_timer_and_drops_children_first(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        events = []
        pollable, stream, error = 77, 78, 79
        open_delay = subscribe_delay = 0
        now = deadline = 0

        def drop(store, rep):
            events.append(('drop', rep))

        def open_input(store):
            nonlocal now
            now += open_delay
            return component.ResourceHost.own(3, stream)

        def timer(store, delay):
            nonlocal deadline
            deadline = now + delay
            events.append(('timer', delay))
            return component.ResourceHost.own(2, pollable)

        def poll(store, items):
            events.append(('poll', [item.to_host(store).rep for item in items]))
            if now >= deadline:
                return [0, 1]
            # Input wins first. Simultaneous readiness on the next poll
            # must stop the loop before a second read.
            return next(readiness)

        def subscribe(store, resource):
            nonlocal now
            self.assertEqual(resource.to_host(store).rep, 3)
            now += subscribe_delay
            return component.ResourceHost.own(1, pollable)

        def read(store, resource, limit):
            self.assertEqual(resource.to_host(store).rep, 3)
            events.append(('read', limit))
            return next(reads)

        with linker.root() as root:
            with root.add_instance('wasi:io/poll@0.2.3') as interface:
                interface.add_resource('pollable', component.ResourceType.host(pollable), drop)
                interface.add_func('poll', poll)
            with root.add_instance('wasi:io/error@0.2.3') as interface:
                interface.add_resource('error', component.ResourceType.host(error), drop)
            with root.add_instance('wasi:io/streams@0.2.3') as interface:
                interface.add_resource('input-stream', component.ResourceType.host(stream), drop)
                interface.add_func('[method]input-stream.subscribe', subscribe)
                interface.add_func('[method]input-stream.read', read)
            with root.add_instance('wasi:cli/stdin@0.2.3') as interface:
                interface.add_func('get-stdin', open_input)
            with root.add_instance('wasi:clocks/monotonic-clock@0.2.3') as interface:
                interface.add_func('subscribe-duration', timer)
        store = wasmtime.Store(engine)
        loaded = component.Component(engine, encode_fill_reader())
        run = linker.instantiate(store, loaded).get_func(store, 'run')
        self.assertEqual(vars(run(store, 123, 0)), {'status': 'invalid-length', 'data': b''})
        run.post_return(store)
        self.assertEqual(events, [])
        failure = component.ResourceHost.own(4, error)
        for status, second, result in [('deadline', [0, 1], None), ('would-block', [0], b''),
                                       ('last-operation-failed', [0], failure)]:
            with self.subTest(status=status):
                events.clear()
                readiness = iter([[0], second])
                reads = iter([b'abc', result])
                self.assertEqual(vars(run(store, 123, 32)), {'status': status, 'data': b'abc'})
                run.post_return(store)
                expected = [('timer', 123), ('poll', [1, 2]), ('read', 32), ('poll', [1, 2])]
                if status != 'deadline':
                    expected.append(('read', 29))
                if status == 'last-operation-failed':
                    expected.append(('drop', 4))
                self.assertEqual(events, expected + [('drop', 2), ('drop', 1), ('drop', 3)])

        identity = wasmtime.wat2wasm('(module (func (export "transform") (param i32) (result i32) local.get 0))')
        borrowed = component.Component(engine, encode_filter(identity))
        borrow_run = linker.instantiate(store, borrowed).get_func(store, 'run')
        source = component.ResourceHost.own(3, stream).to_any(store)
        try:
            for setup, entry, args in [('open', run, ()), ('subscribe', run, ()),
                                       ('subscribe', borrow_run, (source,))]:
                with self.subTest(setup=setup, borrowed=bool(args)):
                    open_delay = 123 if setup == 'open' else 0
                    subscribe_delay = 123 if setup == 'subscribe' else 0
                    events.clear()
                    readiness = iter([[0]])
                    reads = iter([b'a'])
                    result = entry(store, 123, 1, *args)
                    entry.post_return(store)
                    self.assertEqual(vars(result), {'status': 'deadline', 'data': b''})
                    expected = [('timer', 123), ('poll', [1, 2]), ('drop', 2), ('drop', 1)]
                    self.assertEqual(events, expected if args else expected + [('drop', 3)])
        finally:
            source.drop(store)
        open_delay = subscribe_delay = 0

        # Reuse the same host owner across lifted calls. Even simultaneous
        # readiness cannot trigger another read after cancellation.
        loaded = component.Component(engine, encode_cancellable_reader())
        run = linker.instantiate(store, loaded).get_func(store, 'run')
        owner = component.ResourceHost.own(5, pollable).to_any(store)
        try:
            events.clear()
            readiness = iter([[0, 2]])
            reads = iter([])
            self.assertEqual(vars(run(store, 123, 32, owner)), {'status': 'cancelled', 'data': b''})
            run.post_return(store)
            self.assertEqual(events, [('timer', 123), ('poll', [1, 2, 5]),
                                      ('drop', 2), ('drop', 1), ('drop', 3)])
            for indices in ([2], [1, 0, 2], [2, 1, 0]):
                with self.subTest(indices=indices):
                    events.clear()
                    readiness = iter([[0], indices])
                    reads = iter([b'abc'])
                    self.assertEqual(vars(run(store, 123, 32, owner)), {'status': 'cancelled', 'data': b'abc'})
                    run.post_return(store)
                    self.assertEqual(events, [('timer', 123), ('poll', [1, 2, 5]), ('read', 32),
                                              ('poll', [1, 2, 5]), ('drop', 2), ('drop', 1), ('drop', 3)])
        finally:
            owner.drop(store)

    @unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
    def test_input_stream_cannot_close_with_a_live_subscription(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        wat = FIXTURE.with_name('wasi-pollable-input.wat').read_text(encoding='utf-8')
        leaked = wat.replace('(call $drop (i32.load (i32.const 0)))', '')
        self.assertNotEqual(leaked, wat)
        for mode, binary in [('wat', wasmtime.wat2wasm(leaked)),
                             ('binary', encode_input(input_guest(leak_subscription=True)))]:
            with self.subTest(mode=mode):
                store = wasmtime.Store(engine)
                store.set_wasi(wasmtime.WasiConfig())
                invalid = component.Component(engine, binary)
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

        wat = FIXTURE.read_text(encoding='utf-8')
        double_drop = wat.replace('call $drop)', 'call $drop\n      local.get $resource\n      call $drop)')
        self.assertNotEqual(double_drop, wat)
        reference = wasmtime.wat2wasm(wat)
        invalid = wasmtime.wat2wasm(double_drop)
        with self.subTest(adapter='wat'):
            self.check_consumer(reference, invalid)
        with self.subTest(adapter='binary'):
            self.check_consumer(encode_consumer(guest_binary()), encode_consumer(guest_binary(double_drop=True)))

    def check_consumer(self, binary, double_drop):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        loaded = component.Component(engine, binary)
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
        invalid = component.Component(engine, double_drop)
        store = wasmtime.Store(engine)
        consume = linker.instantiate(store, invalid).get_func(store, 'consume')
        with self.assertRaisesRegex(wasmtime.WasmtimeError, 'unknown handle index'):
            consume(store, component.ResourceHost.own(3, resource_type))
        self.assertEqual(calls[-2:], [('ready', 3), ('drop', 3)])
        self.assertEqual(alive, {})


if __name__ == '__main__':
    unittest.main()
