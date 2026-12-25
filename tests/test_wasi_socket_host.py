"""Preview 1 network grants in Wasmtime, including real loopback TCP."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.wasi_socket.host import run

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / 'tests/fixtures/stream-net.crk'


@contextmanager
def pair():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(60)
        with socket.create_connection(listener.getsockname(), timeout=60) as peer, listener.accept()[0] as stream:
            stream.setblocking(True)
            yield stream, peer


@unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs Wasmtime Python bindings')
class WasiSocketHost(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_both_guests_require_a_grant_and_echo_binary_after_half_close(self):
        import wasmtime
        data = bytes(range(256)) * 3 + b'\x00\xff'
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend):
                module = self._build(GUEST, backend)
                out = module.parent
                self.assertEqual(run(module, None), 77)

                # An ordinary Preview 1 directory preopen can also occupy fd 3.
                with wasmtime.Engine() as engine, wasmtime.Store(engine) as store, wasmtime.Linker(engine) as linker:
                    config = wasmtime.WasiConfig()
                    config.preopen_dir(str(out), 'files')
                    store.set_wasi(config)
                    linker.define_wasi()
                    with wasmtime.Module.from_file(engine, str(module)) as guest:
                        exports = linker.instantiate(store, guest).exports(store)
                        with self.assertRaises(wasmtime.ExitTrap) as refused:
                            exports['_start'](store)
                        self.assertEqual(refused.exception.code, 77)

                with pair() as (stream, peer):
                    peer.sendall(data)
                    peer.shutdown(socket.SHUT_WR)
                    # Force partial writes without relying on OS buffer sizes.
                    send = socket.socket.send
                    with patch.object(socket.socket, 'send', lambda sock, buf: send(sock, buf[:37])):
                        self.assertEqual(run(module, stream), 0)
                    # Closing the guest descriptor leaves the caller's socket open.
                    stream.sendall(b'tail')
                    stream.shutdown(socket.SHUT_WR)
                    self.assertEqual(b''.join(iter(lambda: peer.recv(1024), b'')), b'ready\n' + data + b'done\ntail')

    def _build(self, source, backend):
        out = self.root / backend
        result = subprocess.run([sys.executable, ROOT / 'crank', 'build', source, '-o', out,
                                 '--target', 'wasm', '--wasi', '--wasi-socket', '--wasm-backend', backend],
                                capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        return out / 'module.wasm'

    def test_read_deadline_preserves_partial_frame_and_allows_resume(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), ThreadPoolExecutor(1) as pool, pair() as (stream, peer):
                module = self._build(GUEST.with_name('stream-net-wait.crk'), backend)
                with peer.makefile('rb') as reply:
                    running = pool.submit(run, module, stream)
                    peer.sendall(b'!ab')
                    self.assertEqual(reply.read(2), b'ab')
                    peer.sendall(b'cd')
                    peer.shutdown(socket.SHUT_WR)
                    self.assertEqual(reply.read(4), b'abcd')
                    self.assertEqual(running.result(timeout=60), 0)

    def test_write_deadline_keeps_progress_when_readiness_races_with_transfer(self):
        from tools.wasi_socket.host import _Socket

        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), pair() as (stream, peer):
                module = self._build(GUEST.with_name('stream-net-write-wait.crk'), backend)
                first = True

                def short_then_block(host, operation, payload):
                    nonlocal first
                    if first:
                        first = False
                        return operation(payload[:2])
                    raise BlockingIOError

                with patch.object(_Socket, '_nonblocking_transfer', short_then_block):
                    self.assertEqual(run(module, stream), 0)
                stream.shutdown(socket.SHUT_WR)
                self.assertEqual(b''.join(iter(lambda: peer.recv(1024), b'')), b'abcd')

    def test_validate_descriptor_flags_and_output_memory_before_any_io(self):
        import wasmtime
        module = self.root / 'checks.wasm'
        module.write_bytes(wasmtime.wat2wasm(r"""
            (module
              (import "wasi_snapshot_preview1" "sock_recv" (func $read (param i32 i32 i32 i32 i32 i32) (result i32)))
              (import "wasi_snapshot_preview1" "sock_send" (func $write (param i32 i32 i32 i32 i32) (result i32)))
              (import "wasi_snapshot_preview1" "fd_close" (func $close (param i32) (result i32)))
              (memory (export "memory") 1)
              (data (i32.const 0) "\10\00\00\00\01\00\00\00")
              (func $expect (param i32 i32)
                (if (i32.ne (local.get 0) (local.get 1)) (then unreachable)))
              (func (export "_start")
                (call $expect (call $write (i32.const 4) (i32.const 0) (i32.const 1) (i32.const 0) (i32.const 8)) (i32.const 8))
                (call $expect (call $write (i32.const 3) (i32.const 0) (i32.const 1) (i32.const 1) (i32.const 8)) (i32.const 28))
                (call $expect (call $write (i32.const 3) (i32.const 0) (i32.const 1) (i32.const 0) (i32.const -1)) (i32.const 21))
                (call $expect (call $read (i32.const 3) (i32.const 0) (i32.const 1) (i32.const 0) (i32.const 8) (i32.const 65535)) (i32.const 21))
                (call $expect (call $close (i32.const 3)) (i32.const 0))
                (call $expect (call $close (i32.const 3)) (i32.const 8))))
        """))
        with pair() as (stream, peer):
            peer.sendall(b'x')
            peer.shutdown(socket.SHUT_WR)
            self.assertEqual(run(module, stream), 0)
            self.assertEqual(stream.recv(1), b'x')
            stream.shutdown(socket.SHUT_WR)
            self.assertEqual(peer.recv(1), b'')

    def test_reject_incompatible_sockets_before_instantiation(self):
        with socket.socket(type=socket.SOCK_DGRAM) as datagram, pair() as (stream, peer):
            stream.setblocking(False)
            for sock in (stream, datagram):
                with self.assertRaises(ValueError):
                    run(self.root / 'unused.wasm', sock)
