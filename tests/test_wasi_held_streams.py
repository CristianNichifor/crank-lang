"""Crank byte transforms on borrowed WASI resources, including an already-connected TCP pair."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from crank_lang.tooling.wasm_held_streams import HeldFilter, Progress, _STDIO, _call, build_filter
from crank_lang.backends.shared.wasm_input_component import encode_filter, input_guest
from crank_lang.backends.shared.wasm_output_component import encode_borrowed_writer


FILTER = Path(__file__).parent / 'fixtures/wasi-stream-filter.crk'
ROOT = FILTER.parents[2]
CLI = [sys.executable, str(ROOT / 'crank'), 'run-wasi-filter']
GRANTS = ['--allow-stdin', '--allow-stdout']
ERROR_TYPE = 80


class FileDrainTests(unittest.TestCase):
    def test_cancelled_file_flush_yields_without_replaying_or_extending_the_deadline(self):
        # A partial write blocks, then cancellation arrives while retrying the suffix.
        # Let the caller advance time between attempts to confirm the prefix.
        adapter = HeldFilter.__new__(HeldFilter)
        adapter.store, adapter.reader, adapter.writer, adapter.drain = range(4)
        adapter.cancellable = True
        adapter.wait_output = None
        for end, expected in [('complete', 'cancelled'), ('last-operation-failed', 'last-operation-failed'),
                              ('expired', 'deadline')]:
            replies = [SimpleNamespace(status='complete', data=b'abcd'), b'ABCD',
                       SimpleNamespace(accepted=2, status='would-block'),
                       SimpleNamespace(accepted=0, status='cancelled'),
                       SimpleNamespace(status='would-block'), SimpleNamespace(status=end)]
            module = 'crank_lang.tooling.wasm_held_streams'
            with self.subTest(end=end), patch(module + '.monotonic_ns', return_value=0) as clock, \
                    patch(module + '._call', side_effect=replies) as call, patch(module + '.sleep') as sleep:
                steps = adapter.steps('source', 'target', 4, 10, frames=2, cancel='stop')
                self.assertEqual(next(steps), Progress(4, 2, 'would-block'))
                clock.return_value = 4_000_000
                self.assertEqual(next(steps), Progress(4, 2, 'would-block'))
                self.assertEqual(call.call_args.args, (0, 3, 'run', 6_000_000, b'', 'target'))
                clock.return_value = 10_000_000 if end == 'expired' else 9_000_000
                self.assertEqual(list(steps), [Progress(4, 2, expected)])
                self.assertEqual(call.call_count, 5 if end == 'expired' else 6)
                if end != 'expired':
                    self.assertEqual(call.call_args.args, (0, 3, 'run', 1_000_000, b'', 'target'))
                sleep.assert_not_called()


class FilterContractTests(unittest.TestCase):
    def test_cli_requires_explicit_stream_grants_before_compiling(self):
        for grants in ([], ['--allow-stdin'], ['--allow-stdout'], ['--allow-stdi', '--allow-stdout']):
            with self.subTest(grants=grants):
                result = subprocess.run([*CLI, 'missing.crk', '--limit', '4', *grants],
                                        input=b'abcd', capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b'')
                self.assertIn(b'required', result.stderr)
                self.assertNotIn(b'missing.crk', result.stderr)

    def test_cli_validates_limits_before_loading_optional_wasmtime(self):
        command = [sys.executable, '-I', '-S', *CLI[1:], str(FILTER), *GRANTS]
        for options, message in [(['--limit', '4097'], b'--limit must'),
                                 (['--limit', '4', '--frames', '0'], b'--frames must'),
                                 (['--limit', '4', '--timeout-ms', '0'], b'--timeout-ms must'),
                                 (['--limit', '4'], b'Wasmtime Python bindings')]:
            with self.subTest(options=options):
                result = subprocess.run([*command, *options], input=b'abcd', capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b'')
                self.assertIn(message, result.stderr)
                self.assertNotIn(b'Traceback', result.stderr)

    def test_refuse_imports_and_wrong_signatures(self):
        with self.assertRaisesRegex(ValueError, 'cannot import'):
            encode_filter(input_guest())
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'wrong.crk'
            source.write_text('export extern "C" fn transform(byte: u32) -> u32 { return byte }\n')
            with self.assertRaisesRegex(ValueError, 'expected export'):
                build_filter(source)


@unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs Wasmtime Python bindings')
class HeldStreamTests(unittest.TestCase):
    def test_shipped_cli_builds_and_runs_without_development_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('crank', 'crank.py'):
                shutil.copy2(ROOT / name, root / name)
            for name in ('base', 'core', 'crank_lang', 'runtime'):
                shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy2(FILTER, root / 'filter.crk')
            data = bytes(range(256)) + b'abc'
            for backend in ('direct', 'clang'):
                if backend == 'clang' and not shutil.which('clang'):
                    continue
                with self.subTest(backend=backend):
                    command = [sys.executable, '-I', str(root / 'crank'), 'run-wasi-filter',
                               'filter.crk', *GRANTS, '--limit', '256', '--frames', '2', '--wasm-backend', backend]
                    result = subprocess.run(command, cwd=root, input=data, capture_output=True, timeout=90)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, data.upper())
                    self.assertEqual(json.loads(result.stderr), {'consumed': 259, 'accepted': 259, 'status': 'eof'})

    def test_cli_preserves_guest_trap_and_refuses_wrong_signature(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'filter.crk'
            for body, message in [('fn transform(byte: u32) -> u32 { return byte }', b'expected export'),
                                  ('fn transform(byte: u8) -> u8 { return 1 / byte }', b'wasm trap')]:
                with self.subTest(body=body):
                    source.write_text('export extern "C" ' + body + '\n')
                    result = subprocess.run([*CLI, str(source), *GRANTS, '--limit', '1'],
                                            input=b'\0', capture_output=True, timeout=90)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, b'')
                    self.assertIn(message, result.stderr)
                    self.assertNotIn(b'Traceback', result.stderr)
                    self.assertNotIn(b'cannot remove owned resource', result.stderr)

    def test_filter_borrows_and_reuses_streams(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        binary = build_filter(FILTER)
        for adapter in (binary, encode_borrowed_writer()):
            loaded = component.Component(engine, adapter)
            self.assertEqual(set(loaded.type.imports(engine)), {
                'wasi:io/poll@0.2.3', 'wasi:io/streams@0.2.3', 'wasi:io/error@0.2.3',
                'wasi:clocks/monotonic-clock@0.2.3',
            })
        data = bytes(range(256)) * 16 + b'abc'
        with tempfile.TemporaryDirectory() as directory:
            src, dst = Path(directory) / 'in', Path(directory) / 'out'
            src.write_bytes(data)
            with wasmtime.Store(engine) as store:
                config = wasmtime.WasiConfig()
                config.stdin_file = str(src)
                config.stdout_file = str(dst)
                store.set_wasi(config)
                adapter = HeldFilter(engine, linker, store, binary)
                streams = linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(_STDIO)))
                reader = _call(store, streams, 'input')
                writer = _call(store, streams, 'output')
                try:
                    for limit in (0, 4097, True):
                        with self.assertRaises(ValueError):
                            adapter.transfer(reader, writer, limit, 5000)
                    for frames in (0, -1, True):
                        with self.assertRaises(ValueError):
                            adapter.transfer(reader, writer, 4096, 5000, frames=frames)
                    self.assertEqual(adapter.transfer(reader, writer, 4096, 5000), Progress(4096, 4096, 'complete'))
                    self.assertEqual(adapter.transfer(reader, writer, 16, 5000), Progress(3, 3, 'eof'))
                    self.assertEqual(adapter.transfer(reader, writer, 16, 5000), Progress(0, 0, 'eof'))
                finally:
                    reader.drop(store)
                    writer.drop(store)
            self.assertEqual(dst.read_bytes(), data.upper())

    @contextmanager
    def controlled_provider(self, reads, credits, *, cancel_at=None, deadline_at=None, read_some=False, binary=None,
                            drain_on_cancel=False):
        import wasmtime
        from wasmtime import component

        # A controlled WASI provider makes each stall deterministic. The
        # compiler, component adapters and resource table run in Wasmtime.
        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        input_type, output_type, pollable = 77, 78, 79
        reads, credits = iter(reads), iter(credits)
        polls = 0
        operations, drops, timers = [], [], []

        def drop(store, rep):
            drops.append(rep)

        def timer(store, delay):
            timers.append(delay)
            return component.ResourceHost.own(5, pollable)

        def subscribe(store, resource):
            rep = resource.to_host(store).rep
            self.assertIn(rep, (1, 2))
            return component.ResourceHost.own(rep + 2, pollable)

        def poll(store, items):
            nonlocal polls
            polls += 1
            handles = [item.to_host(store).rep for item in items]
            self.assertIn(handles[0], (3, 4))
            draining = drain_on_cancel and cancel_at is not None and polls > cancel_at
            self.assertEqual(handles[1:], [5] if cancel_at is None or draining else [5, 6])
            if polls == cancel_at:
                return [0, 1, 2]
            if polls == deadline_at:
                return [0, 1]
            return [0]

        def read(store, resource, limit):
            self.assertEqual(resource.to_host(store).rep, 1)
            operations.append(('read', limit))
            return next(reads)

        def check(store, resource):
            self.assertEqual(resource.to_host(store).rep, 2)
            return next(credits)

        def write(store, resource, data):
            self.assertEqual(resource.to_host(store).rep, 2)
            operations.append(('write', data))
            return component.Variant('ok')

        def flush(store, resource):
            self.assertEqual(resource.to_host(store).rep, 2)
            operations.append('flush')
            return component.Variant('ok')

        with linker.root() as root:
            with root.add_instance('wasi:io/poll@0.2.3') as interface:
                interface.add_resource('pollable', component.ResourceType.host(pollable), drop)
                interface.add_func('poll', poll)
            with root.add_instance('wasi:io/error@0.2.3') as interface:
                interface.add_resource('error', component.ResourceType.host(ERROR_TYPE), drop)
            with root.add_instance('wasi:io/streams@0.2.3') as interface:
                interface.add_resource('input-stream', component.ResourceType.host(input_type), drop)
                interface.add_resource('output-stream', component.ResourceType.host(output_type), drop)
                interface.add_func('[method]input-stream.subscribe', subscribe)
                interface.add_func('[method]output-stream.subscribe', subscribe)
                interface.add_func('[method]input-stream.read', read)
                interface.add_func('[method]output-stream.check-write', check)
                interface.add_func('[method]output-stream.write', write)
                interface.add_func('[method]output-stream.flush', flush)
            with root.add_instance('wasi:clocks/monotonic-clock@0.2.3') as interface:
                interface.add_func('subscribe-duration', timer)

        with wasmtime.Store(engine) as store:
            if binary is None:
                binary = build_filter(FILTER, cancellable=cancel_at is not None, read_some=read_some)
            adapter = HeldFilter(engine, linker, store, binary, drain_on_cancel=drain_on_cancel)
            reader = component.ResourceHost.own(1, input_type).to_any(store)
            writer = component.ResourceHost.own(2, output_type).to_any(store)
            cancel = component.ResourceHost.own(6, pollable).to_any(store) if cancel_at is not None else None
            try:
                yield adapter, reader, writer, cancel, operations, drops, timers
            finally:
                if cancel is not None:
                    cancel.drop(store)
                reader.drop(store)
                writer.drop(store)

    def test_resume_short_input_partial_write_and_pending_flush(self):
        reads = [b'ab', b'', b'cd', b'ef', None]
        credits = [2, 0, 0, 2, 0, 0, 1, 4, 1]
        with self.controlled_provider(reads, credits) as provider:
            adapter, reader, writer, _, operations, drops, timers = provider
            steps = adapter.steps(reader, writer, 4, 5000, frames=3)
            self.assertEqual(next(steps), Progress(2, 0, 'would-block'))
            self.assertEqual(next(steps), Progress(4, 2, 'would-block'))
            self.assertEqual(next(steps), Progress(4, 4, 'would-block'))
            self.assertEqual(operations, [('read', 4), ('read', 2), ('read', 2),
                                          ('write', b'AB'), ('write', b'CD'), 'flush'])
            self.assertEqual(list(steps), [Progress(6, 6, 'eof')])
            self.assertEqual(operations[6:], [('read', 4), ('read', 2), ('write', b'EF'), 'flush'])
            self.assertEqual(drops, [5, 3, 5, 3, 5, 4, 5, 4, 5, 4, 5, 3, 5, 4])
            self.assertEqual(timers, sorted(timers, reverse=True))

    def test_cancel_during_read_write_and_flush_preserves_progress_and_owners(self):
        # Report all three pollables ready together. Cancellation must win
        # without another read, write, or flush, even after a partial write.
        for at, consumed, accepted in [(1, 0, 0), (2, 2, 0), (3, 4, 0), (4, 4, 2), (5, 4, 4)]:
            with self.subTest(poll=at), self.controlled_provider(
                    [b'ab', b'cd'], [2, 2], cancel_at=at) as provider:
                adapter, reader, writer, cancel, operations, drops, _ = provider
                with self.assertRaisesRegex(ValueError, 'cancellation pollable'):
                    adapter.transfer(reader, writer, 4, 5000)
                invalid = _call(adapter.store, adapter.reader, 'run', 100, 0, reader, cancel)
                self.assertEqual(invalid.status, 'invalid-length')
                result = adapter.transfer(reader, writer, 4, 5000, frames=2, cancel=cancel)
                self.assertEqual(result, Progress(consumed, accepted, 'cancelled'))
                expected = [('read', 4), ('read', 2), ('write', b'AB'), ('write', b'CD')]
                self.assertEqual(operations, expected[:at - 1] + (['flush'] if at == 5 else []))
                self.assertEqual(drops, [5, 3] if at <= 2 else [5, 3, 5, 4])

    def test_file_cancellation_confirms_the_accepted_prefix_before_drop(self):
        for size in (2, 4):
            with self.subTest(accepted=size), self.controlled_provider(
                    [b'abcd'], [size, 0, 0, 1], cancel_at=3, drain_on_cancel=True) as provider:
                adapter, reader, writer, cancel, operations, drops, timers = provider
                self.assertEqual(adapter.transfer(reader, writer, 4, 5000, cancel=cancel),
                                 Progress(4, size, 'cancelled'))
                # Two zero-credit checks force a resumption, then credit
                # confirms the flush. No second write or flush is allowed.
                self.assertEqual(operations, [('read', 4), ('write', b'ABCD'[:size]), 'flush'])
                self.assertEqual(drops, [5, 3, 5, 4, 5, 4, 5, 4])
                self.assertEqual(timers, sorted(timers, reverse=True))

    def test_cancelled_file_steps_resume_flush_without_a_second_write(self):
        with self.controlled_provider([b'abcd'], [2, 0, 0, 1], cancel_at=3, drain_on_cancel=True) as provider:
            adapter, reader, writer, cancel, operations, drops, _ = provider
            steps = adapter.steps(reader, writer, 4, 5000, frames=2, cancel=cancel)
            self.assertEqual(next(steps), Progress(4, 2, 'would-block'))
            self.assertEqual(drops, [5, 3, 5, 4, 5, 4])
            self.assertEqual(list(steps), [Progress(4, 2, 'cancelled')])
            self.assertEqual(operations, [('read', 4), ('write', b'AB'), 'flush'])
            self.assertEqual(drops, [5, 3, 5, 4, 5, 4, 5, 4])

    def test_file_cancellation_drain_honors_the_original_deadline(self):
        with self.controlled_provider([b'abcd'], [4], cancel_at=3, deadline_at=4,
                                      drain_on_cancel=True) as provider:
            adapter, reader, writer, cancel, operations, drops, _ = provider
            self.assertEqual(adapter.transfer(reader, writer, 4, 5000, cancel=cancel),
                             Progress(4, 4, 'deadline'))
            self.assertEqual(operations, [('read', 4), ('write', b'ABCD'), 'flush'])
            self.assertEqual(drops, [5, 3, 5, 4, 5, 4])

    def test_cancel_resumed_flush_does_not_replay_bytes(self):
        with self.controlled_provider([b'abcd'], [4, 0, 0], cancel_at=5) as provider:
            adapter, reader, writer, cancel, operations, drops, _ = provider
            steps = adapter.steps(reader, writer, 4, 5000, frames=2, cancel=cancel)
            self.assertEqual(next(steps), Progress(4, 4, 'would-block'))
            self.assertEqual(list(steps), [Progress(4, 4, 'cancelled')])
            self.assertEqual(operations, [('read', 4), ('write', b'ABCD'), 'flush'])
            self.assertEqual(drops, [5, 3, 5, 4, 5, 4])

    def test_terminal_read_failure_skips_transform_of_discarded_prefix(self):
        from wasmtime.component import ResourceHost

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'filter.crk'
            source.write_text('export extern "C" fn transform(byte: u8) -> u8 { return 1 / byte }\n')
            for backend in ('direct', 'clang'):
                if backend == 'clang' and not shutil.which('clang'):
                    continue
                binaries = {cancellable: build_filter(source, backend=backend, cancellable=cancellable)
                            for cancellable in (True, False)}
                for status in ('cancelled', 'deadline', 'last-operation-failed'):
                    with self.subTest(backend=backend, status=status):
                        cancel_at = 2 if status == 'cancelled' else None
                        deadline_at = 2 if status == 'deadline' else None
                        reads = [b'\0']
                        if status == 'last-operation-failed':
                            reads.append(ResourceHost.own(7, ERROR_TYPE))
                        with self.controlled_provider(
                                reads, [], cancel_at=cancel_at, deadline_at=deadline_at,
                                binary=binaries[cancel_at is not None]) as provider:
                            adapter, reader, writer, cancel, operations, drops, _ = provider
                            self.assertEqual(adapter.transfer(reader, writer, 4, 5000, cancel=cancel),
                                             Progress(1, 0, status))
                            if status == 'last-operation-failed':
                                self.assertEqual(operations, [('read', 4), ('read', 3)])
                                self.assertEqual(drops, [7, 5, 3])
                            else:
                                self.assertEqual(operations, [('read', 4)])
                                self.assertEqual(drops, [5, 3])

    def test_partial_frame_waits_to_transform_until_after_backpressure(self):
        from wasmtime.component import ResourceHost

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'filter.crk'
            source.write_text('export extern "C" fn transform(byte: u8) -> u8 { return 1 / byte }\n')
            for backend in ('direct', 'clang'):
                if backend == 'clang' and not shutil.which('clang'):
                    continue
                binary = build_filter(source, backend=backend, cancellable=True)
                for status in ('cancelled', 'deadline', 'last-operation-failed'):
                    with self.subTest(backend=backend, status=status):
                        cancel_at = 3 if status == 'cancelled' else 99
                        deadline_at = 3 if status == 'deadline' else None
                        reads = [b'\0', b'']
                        if status == 'last-operation-failed':
                            reads.append(ResourceHost.own(7, ERROR_TYPE))
                        with self.controlled_provider(
                                reads, [], cancel_at=cancel_at, deadline_at=deadline_at, binary=binary) as provider:
                            adapter, reader, writer, cancel, operations, drops, _ = provider
                            steps = adapter.steps(reader, writer, 4, 5000, cancel=cancel)
                            self.assertEqual(next(steps), Progress(1, 0, 'would-block'))
                            self.assertEqual(drops, [5, 3])
                            self.assertEqual(list(steps), [Progress(1, 0, status)])
                            failed = status == 'last-operation-failed'
                            self.assertEqual(operations, [('read', 4), ('read', 3)] + ([('read', 3)] if failed else []))
                            self.assertEqual(drops, [5, 3] + ([7] if failed else []) + [5, 3])

    def test_transform_trap_leaves_caller_owners_droppable(self):
        from wasmtime import WasmtimeError

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'filter.crk'
            source.write_text('export extern "C" fn transform(byte: u8) -> u8 { return 1 / byte }\n')
            for backend in ('direct', 'clang'):
                if backend == 'clang' and not shutil.which('clang'):
                    continue
                binary = build_filter(source, backend=backend, cancellable=True)
                # The provider drops all three caller owners on exit.
                with self.subTest(backend=backend), self.controlled_provider(
                        [b'\0'], [], cancel_at=99, binary=binary) as provider:
                    adapter, reader, writer, cancel, operations, drops, _ = provider
                    with self.assertRaisesRegex(WasmtimeError, 'wasm trap'):
                        adapter.transfer(reader, writer, 1, 5000, cancel=cancel)
                    self.assertEqual(operations, [('read', 1)])
                    self.assertEqual(drops, [5, 3])

    def test_read_some_bounds_each_request_and_flushes_before_the_next_read(self):
        data = bytes(range(256)) * 16
        with self.controlled_provider([b'', data, b'ab', None], [4096, 1, 2, 1], read_some=True) as provider:
            adapter, reader, writer, _, operations, drops, _ = provider
            steps = adapter.steps(reader, writer, 4096, 5000, frames=3)
            self.assertEqual(list(steps), [Progress(0, 0, 'would-block'), Progress(4098, 4098, 'eof')])
            self.assertEqual(operations, [('read', 4096), ('read', 4096), ('write', data.upper()), 'flush',
                                          ('read', 4096), ('write', b'AB'), 'flush', ('read', 4096)])
            self.assertEqual(drops, [5, 3, 5, 3, 5, 4, 5, 3, 5, 4, 5, 3])

    def test_read_some_preserves_cancellation_between_short_frames(self):
        with self.controlled_provider([b'a'], [1, 1], cancel_at=4, read_some=True) as provider:
            adapter, reader, writer, cancel, operations, _, _ = provider
            result = adapter.transfer(reader, writer, 4096, 5000, frames=2, cancel=cancel)
            self.assertEqual(result, Progress(1, 1, 'cancelled'))
            self.assertEqual(operations, [('read', 4096), ('write', b'A'), 'flush'])

    @unittest.skipUnless(sys.platform == 'linux', 'uses a socket as both stdin and stdout')
    def test_read_some_cli_replies_while_the_sender_stays_open(self):
        for backend in ('direct', 'clang'):
            if backend == 'clang' and not shutil.which('clang'):
                continue
            peer, held = socket.socketpair()
            with self.subTest(backend=backend), peer, held:
                peer.settimeout(60)
                command = [*CLI, str(FILTER), *GRANTS,
                           '--limit', '4096', '--frames', '2', '--read-some', '--timeout-ms', '60000',
                           '--wasm-backend', backend]
                with subprocess.Popen(command, cwd=ROOT, stdin=held, stdout=held, stderr=subprocess.PIPE) as child:
                    # Each reply is required before the peer sends another byte.
                    for request in (b'a', b'b'):
                        peer.sendall(request)
                        self.assertEqual(peer.recv(1), request.upper())
                    _, report = child.communicate(timeout=60)
                    self.assertEqual(child.returncode, 0, report)
                    self.assertEqual(json.loads(report), {'consumed': 2, 'accepted': 2, 'status': 'complete'})

    def test_deadline_is_not_reset_between_frames(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        with tempfile.TemporaryDirectory() as folder, wasmtime.Store(engine) as store:
            src, dst = Path(folder) / 'in', Path(folder) / 'out'
            src.write_bytes(b'abcdef')
            config = wasmtime.WasiConfig()
            config.stdin_file = str(src)
            config.stdout_file = str(dst)
            store.set_wasi(config)
            adapter = HeldFilter(engine, linker, store, build_filter(FILTER))
            streams = linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(_STDIO)))
            reader = _call(store, streams, 'input')
            writer = _call(store, streams, 'output')
            try:
                # The first frame has flushed when the session deadline
                # expires. Its successor must still be in the same stream.
                clock = [0, 0, 0, 5_000_000_000]
                with patch('crank_lang.tooling.wasm_held_streams.monotonic_ns', side_effect=clock):
                    progress = adapter.transfer(reader, writer, 3, 5000, frames=2)
                self.assertEqual(progress, Progress(3, 3, 'deadline'))
                self.assertEqual(adapter.transfer(reader, writer, 3, 5000), Progress(3, 3, 'complete'))
            finally:
                reader.drop(store)
                writer.drop(store)
            store.close()
            self.assertEqual(dst.read_bytes(), b'ABCDEF')

    @unittest.skipUnless(sys.platform == 'linux', 'uses a TCP descriptor as both stdin and stdout')
    def test_cli_flushes_before_waiting_for_next_frame(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(60)
            with socket.create_connection(listener.getsockname(), timeout=60) as client:
                with listener.accept()[0] as held:
                    held.setblocking(True)
                    command = [*CLI, str(FILTER), *GRANTS,
                               '--limit', '3', '--frames', '4', '--timeout-ms', '60000']
                    with subprocess.Popen(command, cwd=ROOT, stdin=held, stdout=held,
                                          stderr=subprocess.PIPE) as child, client.makefile('rb') as reply:
                        # Withhold the next frame until the current response arrives.
                        client.sendall(b'abc')
                        self.assertEqual(reply.read(3), b'ABC')
                        client.sendall(b'defghiJk')
                        client.shutdown(socket.SHUT_WR)
                        self.assertEqual(reply.read(8), b'DEFGHIJK')
                        _, report = child.communicate(timeout=60)
                        self.assertEqual(child.returncode, 0, report)
                        self.assertEqual(json.loads(report), {'consumed': 11, 'accepted': 11, 'status': 'eof'})

    @unittest.skipUnless(sys.platform == 'linux', 'uses the Linux pipe capacity and readiness contract')
    def test_full_output_pipe_stops_at_deadline_before_accepting_or_reading_more(self):
        import fcntl

        for backend in ('direct', 'clang'):
            if backend == 'clang' and not shutil.which('clang'):
                continue
            rd, wr = os.pipe()
            with self.subTest(backend=backend), os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
                full = b'x' * fcntl.fcntl(wr, fcntl.F_GETPIPE_SZ)
                self.assertEqual(writer.write(full), len(full))
                flags = fcntl.fcntl(wr, fcntl.F_GETFL)
                command = [*CLI, str(FILTER), *GRANTS, '--wasm-backend', backend,
                           '--limit', '3', '--frames', '2', '--timeout-ms', '500']
                result = subprocess.run(command, cwd=ROOT, input=b'abcdef', stdout=writer,
                                        stderr=subprocess.PIPE, timeout=60)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stderr), {'consumed': 3, 'accepted': 0, 'status': 'deadline'})
                self.assertEqual(fcntl.fcntl(wr, fcntl.F_GETFL), flags)
                writer.close()
                self.assertEqual(reader.read(), full)

    @unittest.skipUnless(sys.platform == 'linux', 'uses Linux POLLERR on a pipe with no reader')
    def test_closed_output_pipe_reports_no_accepted_bytes(self):
        rd, wr = os.pipe()
        os.close(rd)
        with os.fdopen(wr, 'wb', buffering=0) as writer:
            command = [*CLI, str(FILTER), *GRANTS, '--limit', '3', '--frames', '2']
            result = subprocess.run(command, cwd=ROOT, input=b'abcdef', stdout=writer,
                                    stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stderr), {'consumed': 3, 'accepted': 0, 'status': 'closed'})

    @unittest.skipUnless(sys.platform == 'linux', 'uses an open pipe with Wasmtime stdin')
    def test_partial_frame_timeout_does_not_send_a_reply(self):
        rd, wr = os.pipe()
        with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
            writer.write(b'abc')
            command = [*CLI, str(FILTER), *GRANTS,
                       '--limit', '4', '--timeout-ms', '500']
            result = subprocess.run(command, cwd=ROOT, stdin=reader, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stderr), {'consumed': 3, 'accepted': 0, 'status': 'deadline'})
            self.assertEqual(result.stdout, b'')

    @unittest.skipUnless(sys.platform == 'linux', 'uses a TCP descriptor as both stdin and stdout')
    def test_cli_processes_one_frame_on_inherited_tcp_stream(self):
        data = bytes(range(256)) + b'az'
        for backend in ('direct', 'clang'):
            if backend == 'clang' and not shutil.which('clang'):
                continue
            with self.subTest(backend=backend), socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                listener.listen(1)
                listener.settimeout(60)
                with socket.create_connection(listener.getsockname(), timeout=60) as client:
                    with listener.accept()[0] as held:
                        held.setblocking(True)
                        client.sendall(data)
                        command = [*CLI, str(FILTER), *GRANTS,
                                   '--limit', str(len(data)), '--wasm-backend', backend]
                        result = subprocess.run(command, cwd=ROOT, stdin=held, stdout=held,
                                                stderr=subprocess.PIPE, timeout=60)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stderr), {
                            'consumed': len(data), 'accepted': len(data), 'status': 'complete'})
                        # The parent can still use the same held socket.
                        held.sendall(b'!')
                        held.shutdown(socket.SHUT_WR)
                        with client.makefile('rb') as reply:
                            self.assertEqual(reply.read(), data.upper() + b'!')
