"""Live Preview 1 ordered TCP grants for both Wasm backends."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_net_batch import answer, bind, program, respond
from tools.wasi_socket.run import main


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec('wasmtime'), 'requires Python Wasmtime')
class WasiTcpBatchTests(unittest.TestCase):
    def build(self, directory, source, backend):
        source_file = directory / 'main.crk'
        source_file.write_text(source, encoding='utf-8')
        output = directory / backend
        compiled = subprocess.run(
            [sys.executable, ROOT / 'crank', 'build', source_file, '--target', 'wasm',
             '--wasi', '--wasi-batch', '--wasm-backend', backend, '-o', output],
            capture_output=True, timeout=90,
        )
        self.assertEqual(compiled.returncode, 0, compiled.stderr)
        return str(output / 'module.wasm')

    def test_two_dials_then_refuse_an_ungranted_third(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), ExitStack() as stack:
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                first, a = bind(stack)
                second, b = bind(stack)
                third, c = bind(stack)
                for listener in (first, second, third):
                    listener.listen(1)
                source = program([a, b]).removesuffix('    return 0\n}\n') + f'''    let extra = net_address.parse_endpoint("{c}") catch return 9
    net.dial_next(mut group, extra) catch |why| {{
        if why == net.Error.ConnectionNotGranted {{ return 0 }}
        return 10
    }}
    return 11
}}
'''
                module = self.build(directory, source, backend)
                with ThreadPoolExecutor(2) as pool:
                    replies = [pool.submit(answer, first, 255), pool.submit(answer, second, 0)]
                    self.assertEqual(main([module, '--guest-dial', '--peer', a, '--also-peer', b]), 0)
                    self.assertEqual([reply.result() for reply in replies], [b'\xff', b'\xff\0'])
                third.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    third.accept()

    def test_shared_listener_accepts_each_exact_peer_in_order(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), ExitStack() as stack, ThreadPoolExecutor(1) as pool:
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                reserve, local = bind(stack)
                address = reserve.getsockname()
                first, a = bind(stack)
                second, b = bind(stack)
                module = self.build(directory, program([a, b], local), backend)
                original_bind, listen = socket.socket.bind, socket.socket.listen
                replies = []

                def connect():
                    first.connect(address)
                    prefix = respond(first, 7)
                    second.connect(address)
                    return prefix, respond(second, 9)

                def release_and_bind(listener, target):
                    self.assertEqual(target, address)
                    reserve.close()
                    original_bind(listener, target)

                def started(listener, pending):
                    listen(listener, pending)
                    replies.append(pool.submit(connect))

                with patch.object(socket.socket, 'bind', release_and_bind), patch.object(socket.socket, 'listen', started):
                    self.assertEqual(main([module, '--guest-listen', local, '--peer', a, '--also-peer', b]), 0)
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0].result(), (b'\x07', b'\x07\x09'))

    def test_invalid_grants_and_expired_budget_prevent_contact(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), ExitStack() as stack:
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                listener, peer = bind(stack)
                listener.listen(1)
                listener.setblocking(False)
                source = program([peer]).replace('        print(error_name(why))',
                                                   '        if why == net.Error.TimedOut { return 0 }')
                module = self.build(directory, source, backend)
                args = [module, '--guest-dial', '--peer', peer]
                for extra in (['--also-peer', '0.0.0.0:90'], ['--also-peer', peer] * 8):
                    with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as exc:
                        main([*args, *extra])
                    self.assertEqual(exc.exception.code, 2)
                with self.assertRaises(BlockingIOError):
                    listener.accept()
                self.assertEqual(main(args), 8)
                with self.assertRaises(BlockingIOError):
                    listener.accept()
                other, wrong_peer = bind(stack)
                other.listen(1)
                other.setblocking(False)
                self.assertEqual(main([module, '--guest-dial', '--peer', wrong_peer, '--also-peer', peer]), 2)
                for endpoint in (listener, other):
                    with self.assertRaises(BlockingIOError):
                        endpoint.accept()
                with patch('tools.wasi_socket.host.time.monotonic', side_effect=(1.0, 3.0)):
                    self.assertEqual(main([*args, '--also-peer', peer, '--timeout', '1']), 0)
                with self.assertRaises(BlockingIOError):
                    listener.accept()

    def test_guest_trap_after_short_output_closes_the_active_socket(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), ExitStack() as stack:
                directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                listener, peer = bind(stack)
                later, other_peer = bind(stack)
                listener.listen(1)
                later.listen(1)
                source = program([peer]).replace('net.send(mut group, data[0..1])', 'net.send(mut group, "out")')
                source = source.replace('    net.disconnect(mut group) catch return 7', '    assert(false)')
                module = self.build(directory, source, backend)
                original_send = socket.socket.send
                with ThreadPoolExecutor(1) as pool, patch.object(
                    socket.socket, 'send', lambda stream, data: original_send(stream, data[:1]),
                ), redirect_stderr(StringIO()) as errors:
                    response = pool.submit(answer, listener, 42)
                    self.assertEqual(main([module, '--guest-dial', '--peer', peer, '--also-peer', other_peer]), 1)
                    self.assertIn('WASI socket runner:', errors.getvalue())
                    self.assertEqual(response.result(), b'o')
                later.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    later.accept()
