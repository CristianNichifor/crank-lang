"""Hosted client TLS. Temporary identities, loopback peers and no external trust."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_net_endpoints import bound
from tools.connected_stream import run


class TLSOptions(unittest.TestCase):
    def test_require_complete_grants_before_setup(self):
        peer = '127.0.0.1:8080'
        ca = ['--tls-ca', 'missing.pem']
        name = ['--tls-server-name', 'echo.test']
        connect = ['--connect', peer]
        for flags in ([*connect, *ca], [*connect, *name], [*ca, *name, '--guest-dial', '--network'],
                      [*connect, *ca, *name, '--request-bytes', '0'],
                      [*connect, *ca, '--tls-server-name', '*.test'],
                      ['--connect-name', 'other.test:8080', '--name-record', 'other.test=' + peer, *ca, *name]):
            with self.subTest(flags=flags):
                result = subprocess.run([sys.executable, run.ROOT / 'crank-stream', 'missing.crk',
                                         '--peer', peer, *flags], capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_numeric_grant_checked_before_ca_or_socket(self):
        with patch.object(run, 'tls_client') as context, patch.object(socket, 'socket') as create:
            args = SimpleNamespace(connect='127.0.0.1:80', peer='127.0.0.1:81', tls_ca='missing')
            with self.assertRaises(PermissionError):
                run.run_session(args, None, None, None)
            context.assert_not_called()
            create.assert_not_called()


@unittest.skipUnless(os.name == 'posix' and run.ssl and shutil.which('openssl'), 'POSIX with ssl and openssl')
class TLSLoopback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name)
        cls.cert, cls.other = root / 'echo.pem', root / 'other.pem'
        for cert in (cls.cert, cls.other):
            config = root / 'ssl.cnf'
            config.write_text('[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n'
                              '[dn]\nCN=wrong.test\n[ext]\nsubjectAltName=DNS:echo.test\n')
            subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-newkey', 'rsa:2048',
                            '-days', '1', '-config', config, '-keyout', cert.with_suffix('.key'),
                            '-out', cert], check=True, capture_output=True, timeout=15)
        cls.context = run.ssl.SSLContext(run.ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(cls.cert, cls.cert.with_suffix('.key'))

    @contextmanager
    def launch(self, *, ca=None, name='echo.test', timeout=10, named=False, backend="interpreter"):
        with ExitStack() as stack:
            server, peer = bound(stack)
            server.listen(1)
            server.settimeout(30)
            target = ['--connect', peer]
            if named:
                target = ['--connect-name', 'ECHO.test:' + peer.split(':')[1], '--name-record', 'echo.test=' + peer]
            argv = [sys.executable, run.ROOT / 'crank-stream', run.ROOT / 'tests/fixtures/stream-net-exact.crk',
                    '--backend', backend, '--network', *target, '--peer', peer,
                    '--tls-ca', ca or self.cert, '--tls-server-name', name, '--timeout', str(timeout)]
            with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    with server.accept()[0] as raw:
                        raw.settimeout(10)
                        yield raw, child
                finally:
                    if child.poll() is None:
                        child.kill()

    def test_typed_binary_exchange_and_clean_shutdown(self):
        cases = [('interpreter', True)] + [(b, False) for b in ('interpreter', 'native', 'wasm', 'direct-wasm')]
        for backend, named in cases:
            with self.subTest(backend=backend, named=named), self.launch(named=named, backend=backend) as (raw, child):
                with self.context.wrap_socket(raw, server_side=True) as peer:
                    peer.sendall(b'\x00')
                    peer.sendall(b'\xff\r\n')
                    with peer.makefile('rb') as reply:
                        self.assertEqual(reply.read(4), b'\x00\xff\r\n')
                    peer.unwrap().close()
                out, err = child.communicate(timeout=10)
                self.assertEqual((child.returncode, out, err), (0, b'', b''))

    def test_refuse_wrong_identity_and_untrusted_certificate(self):
        for opts in ({'name': 'wrong.test'}, {'ca': self.other}):
            with self.subTest(opts=opts), self.launch(**opts) as (raw, child):
                with self.assertRaises(OSError):
                    self.context.wrap_socket(raw, server_side=True).close()
                _, err = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 1, err)
                self.assertIn(b'CERTIFICATE_VERIFY_FAILED', err)

    def test_handshake_deadline_releases_connection(self):
        with self.launch(timeout=0.25) as (raw, child):
            self.assertTrue(raw.recv(4096))
            _, err = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 1, err)
            self.assertIn(b'timed out', err)
            while raw.recv(4096):
                pass  # drain any remaining ClientHello fragments up to EOF

    def test_truncated_record_stream_is_not_clean_eof(self):
        with self.launch() as (raw, child):
            with self.context.wrap_socket(raw, server_side=True) as peer:
                peer.sendall(b'x')
                peer.shutdown(socket.SHUT_WR)
                _, err = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 1, err)
                self.assertIn(b'EOF', err)
