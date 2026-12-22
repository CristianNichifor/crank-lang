"""Granted DNS without external lookups or connections."""
from pathlib import Path
import shutil
import socket
import subprocess
import unittest
from unittest.mock import Mock, patch

from tools.connected_stream import resolve
from tools.connected_stream._resolver import failure, lookup


EXAMPLE = Path(__file__).resolve().parents[1] / 'tools/connected_stream/resolve.crk'


def record(ip, scope=0):
    if ':' in ip:
        return socket.AF_INET6, socket.SOCK_STREAM, 0, '', (ip, 0, 0, scope)
    return socket.AF_INET, socket.SOCK_STREAM, 0, '', (ip, 0)


class ResolverTests(unittest.TestCase):
    def test_exact_grant_before_lookup(self):
        resolver = Mock()
        good = b'\x03\x04\x09Echo.test'.ljust(256, b'\0')
        for bad in (good[:-1], good + b'x', good[:-1] + b'x', b'\1' + good[1:],
                    good[:2] + b'\x08' + good[3:], good.replace(b'Echo', b'Other'),
                    good.replace(b'Echo', b'Ec\0o'), good.replace(b'\x04', b'\x06')):
            self.assertEqual(resolve.answer(bad, 'echo.test', 4, resolver), failure(1))
        resolver.assert_not_called()
        resolve.answer(good, 'echo.test', 4, resolver)
        resolver.assert_called_once_with('echo.test', 4)

    def test_invalid_supervisor_grants(self):
        with patch.object(resolve.run, 'prepare_session') as prepare:
            for name, family in [('*.test', 4), ('echo.test.', 4), ('127.0.0.1', 4),
                                 ('é.test', 4), ('echo.test', 5), ('echo.test', 4.0)]:
                with self.assertRaises(ValueError):
                    resolve.launch(EXAMPLE, 'interpreter', name, family)
            prepare.assert_not_called()

    @patch.object(socket, 'getaddrinfo')
    def test_family_and_bounds(self, get):
        get.return_value = [record('::1')] * 9
        self.assertEqual(lookup('echo.test', 6), b'\0\1' + bytes(15) + b'\1' + bytes(112))
        get.assert_called_once_with('echo.test.', None, socket.AF_INET6, socket.SOCK_STREAM)
        get.return_value = [record(f'127.0.0.{i}') for i in range(1, 9)]
        self.assertEqual(lookup('echo.test', 4)[:2], b'\0\x08')
        get.return_value.append(record('127.0.0.9'))
        self.assertEqual(lookup('echo.test', 4), failure(4))
        for bad in ('::ffff:127.0.0.1', '127.0.0.1', 'fe80::1%1', 'bad'):
            get.return_value = [record('::1'), record(bad)]
            self.assertEqual(lookup('echo.test', 6), failure(2))
        get.return_value = [record('fe80::1', 2)]
        self.assertEqual(lookup('echo.test', 6), failure(2))
        get.return_value = []
        self.assertEqual(lookup('echo.test', 4), failure(3))
        get.side_effect = socket.gaierror(socket.EAI_NONAME, 'not found')
        self.assertEqual(lookup('echo.test', 4), failure(3))
        get.side_effect = OSError()
        self.assertEqual(lookup('echo.test', 4), failure(2))

    @patch.object(subprocess, 'check_output')
    def test_worker_failure(self, worker):
        worker.return_value = b'short'
        self.assertEqual(resolve.system_lookup('echo.test', 4), failure(2))
        worker.side_effect = subprocess.TimeoutExpired('worker', 5)
        self.assertEqual(resolve.system_lookup('echo.test', 4), failure(5))
        self.assertEqual(worker.call_args.kwargs['timeout'], 5)

    def test_hosted_guest(self):
        backends = ['interpreter', 'native']
        if shutil.which('node'):
            backends.extend(['wasm', 'direct-wasm'])
        for backend in backends:
            with self.subTest(backend=backend), patch.object(socket, 'socket') as create, \
                    patch.object(socket, 'getaddrinfo', return_value=[record('127.0.0.1')]) as get:
                self.assertEqual(resolve.launch(EXAMPLE, backend, 'ECHO.test', 4, lookup=lookup), 0)
                get.assert_called_once_with('echo.test.', None, socket.AF_INET, socket.SOCK_STREAM)
                create.assert_not_called()

    def test_hosted_refusal(self):
        resolver = Mock()
        for name, family in [('other.test', 4), ('echo.test', 6)]:
            with self.assertRaises(PermissionError):
                resolve.launch(EXAMPLE, 'interpreter', name, family, lookup=resolver)
        resolver.assert_not_called()
