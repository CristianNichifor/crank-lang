"""Simultaneous, independently scoped guests on a bounded POSIX listener."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from test_stream_peers import clients, endpoint, launch
from test_stream_scratch import ENGINES, HOST, SOURCE, receive


@contextmanager
def scratch(root, backend, server, group):
    fd = server.fileno()
    cmd = [sys.executable, HOST, SOURCE, '--backend', backend, '--fd', str(fd),
           '--accept-local', endpoint(server), '--peer', endpoint(group[0]),
           '--next-peer', endpoint(group[1]), '--parallel-peers', '--scratch-files']
    with subprocess.Popen(cmd, pass_fds=(fd,), env=dict(os.environ, TMPDIR=root),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()


@unittest.skipUnless(os.name == 'posix', 'POSIX descriptor passing')
class ParallelPeers(unittest.TestCase):
    def test_denial_closes_admitted_stream_without_starting_first_guest(self):
        with clients() as (server, group):
            for i in [0, 2, 1]:
                group[i].connect(server.getsockname())
            with launch(server, list(map(endpoint, group[:2])), network=False, extra=['--parallel-peers']) as child:
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(group[0].recv(6), b'')  # reply.crk sends ready on entry
            self.assertFalse(os.get_blocking(server.fileno()))
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), group[1].getsockname())

    def test_network_failure_still_joins_sibling(self):
        for backend in ('native', 'interpreter'):
            with self.subTest(backend=backend), clients(2) as (server, group):
                for peer in group:
                    peer.connect(server.getsockname())
                with launch(server, list(map(endpoint, group)), backend, extra=['--parallel-peers']) as child:
                    group[1].sendall(b'done')
                    self.assertEqual(receive(group[1], 4), b'done')
                    group[0].sendall(b'ab')
                    group[0].shutdown(socket.SHUT_WR)
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out, err), (12, b'', b''))

    def test_first_grant_status_wins_even_if_second_exits_first(self):
        with clients(2) as (server, group):
            for peer in group:
                peer.connect(server.getsockname())
            with launch(server, list(map(endpoint, group)), extra=['--parallel-peers']) as child:
                group[1].shutdown(socket.SHUT_WR)  # status 10
                self.assertEqual(group[1].recv(1), b'')
                group[0].sendall(b'abc')
                group[0].shutdown(socket.SHUT_WR)  # status 13
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (13, b'', b''))

    def test_parallel_requires_an_ordered_listener_list(self):
        with clients(1) as (server, group):
            with launch(server, [endpoint(group[0])], extra=['--parallel-peers']) as child:
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (2, b''))
                self.assertIn(b'--parallel-peers requires --next-peer', err)

    @unittest.skipUnless(sys.platform.startswith('linux') and Path('/proc/self/fd').is_dir()
                         and shutil.which('node') and shutil.which('clang'), 'Linux scratch, Node and Clang')
    def test_independent_file_progress_and_cancellation(self):
        for backend in ENGINES:
            for cancel in (False, True):
                with self.subTest(backend=backend, cancel=cancel), tempfile.TemporaryDirectory() as root:
                    with clients(2) as (server, group):
                        server.setblocking(True)
                        first, second = group
                        for peer in group:
                            peer.connect(server.getsockname())
                        with scratch(root, backend, server, group) as child:
                            first.sendall(b'\x02abcd')
                            second.sendall(b'\x02efgh')
                            # Both sessions must publish a private file before either
                            # is allowed to receive the second half of its request.
                            until = time.monotonic() + 35
                            while time.monotonic() < until and child.poll() is None:
                                files = Path(root).glob('crank-stream-*/scratch/records')
                                if sorted(f.read_bytes() for f in files) == [b'abcd', b'efgh']:
                                    break
                                time.sleep(0.03)
                            else:
                                self.fail(f'sessions stalled or exited {child.poll()}')
                            self.assertTrue(os.get_blocking(server.fileno()))
                            if cancel:
                                child.terminate()
                            else:
                                for peer, data in [(second, b'efgh'), (first, b'abcd')]:
                                    peer.sendall(b'next')
                                    peer.shutdown(socket.SHUT_WR)
                                    self.assertEqual(receive(peer, 9), b'next' + data)
                            out, err = child.communicate(timeout=60)
                            self.assertEqual((child.returncode, out, err),
                                             (128 + signal.SIGTERM if cancel else 0, b'', b''))
                        self.assertFalse(list(Path(root).glob('crank-stream-*')))
                        for peer in group:
                            self.assertEqual(peer.recv(1), b'')
