"""Private WASI 0.2 stdout adapter exercised through Wasmtime's canonical ABI."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.shared.wasm_output_component import (
    encode_borrowed_writer, encode_cancellable_writer, encode_writer,
)


@unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs the wasmtime Python bindings')
class WasiOutputTests(unittest.TestCase):
    def setUp(self):
        import wasmtime
        from wasmtime import component

        self.engine = wasmtime.Engine()
        self.loaded = component.Component(self.engine, encode_writer())
        self.store = wasmtime.Store(self.engine)
        self.linker = component.Linker(self.engine)

    def invoke(self, payload, *extra):
        result = self.run_guest(self.store, 5_000_000_000, payload, *extra)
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

    def test_real_stdout_borrows_independent_signal(self):
        import wasmtime
        from wasmtime import component

        writer = component.Component(self.engine, encode_cancellable_writer())
        self.assertEqual(set(writer.type.imports(self.engine)), set(self.loaded.type.imports(self.engine)))
        fixture = Path(__file__).parent / 'fixtures/wasi-pollable-source.wat'
        source = component.Component(self.engine, wasmtime.wat2wasm(fixture.read_text(encoding='utf-8')))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'stdout.bin'
            config = wasmtime.WasiConfig()
            config.stdout_file = str(output)
            self.store.set_wasi(config)
            self.linker.add_wasip2()
            try:
                signals = self.linker.instantiate(self.store, source)
                self.run_guest = self.linker.instantiate(self.store, writer).get_func(self.store, 'run')
                for name, args in [('signalled', ()), ('start', (60_000_000_000,))]:
                    start = signals.get_func(self.store, name)
                    owner = start(self.store, *args)
                    start.post_return(self.store)
                    try:
                        self.assertEqual(self.invoke(b'', owner), (0, 'complete'))
                        self.assertEqual(self.invoke(bytes(4097), owner), (0, 'invalid-length'))
                        for data in (b'abc', bytes(range(256))):
                            expected = (0, 'cancelled') if name == 'signalled' else (len(data), 'complete')
                            self.assertEqual(self.invoke(data, owner), expected)
                    finally:
                        owner.drop(self.store)
            finally:
                self.store.close()
            self.assertEqual(output.read_bytes(), b'abc' + bytes(range(256)))

    def controlled_host(self, *, cancel=False):
        from wasmtime import component

        stream, pollable, error = 77, 78, 79
        self.events = []
        self.error_type = error
        self.pollable_type = pollable
        self.stream_type = stream
        self.open_delay = self.subscribe_delay = 0
        now = deadline = 0

        def drop(store, rep):
            self.events.append(('drop', rep))

        def open_output(store):
            nonlocal now
            now += self.open_delay
            return component.ResourceHost.own(1, stream)

        def subscribe(store, resource):
            nonlocal now
            self.assertEqual(resource.to_host(store).rep, 1)
            now += self.subscribe_delay
            return component.ResourceHost.own(2, pollable)

        def timer(store, delay):
            nonlocal deadline
            deadline = now + delay
            self.events.append(('timer', delay))
            return component.ResourceHost.own(3, pollable)

        def poll(store, items):
            self.assertEqual([x.to_host(store).rep for x in items], [2, 3, 5] if cancel else [2, 3])
            self.events.append('poll')
            if now >= deadline:
                return [0, 1]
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
                interface.add_func('get-stdout', open_output)
            with root.add_instance('wasi:clocks/monotonic-clock@0.2.3') as interface:
                interface.add_func('subscribe-duration', timer)
        writer = component.Component(self.engine, encode_cancellable_writer()) if cancel else self.loaded
        self.run_guest = self.linker.instantiate(self.store, writer).get_func(self.store, 'run')

    def test_deadline_covers_output_setup(self):
        from wasmtime import component

        self.controlled_host()
        borrowed = component.Component(self.engine, encode_borrowed_writer())
        borrow_run = self.linker.instantiate(self.store, borrowed).get_func(self.store, 'run')
        delay = 5_000_000_000
        for setup, use_borrow in [('open', False), ('subscribe', False), ('subscribe', True)]:
            with self.subTest(setup=setup, borrowed=use_borrow):
                self.open_delay = delay if setup == 'open' else 0
                self.subscribe_delay = delay if setup == 'subscribe' else 0
                self.events.clear()
                self.ready = iter([[0], [0]])
                self.credits = iter([1, 1])
                self.writes = iter([component.Variant('ok')])
                self.flush_result = component.Variant('ok')
                expected = [('timer', delay), 'poll', ('drop', 3), ('drop', 2)]
                if use_borrow:
                    self.run_guest = borrow_run
                    owner = component.ResourceHost.own(1, self.stream_type).to_any(self.store)
                    try:
                        self.assertEqual(self.invoke(b'a', owner), (0, 'deadline'))
                        self.assertEqual(self.events, expected)
                    finally:
                        owner.drop(self.store)
                else:
                    self.assertEqual(self.invoke(b'a'), (0, 'deadline'))
                    self.assertEqual(self.events, expected + [('drop', 1)])

    def test_cancel_during_output(self):
        from wasmtime.component import ResourceHost, Variant

        self.controlled_host(cancel=True)
        owner = ResourceHost.own(5, self.pollable_type).to_any(self.store)
        ok = Variant('ok')
        # All three indices can be ready in any order. Never retry a prefix
        # accepted by write, even if cancellation wins during flush.
        cases = [
            ([[0, 1, 2]], [], [], 0, 'cancelled'),
            ([[0], [2]], [0], [], 0, 'cancelled'),
            ([[0], [2, 0, 1]], [2], [ok], 2, 'cancelled'),
            ([[0], [0, 1]], [2], [ok], 2, 'deadline'),
            ([[0], [0, 2]], [5], [ok], 5, 'cancelled'),
        ]
        try:
            self.assertEqual(self.invoke(b'', owner), (0, 'complete'))
            self.assertEqual(self.invoke(bytes(4097), owner), (0, 'invalid-length'))
            self.assertEqual(self.events, [])
            for ready, credits, writes, accepted, status in cases:
                with self.subTest(ready=ready, credits=credits):
                    self.events.clear()
                    self.ready = iter(ready)
                    self.credits = iter(credits)
                    self.writes = iter(writes)
                    self.flush_result = ok
                    self.assertEqual(self.invoke(b'abcde', owner), (accepted, status))
                    expected = [('timer', 5_000_000_000), 'poll']
                    if credits:
                        expected.append('check')
                        if accepted:
                            expected.append(('write', b'abcde'[:accepted]))
                        if accepted == 5:
                            expected.append('flush')
                        expected.append('poll')
                    self.assertEqual(self.events, expected + [('drop', 3), ('drop', 2), ('drop', 1)])
            # A failed write is final. A later cancellation must not mask
            # its error or cause the accepted prefix to be sent again.
            self.events.clear()
            self.ready = iter([[0], [0], [2]])
            self.credits = iter([2, 3])
            failure = ResourceHost.own(4, self.error_type)
            self.writes = iter([ok, Variant('err', failure)])
            self.assertEqual(self.invoke(b'abcde', owner), (2, 'last-operation-failed'))
            self.assertEqual(self.events, [
                ('timer', 5_000_000_000), 'poll', 'check', ('write', b'ab'),
                'poll', 'check', ('write', b'cde'), ('drop', 4),
                ('drop', 3), ('drop', 2), ('drop', 1),
            ])
        finally:
            owner.drop(self.store)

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
