"""Integration checks with inherited TCP descriptors, pipes and live Crank programs."""
from contextlib import contextmanager
import os
import shutil
import socket
import subprocess
import sys
import unittest

from tools.connected_stream import run


@contextmanager
def pair(host='127.0.0.1'):
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    with socket.socket(family) as listener, socket.socket(family) as stream:
        listener.bind((host, 0))
        listener.listen(1)
        stream.settimeout(15)
        stream.connect(listener.getsockname())
        with listener.accept()[0] as peer:
            peer.settimeout(15)
            name = f'[{host}]' if family == socket.AF_INET6 else host
            yield stream, peer, f'{name}:{peer.getsockname()[1]}'


def receive(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def launch(stream, peer, backend, source=run.HERE / 'reply.crk', timeout=20):
    fd = stream.fileno()
    cmd = [sys.executable, run.HERE / 'run.py', source, '--fd', str(fd), '--peer', peer,
           '--backend', backend, '--timeout', str(timeout)]
    return subprocess.Popen(cmd, pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class ConnectedStreamTests(unittest.TestCase):
    def test_strict_grant_syntax(self):
        for text in ['localhost:80', '127.0.0.1:0', '127.0.0.1:080', '127.0.0.1:65536', '::1:80',
                     '[::ffff:127.0.0.1]:80', '[fe80::1%1]:80', '[::1]:-1', '[]:80']:
            with self.subTest(text=text), self.assertRaises(ValueError):
                run.peer_grant(text)

    def test_non_stream_or_unconnected_socket_refused(self):
        grant = run.peer_grant('127.0.0.1:80')
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            with socket.socket(socket.AF_INET, kind) as stream:
                with self.assertRaises((ValueError, OSError)):
                    run.check_peer(stream, grant)

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX pass_fds')
    def test_peer_mismatch_rejected_before_compilation_or_read(self):
        with pair() as (stream, peer, name):
            peer.sendall(b'unread')
            with launch(stream, name.replace('127.0.0.1', '127.0.0.2'), 'native', 'absent.crk') as child:
                out, err = child.communicate(timeout=10)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'endpoint not granted', err)
                self.assertEqual(out, b'')
            self.assertEqual(receive(stream, 6), b'unread')

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX pass_fds')
    def test_host_effect_rejection(self):
        with pair() as (stream, peer, name):
            with launch(stream, name, 'interpreter', run.ROOT / 'tests/pass/time-wall-sleep.crk') as child:
                out, err = child.communicate(timeout=10)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'clock', err)
                self.assertEqual(out, b'')

    @unittest.skipUnless(os.name == 'posix', 'uses POSIX pass_fds')
    def test_session_timeout_terminates_guest(self):
        with pair() as (stream, peer, name):
            with launch(stream, name, 'interpreter', timeout=0.1) as child:
                _, err = child.communicate(timeout=10)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'timed out', err)
            # The passing process still owns its descriptor.
            peer.sendall(b'x')
            self.assertEqual(stream.recv(1), b'x')

    @unittest.skipUnless(os.name == 'posix' and shutil.which('node') and shutil.which('clang'),
                         'requires POSIX pass_fds, Node and Clang')
    def test_duplex_before_eof_and_final_output_after_half_close(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            for host in ('127.0.0.1', '::1'):
                with self.subTest(backend=backend, host=host), pair(host) as (stream, peer, name):
                    with launch(stream, name, backend) as child:
                        stream.close()
                        try:
                            self.assertEqual(receive(peer, 6), b'ready\n')
                            for data in (b'a', b'\x00\xff\x01', bytes(range(256)) * 300):
                                peer.sendall(data)
                                self.assertEqual(receive(peer, len(data)), data)
                            peer.shutdown(socket.SHUT_WR)
                            self.assertEqual(receive(peer, 5), b'done\n')
                            self.assertEqual(peer.recv(1), b'')
                            out, err = child.communicate(timeout=10)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                        finally:
                            if child.poll() is None:
                                child.kill()
