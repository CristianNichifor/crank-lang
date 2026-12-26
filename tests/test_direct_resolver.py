"""DNS answers may select among direct stream grants."""
from contextlib import ExitStack, contextmanager, redirect_stderr
import io
import socket
import unittest
from unittest.mock import patch

from tools.connected_stream import _direct, _resolved, _resolver


def reply(*hosts):
    family = socket.AF_INET6 if any(':' in host for host in hosts) else socket.AF_INET
    records = [(family, socket.SOCK_STREAM, 0, '', (host, 0, 0, 0)) for host in hosts]
    with patch.object(socket, 'getaddrinfo', return_value=records):
        return _resolver.lookup('echo.test', 4 if family == socket.AF_INET else 6)


class DirectResolverTests(unittest.TestCase):
    def test_only_allowed_answers_are_attempted_in_resolver_order(self):
        grant = _resolved.ResolveGrant('Echo.test:8443', ['127.0.0.0/24'], 2)
        tried = []

        @contextmanager
        def outbound(peer, policy, budget):
            self.assertEqual(policy.connect(peer), peer)
            self.assertGreater(budget, 0)
            tried.append(peer)
            if len(tried) == 1:
                raise ConnectionRefusedError()
            yield 'connected'

        answers = reply('192.0.2.1', '127.0.0.2', '127.0.0.2', '127.0.0.1', '127.0.0.3')
        with patch.object(_resolved, 'system_lookup', return_value=answers) as lookup, \
                patch.object(_resolved, 'outbound_stream', outbound), ExitStack() as session:
            self.assertEqual(grant.connect(session, _resolved.time.monotonic() + 15), 'connected')
        self.assertEqual(tried, [b'\x7f\0\0\x02\x20\xfb', b'\x7f\0\0\x01\x20\xfb'])
        self.assertEqual(lookup.call_args.args, ('echo.test', 4))
        self.assertEqual(grant.name, 'Echo.test')

    def test_attempt_limit(self):
        grant = _resolved.ResolveGrant('echo.test:443', ['::1', '2001:db8::/32'], 1)
        with patch.object(_resolved, 'system_lookup', return_value=reply('::1', '2001:db8::1')) as lookup, \
                patch.object(_resolved, 'outbound_stream', side_effect=ConnectionRefusedError) as dial, \
                ExitStack() as session:
            with self.assertRaises(ConnectionRefusedError):
                grant.connect(session, _resolved.time.monotonic() + 15)
            dial.assert_called_once()
            self.assertEqual(lookup.call_args.args, ('echo.test', 6))

    def test_empty_and_denied_answers_open_no_socket(self):
        grant = _resolved.ResolveGrant('echo.test:443', ['127.0.0.1'], 2)
        with patch.object(_resolved, 'system_lookup') as lookup, \
                patch.object(_resolved, 'outbound_stream') as dial, ExitStack() as session:
            lookup.return_value = reply()
            with self.assertRaisesRegex(OSError, 'resolver returned no addresses'):
                grant.connect(session, _resolved.time.monotonic() + 15)
            lookup.return_value = reply('192.0.2.1', '127.0.0.2')
            with self.assertRaisesRegex(PermissionError, 'covered by --allow-address'):
                grant.connect(session, _resolved.time.monotonic() + 15)
            dial.assert_not_called()

    def test_deadline_expires_after_lookup_or_first_connection(self):
        grant = _resolved.ResolveGrant('echo.test:443', ['127.0.0.0/24'], 2)
        answers = reply('127.0.0.2', '127.0.0.1')
        with patch.object(_resolved, 'system_lookup', return_value=answers) as lookup, \
                patch.object(_resolved, 'outbound_stream', side_effect=TimeoutError) as dial, \
                patch.object(_resolved.time, 'monotonic', side_effect=[10, 11]) as clock, \
                ExitStack() as session:
            with self.assertRaisesRegex(TimeoutError, 'exceeded --timeout'):
                grant.connect(session, 11)
            lookup.assert_called_once_with('echo.test', 4, timeout=1)
            dial.assert_not_called()

            clock.side_effect = [10, 10.25, 10.5, 11]
            with self.assertRaisesRegex(TimeoutError, 'exceeded --timeout'):
                grant.connect(session, 11)
            dial.assert_called_once()
            self.assertEqual(dial.call_args.args[-1], 0.5)

    def test_invalid_cli_grants_never_resolve(self):
        choices = (
            [],
            ['--resolve', 'echo.test:443', '--resolve-attempts', '1'],
            ['--resolve', 'echo.test:443', '--allow-address', '127.0.0.1'],
            ['--resolve', 'echo.test:443', '--allow-address', '127.0.0.1', '--allow-address', '::1',
             '--resolve-attempts', '1'],
            ['--resolve', 'echo.test.:443', '--allow-address', '127.0.0.1', '--resolve-attempts', '1'],
            ['--resolve', 'echo.test:443', '--allow-address', '127.0.0.1', '--resolve-attempts', '9'],
            ['--connect', '127.0.0.1:443', '--resolve', 'echo.test:443'],
            ['--connect', '127.0.0.1:443', '--allow-address', '127.0.0.1'],
        )
        with patch.object(_direct.sys, 'platform', 'linux'), patch.object(_resolved, 'system_lookup') as lookup, \
                patch.object(_direct, 'checked_program') as check, redirect_stderr(io.StringIO()):
            for arguments in choices:
                with self.subTest(arguments=arguments), self.assertRaises(SystemExit) as exc:
                    _direct.main(['--direct', 'unused.crk', *arguments], [])
                self.assertEqual(exc.exception.code, 2)
            check.assert_not_called()
            lookup.assert_not_called()
