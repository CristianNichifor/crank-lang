"""Crank byte transforms on borrowed WASI resources, including an already-connected TCP pair."""
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

from tools.checks.wasm_held_streams import HeldFilter, Progress, _STDIO, _call, build_filter
from tools.checks.wasm_input_component import encode_filter, input_guest
from tools.checks.wasm_output_component import encode_borrowed_writer


FILTER = Path(__file__).parent / 'fixtures/wasi-stream-filter.crk'
ROOT = FILTER.parents[2]


class FilterContractTests(unittest.TestCase):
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
                    self.assertEqual(adapter.transfer(reader, writer, 4096, 5000), Progress(4096, 4096, 'complete'))
                    self.assertEqual(adapter.transfer(reader, writer, 16, 5000), Progress(3, 3, 'eof'))
                    self.assertEqual(adapter.transfer(reader, writer, 16, 5000), Progress(0, 0, 'eof'))
                finally:
                    reader.drop(store)
                    writer.drop(store)
            self.assertEqual(dst.read_bytes(), data.upper())

    @unittest.skipUnless(sys.platform == 'linux', 'uses an open pipe with Wasmtime stdin')
    def test_partial_frame_timeout_does_not_send_a_reply(self):
        import os

        rd, wr = os.pipe()
        with os.fdopen(rd, 'rb') as reader, os.fdopen(wr, 'wb', buffering=0) as writer:
            writer.write(b'abc')
            command = [sys.executable, '-m', 'tools.checks.wasm_held_streams', str(FILTER),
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
                listener.settimeout(5)
                with socket.create_connection(listener.getsockname(), timeout=5) as client:
                    with listener.accept()[0] as held:
                        held.setblocking(True)
                        client.sendall(data)
                        command = [sys.executable, '-m', 'tools.checks.wasm_held_streams', str(FILTER),
                                   '--limit', str(len(data)), '--backend', backend]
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
