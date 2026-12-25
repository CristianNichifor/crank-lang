"""Rolling admission on an inherited listener with a fixed grant sequence."""
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from test_stream_peers import clients, endpoint, launch, receive
from test_stream_scratch import HOST, SOURCE


@unittest.skipUnless(os.name == 'posix', 'POSIX descriptor passing')
class PeerWorkers(unittest.TestCase):
    def finish(self, peer, data):
        peer.sendall(data)
        peer.shutdown(socket.SHUT_WR)
        self.assertEqual(receive(peer, len(data) + 6), data + b'done\n')

    def test_slow_arrivals_and_backpressure_then_reuse_later_slot(self):
        with clients(4) as (server, peers):
            first, second, third, extra = peers
            with launch(server, list(map(endpoint, peers[:3])), network=False,
                        extra=['--peer-workers', '2']) as child:
                first.connect(server.getsockname())
                # A batch admission barrier would deadlock here.
                self.assertEqual(receive(first, 6), b'ready\n')
                second.connect(server.getsockname())
                self.assertEqual(receive(second, 6), b'ready\n')
                third.connect(server.getsockname())
                self.assertFalse(select.select([third], [], [], 0.25)[0])
                self.assertTrue(select.select([server], [], [], 1)[0])
                extra.connect(server.getsockname())
                self.finish(second, b'second')
                # A slot freed out of grant order must be reused immediately.
                self.assertEqual(receive(third, 6), b'ready\n')
                self.finish(third, b'third')
                self.finish(first, b'first')
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (0, b'', b''))
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), extra.getsockname())

    def test_failure_order_and_progress_after_guest_failure(self):
        with clients() as (server, peers):
            for peer in peers:
                peer.connect(server.getsockname())
            with launch(server, list(map(endpoint, peers)), extra=['--peer-workers', '2']) as child:
                peers[1].shutdown(socket.SHUT_WR)  # 10
                self.assertEqual(peers[1].recv(1), b'')
                peers[2].sendall(b'done')
                self.assertEqual(receive(peers[2], 4), b'done')
                peers[0].sendall(b'ab')
                peers[0].shutdown(socket.SHUT_WR)  # 12
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (12, b'', b''))

    def test_wrong_arrival_cancels_active_guest_and_preserves_pending_peer(self):
        with clients() as (server, peers):
            server.setblocking(True)
            with launch(server, list(map(endpoint, peers)), network=False,
                        extra=['--peer-workers', '2']) as child:
                peers[0].connect(server.getsockname())
                self.assertEqual(receive(peers[0], 6), b'ready\n')
                peers[2].connect(server.getsockname())
                peers[1].connect(server.getsockname())
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertTrue(os.get_blocking(server.fileno()))
            self.assertEqual(peers[0].recv(1), b'')
            server.settimeout(30)
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), peers[1].getsockname())

    def test_validate_worker_options_and_all_grants_before_accept(self):
        with clients(2) as (server, peers):
            first, second = map(endpoint, peers)
            peers[0].connect(server.getsockname())
            for grants, opts, error in [
                    ([first], ['1'], b'requires --next-peer'),
                    ([first, second], ['0'], b'1 to 8'), ([first, second], ['9'], b'1 to 8'),
                    ([first, second], ['2', '--parallel-peers'], b'not allowed'),
                    ([first] + [second]*32, ['2'], b'at most 31'),
                    ([first, second, first], ['2'], b'only once')]:
                with self.subTest(error=error), launch(server, grants, extra=['--peer-workers', *opts]) as child:
                    out, err = child.communicate(timeout=60)
                    self.assertNotEqual(child.returncode, 0)
                    self.assertIn(error, err)
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), peers[0].getsockname())

    @unittest.skipUnless(sys.platform.startswith('linux') and Path('/proc/self/fd').is_dir(),
                         'scratch files require Linux with /proc/self/fd')
    def test_cancel_during_backpressure_removes_private_files(self):
        with clients(2) as (server, peers), tempfile.TemporaryDirectory() as root:
            fd = server.fileno()
            cmd = [sys.executable, HOST, SOURCE, '--fd', str(fd), '--accept-local', endpoint(server),
                   '--peer', endpoint(peers[0]), '--next-peer', endpoint(peers[1]),
                   '--peer-workers', '1', '--scratch-files']
            for peer in peers:
                peer.connect(server.getsockname())
            with subprocess.Popen(cmd, pass_fds=(fd,), env=dict(os.environ, TMPDIR=root),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    peers[0].sendall(b'\x02abcd')
                    limit = time.monotonic() + 60
                    while child.poll() is None and time.monotonic() < limit:
                        files = list(Path(root).glob('crank-stream-*/scratch/records'))
                        if files and files[0].read_bytes() == b'abcd':
                            break
                        time.sleep(0.02)
                    else:
                        self.fail('guest did not stage a record')
                    child.terminate()
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out, err), (128 + signal.SIGTERM, b'', b''))
                finally:
                    if child.poll() is None:
                        child.kill()
            self.assertFalse(list(Path(root).glob('crank-stream-*')))
            self.assertEqual(peers[0].recv(1), b'')
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), peers[1].getsockname())
