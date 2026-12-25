"""A pinned service name never substitutes for numeric outbound authority."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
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
                    args = SimpleNamespace(backend=backend, network=True, connect=None, timeout=60,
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


class NamedLauncherTests(unittest.TestCase):
    def test_launcher_uses_its_own_name_table_with_an_unrelated_tools_package(self):
        with tempfile.TemporaryDirectory() as root:
            unrelated = Path(root) / 'tools'
            unrelated.mkdir()
            (unrelated / '__init__.py').write_text('')
            result = subprocess.run([sys.executable, run.ROOT / 'crank-stream', '--help'], cwd=root,
                                    env={**os.environ, 'PYTHONPATH': root}, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b'--connect-name', result.stdout)

    def test_denial_precedes_program_compilation_and_any_network_operation(self):
        peer = '127.0.0.1:8080'
        target = ['--connect-name', 'echo.test:8080']
        record = ['--name-record', 'echo.test=' + peer]
        for flags, message in (
                (target, 'requires --name-record'),
                (['--connect', peer, *record], 'requires --connect-name'),
                ([*target, *record, '--guest-dial'], 'not allowed'),
                ([*target, *record, '--accept-local', peer], 'requires --fd'),
                ([*target, *record, '--name-record', 'ECHO.TEST=' + peer], 'duplicate service record'),
                ([*target, *record, '--name-record', 'other=127.0.0.1:0'], 'port from'),
                ([*target, '--name-record', 'echo.test'], 'NAME=ENDPOINT'),
                ([*target, '--name-record', 'echo.test=127.0.0.2:8080'], 'differs from outbound grant'),
                ([*target, '--name-record', 'echo.test=[::1]:8080'], 'lookup not granted'),
                (['--connect-name', 'echo.test:8081', *record], 'lookup not granted'),
                (['--connect-name', 'echo.test:08080', *record], 'port from'),
                (['--connect-name', 'localhost:8080', *record], 'lookup not granted')):
            argv = ['crank-stream', 'absent.crk', '--peer', peer, *flags]
            with (self.subTest(flags=flags), patch.object(sys, 'argv', argv),
                  patch.object(sys, 'stderr', io.StringIO()) as errors,
                  patch.object(socket, 'socket') as create, patch.object(socket, 'getaddrinfo') as lookup,
                  patch.object(run, 'run_session') as launch):
                with self.assertRaises(SystemExit) as failure:
                    run.main()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn(message, errors.getvalue())
                create.assert_not_called()
                lookup.assert_not_called()
                launch.assert_not_called()

    def test_family_selects_one_exact_answer_without_a_resolver(self):
        grant = '[0:0:0:0:0:0:0:1]:80'
        records = ['echo.test=127.0.0.1:80', 'Echo.Test=[::1]:80', 'echo.test=[::2]:81']
        with patch.object(socket, 'getaddrinfo', side_effect=AssertionError):
            self.assertEqual(run.named_target('ECHO.test:80', records, grant), grant)
            self.assertEqual(run.named_target('ECHO.test:80', records, '127.0.0.1:80'), '127.0.0.1:80')

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'requires Node and Clang')
    def test_named_connection_and_typed_take(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            for typed in ((False, True) if backend in ('interpreter', 'native') else (False,)):
                with self.subTest(backend=backend, typed=typed), ExitStack() as stack:
                    server, peer = bound(stack)
                    server.listen(1)
                    server.settimeout(60)
                    source = run.ROOT / 'tests/fixtures/stream-net.crk' if typed else run.HERE / 'reply.crk'
                    argv = [sys.executable, run.ROOT / 'crank-stream', source, '--backend', backend,
                            '--connect-name', f'ECHO.test:{server.getsockname()[1]}',
                            '--name-record', 'other.test=127.0.0.1:1', '--name-record', 'echo.test=' + peer,
                            '--peer', peer]
                    if typed:
                        argv.append('--network')
                    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                        try:
                            with server.accept()[0] as client:
                                self.assertEqual(exchange(client), b'ready\n\x00\xff\r\ndone\n')
                            out, err = child.communicate(timeout=60)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                        finally:
                            if child.poll() is None:
                                child.kill()
