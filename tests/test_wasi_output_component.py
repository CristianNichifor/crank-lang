"""Private WASI 0.2 stdout adapter exercised through Wasmtime's canonical ABI."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

from tools.checks.wasm_output_component import encode_writer


@unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
class WasiOutputTests(unittest.TestCase):
    def setUp(self):
        import wasmtime
        from wasmtime import component

        self.engine = wasmtime.Engine()
        self.loaded = component.Component(self.engine, encode_writer())
        self.store = wasmtime.Store(self.engine)
        self.linker = component.Linker(self.engine)

    def invoke(self, payload):
        result = self.run_guest(self.store, 5_000_000_000, payload)
        self.run_guest.post_return(self.store)
        return result.accepted, result.status

    def test_real_stdout(self):
        import wasmtime

        self.assertEqual(set(self.loaded.type.imports(self.engine)), {
            'wasi:io/poll@0.2.3', 'wasi:io/streams@0.2.3', 'wasi:io/error@0.2.3',
            'wasi:cli/stdout@0.2.3', 'wasi:clocks/monotonic-clock@0.2.3',
        })
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'stdout.bin'
            config = wasmtime.WasiConfig()
            config.stdout_file = str(output)
            self.store.set_wasi(config)
            self.linker.add_wasip2()
            try:
                self.run_guest = self.linker.instantiate(self.store, self.loaded).get_func(self.store, 'run')
                data = bytes(range(256)) * 16
                self.assertEqual(self.invoke(b''), (0, 'complete'))
                self.assertEqual(self.invoke(data + b'!'), (0, 'invalid-length'))
                self.assertEqual(self.invoke(data), (4096, 'complete'))
                self.assertEqual(self.invoke(b'abc'), (3, 'complete'))
                self.assertEqual(self.invoke(bytes(65536 - 64)), (0, 'invalid-length'))
                with self.assertRaises((wasmtime.Trap, wasmtime.WasmtimeError)):
                    self.invoke(bytes(65536 - 63))
            finally:
                self.store.close()
            self.assertEqual(output.read_bytes(), data + b'abc')

    def controlled_host(self):
        from wasmtime import component

        stream, pollable, error = 77, 78, 79
        self.events = []
        self.error_type = error

        def drop(store, rep):
            self.events.append(('drop', rep))

        def subscribe(store, resource):
            self.assertEqual(resource.to_host(store).rep, 1)
            return component.ResourceHost.own(2, pollable)

        def timer(store, delay):
            self.events.append(('timer', delay))
            return component.ResourceHost.own(3, pollable)

        def poll(store, items):
            self.assertEqual([x.to_host(store).rep for x in items], [2, 3])
            self.events.append('poll')
            return next(self.ready)

        def check(store, resource):
            self.assertEqual(resource.to_host(store).rep, 1)
            self.events.append('check')
            return next(self.credits)

        def write(store, resource, data):
            self.assertEqual(resource.to_host(store).rep, 1)
            self.events.append(('write', data))
            return next(self.writes)

        def flush(store, resource):
            self.assertEqual(resource.to_host(store).rep, 1)
            self.events.append('flush')
            return self.flush_result

        with self.linker.root() as root:
            with root.add_instance('wasi:io/poll@0.2.3') as interface:
                interface.add_resource('pollable', component.ResourceType.host(pollable), drop)
                interface.add_func('poll', poll)
            with root.add_instance('wasi:io/error@0.2.3') as interface:
                interface.add_resource('error', component.ResourceType.host(error), drop)
            with root.add_instance('wasi:io/streams@0.2.3') as interface:
                interface.add_resource('output-stream', component.ResourceType.host(stream), drop)
                interface.add_func('[method]output-stream.subscribe', subscribe)
                interface.add_func('[method]output-stream.check-write', check)
                interface.add_func('[method]output-stream.write', write)
                interface.add_func('[method]output-stream.flush', flush)
            with root.add_instance('wasi:cli/stdout@0.2.3') as interface:
                interface.add_func('get-stdout', lambda store: component.ResourceHost.own(1, stream))
            with root.add_instance('wasi:clocks/monotonic-clock@0.2.3') as interface:
                interface.add_func('subscribe-duration', timer)
        self.run_guest = self.linker.instantiate(self.store, self.loaded).get_func(self.store, 'run')

    def test_partial_writes_and_backpressure(self):
        from wasmtime.component import Variant

        self.controlled_host()
        self.ready = iter([[0]] * 4)
        self.credits = iter([0, 2, 1 << 32, 1])
        self.writes = iter([Variant('ok'), Variant('ok')])
        self.flush_result = Variant('ok')
        self.assertEqual(self.invoke(b'abcde'), (5, 'complete'))
        self.assertEqual(self.events, [
            ('timer', 5_000_000_000), 'poll', 'check', 'poll', 'check', ('write', b'ab'),
            'poll', 'check', ('write', b'cde'), 'flush', 'poll', 'check',
            ('drop', 3), ('drop', 2), ('drop', 1),
        ])

    def test_failure_retains_accepted_prefix(self):
        from wasmtime.component import ResourceHost, Variant

        self.controlled_host()
        ok = Variant('ok')
        cases = [
            ('would-block', [0, 0], [], ok, [[0], [0]], 0),
            ('deadline', [2], [ok], ok, [[0], [0, 1]], 2),
            ('closed', [2, None], [ok], ok, [[0], [0]], 2),
            ('closed', [2, 3], [ok, Variant('err', None)], ok, [[0], [0]], 2),
            ('deadline', [5], [ok], ok, [[0], [1]], 5),
            ('last-operation-failed', [ResourceHost.own(4, self.error_type)], [], ok, [[0]], 0),
            ('last-operation-failed', [2, 3], [ok, Variant('err', ResourceHost.own(4, self.error_type))], ok, [[0], [0]], 2),
            ('last-operation-failed', [5], [ok], Variant('err', ResourceHost.own(4, self.error_type)), [[0]], 5),
        ]
        for status, credits, writes, flush, ready, accepted in cases:
            with self.subTest(status=status, credits=credits):
                self.events.clear()
                self.ready = iter(ready)
                self.credits = iter(credits)
                self.writes = iter(writes)
                self.flush_result = flush
                self.assertEqual(self.invoke(b'abcde'), (accepted, status))
                drops = [event for event in self.events if event[0] == 'drop']
                error = [('drop', 4)] if status == 'last-operation-failed' else []
                self.assertEqual(drops, error + [('drop', 3), ('drop', 2), ('drop', 1)])
