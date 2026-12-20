"""A pinned service name never substitutes for numeric outbound authority."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_net_endpoints import bound, exchange, guest
from tools.connected_stream import run
from tools.connected_stream._names import NameGrants


class NameTests(unittest.TestCase):
    def test_exact_snapshot_and_family(self):
        records = [['echo.test', '127.0.0.1:8080'], ['echo.test', '[::1]:8080'],
                   ['ECHO.test', '127.0.0.2:8081']]
        names = NameGrants(records)
        records[0][1] = '127.0.0.3:8080'
        records.append(['other.test', '127.0.0.1:8080'])
        self.assertEqual(names.resolve('EcHo.TeSt', 4, 8080), run.endpoint('127.0.0.1:8080'))
        self.assertEqual(names.resolve('echo.test', 6, 8080), run.endpoint('[::1]:8080'))
        self.assertEqual(names.resolve('echo.test', 4, 8081), run.endpoint('127.0.0.2:8081'))
        with self.assertRaises(PermissionError):
            names.resolve('other.test', 4, 8080)
        with self.assertRaises(ValueError):
            NameGrants([('echo.test', '[::1]:80'), ('Echo.test', '[::2]:80')])

    def test_reject_ambiguous_names_and_addresses(self):
        for name in ('', 'a.', '.a', '-a', 'a-', 'a..b', 'a\0b', 'a b', 'é', 'a' * 64,
                     'a.' * 127 + 'b', '*.test', '127.0.0.1', '::1', 'echo.test:80', b'abc'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                NameGrants([(name, '127.0.0.1:80')])
        for peer in ('localhost:80', '127.0.0.1:0', '127.0.0.1:65536', '[::]:80', '0.0.0.0:80',
                     '[::1%1]:80', '[::ffff:127.0.0.1]:80'):
            with self.subTest(peer=peer), self.assertRaises(ValueError):
                NameGrants([('echo.test', peer)])
        for family, port in ((4.0, 80), (0, 80), (6, True), (6, 0), (6, 65536)):
            with self.assertRaises(ValueError):
                NameGrants().resolve('echo.test', family, port)

    def test_denial_before_effects_and_no_fallback(self):
        peer = '127.0.0.1:80'
        names = NameGrants([('echo.test', peer)])
        with patch.object(socket, 'socket') as create, patch.object(socket, 'getaddrinfo') as lookup:
            for name, family, port in [('echo', 4, 80), ('localhost', 4, 80), ('sub.echo.test', 4, 80),
                                        ('echo.test', 6, 80), ('echo.test', 4, 81)]:
                with self.assertRaises(PermissionError):
                    names.dial_grant(name, family, port, peer=peer)
            for other in ('127.0.0.2:80', '[::1]:80', '127.0.0.1:81'):
                with self.assertRaises(PermissionError):
                    names.dial_grant('echo.test', 4, 80, peer=other)
            with self.assertRaises(PermissionError):
                NameGrants().dial_grant('echo.test', 4, 80, peer=peer)
            names.dial_grant('echo.test', 4, 80, peer=peer)
            create.assert_not_called()
            lookup.assert_not_called()

    @unittest.skipUnless(os.name == 'posix' and hasattr(run.select, 'poll'), 'POSIX guest dial')
    def test_guest_must_request_the_pinned_endpoint_once(self):
        for backend in ('interpreter', 'native'):
            for host, family in [('127.0.0.1', 4), ('::1', 6)]:
                with self.subTest(backend=backend, host=host), ExitStack() as stack:
                    path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'main.crk'
                    server, peer = bound(stack, host)
                    server.listen(1)
                    port = server.getsockname()[1]
                    grant = NameGrants([('echo.test', peer)]).dial_grant('echo.test', family, port, peer=peer)
                    guest(path, peer)
                    args = SimpleNamespace(backend=backend, network=True, connect=None, timeout=15,
                                           idle_timeout=None, request_bytes=None)
                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))

                    def respond():
                        with server.accept()[0] as client:
                            return exchange(client)

                    reply = pool.submit(respond)
                    with ExitStack() as session, patch.object(socket, 'getaddrinfo', side_effect=AssertionError):
                        self.assertEqual(run.run_session(args, path, run.relay, session, grant=grant), 0)
                    self.assertEqual(reply.result(), b'\x00\xff\r\n')
                    with self.assertRaisesRegex(PermissionError, 'consumed'):
                        grant.open(stack, None, 1, None)
