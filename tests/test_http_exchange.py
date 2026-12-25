"""Bounded HTTP exchanges over a single TCP grant."""
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import Mock

from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked
from test_connected_stream import launch, pair

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
CLIENT = FIXTURES / 'http-client.crk'
SERVER = FIXTURES / 'http-server.crk'


class ExchangeTests(unittest.TestCase):
    def test_head_then_binary_post_on_one_grant(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), pair() as (stream, peer, name):
                remote = f'127.0.0.1:{stream.getsockname()[1]}'
                with launch(peer, remote, backend, SERVER, network=True) as server, \
                        launch(stream, name, backend, CLIENT, network=True) as client:
                    try:
                        for child in (client, server):
                            out, err = child.communicate(timeout=30)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                    finally:
                        for child in (client, server):
                            if child.poll() is None:
                                child.kill()

    def test_reject_ambiguous_or_unfinished_requests_before_reply(self):
        program = checked(SERVER)
        start = b'POST /echo HTTP/1.1\r\nHost: local\r\n'
        for data, status in (
                (b'x' * 128, 11),
                (start + b'Content-Length: 5\r\n\r\n', 12),
                (start + b'Content-Length: 0\r\nContent-Length: 0\r\n\r\n', 13),
                (start + b'Transfer-Encoding: chunked\r\n\r\n', 16),
                (start, 14),
                (start + b'Content-Length: 4\r\n\r\nabc', 14)):
            with self.subTest(data=data):
                vm = Interpreter(program, self.fail)
                source, sink = BytesIO(data), Mock()
                vm.network_grant = (source, sink)
                self.assertEqual(vm.run(), status)
                self.assertTrue(source.closed)
                sink.write.assert_not_called()
                sink.close.assert_called_once_with()

    def test_partial_writes_and_adjacent_requests(self):
        vm = Interpreter(checked(SERVER), self.fail)
        source = BytesIO(b'POST /echo HTTP/1.1\r\nHost: local\r\nContent-Length: 1\r\n\r\nx'
                         b'GET /echo HTTP/1.1\r\nHost: local\r\n\r\n')
        output = bytearray()

        def write(data):
            output.extend(data[:3])
            return min(3, len(data))

        vm.network_grant = (source, Mock(write=write))
        self.assertEqual(vm.run(), 0)
        self.assertEqual(output, b'HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nx'
                         b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')

    def test_client_stops_after_invalid_reply(self):
        program = checked(CLIENT)
        for data in (b'HTTP/1.1 100 Continue\r\n\r\n',
                     b'HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n',
                     b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'):
            with self.subTest(data=data):
                vm = Interpreter(program, self.fail)
                output = BytesIO()
                sink = Mock(write=output.write)
                vm.network_grant = (BytesIO(data), sink)
                self.assertEqual(vm.run(), 1)
                self.assertEqual(output.getvalue(), b'HEAD /echo HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n')
                sink.close.assert_called_once_with()
