"""One Winsock listener handoff, multiple ordered grants and independently owned guests."""
from contextlib import contextmanager
import os
import select
import socket
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

from test_stream_peers import HOST, clients, endpoint, receive
from tools.connected_stream import run


# On POSIX, emulate only the Windows handoff and CLI transport selection.
# The shared listener is a real TCP socket, and all sessions run the threaded
# relay with real guests. A second attempt to read stdin must fail.
EMULATED = '''
import os, socket, sys, types
from tools.connected_stream import run
fd = int(sys.argv.pop(1))
def handoff(deadline):
    run.os = os
    run.shared_socket = None
    return socket.socket(fileno=fd)
run.shared_socket = handoff
run.os = types.SimpleNamespace(name='nt')
sys.exit(run.main())
'''


@contextmanager
def shared_listener(server, peers, *flags, network=False):
    mode = 'blocking' if server.gettimeout() is None else 'nonblocking'
    source = run.ROOT / 'tests/fixtures/stream-net-exact.crk' if network else run.HERE / 'reply.crk'
    args = [source, '--shared-socket', mode, '--accept-local', endpoint(server), '--peer', endpoint(peers[0]), *flags]
    if network:
        args.append('--network')
    for peer in peers[1:]:
        args.extend(('--next-peer', endpoint(peer)))
    if os.name == 'nt':
        command = [sys.executable, HOST, *args]
        options = dict(stdin=subprocess.PIPE)
    else:
        command = [sys.executable, '-c', EMULATED, str(server.fileno()), *args]
        options = dict(pass_fds=(server.fileno(),))
    with subprocess.Popen(command, cwd=run.ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as child:
        try:
            if os.name == 'nt':
                with child.stdin:
                    child.stdin.write(server.share(child.pid))
                child.stdin = None
            yield child
        finally:
            if child.poll() is None:
                child.kill()


class SharedListenerTests(unittest.TestCase):
    def assert_pending(self, server, client):
        ready, _, _ = select.select([server], [], [], 60)
        self.assertTrue(ready)
        with server.accept()[0] as queued:
            self.assertEqual(queued.getpeername(), client.getsockname())

    def test_sequential_echo_preserves_supervisor_queue(self):
        with clients() as (server, peers):
            for peer in peers:
                peer.connect(server.getsockname())
            with shared_listener(server, peers[:2], '--request-bytes', '4', network=True) as child:
                for peer, data in zip(peers, (b'a\x00bc', b'\xffxyz')):
                    peer.sendall(data)
                    self.assertEqual(receive(peer, 5), data)
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (0, b'', b''))
            if os.name == 'posix':
                self.assertFalse(os.get_blocking(server.fileno()))
            self.assert_pending(server, peers[2])

    def test_parallel_finishes_second_guest_before_first_in_grant_order(self):
        with clients(2) as (server, peers):
            for peer in peers:
                peer.connect(server.getsockname())
            with shared_listener(server, peers, '--parallel-peers', network=True) as child:
                peers[1].shutdown(socket.SHUT_WR)
                self.assertEqual(peers[1].recv(1), b'')  # status 10
                peers[0].sendall(b'ab')
                peers[0].shutdown(socket.SHUT_WR)
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (12, b'', b''))

    def test_parallel_admission_refusal_starts_no_guest(self):
        with clients() as (server, peers):
            for i in (0, 2, 1):
                peers[i].connect(server.getsockname())
            with shared_listener(server, peers[:2], '--parallel-peers') as child:
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(peers[0].recv(6), b'')  # No greeting.
            self.assert_pending(server, peers[1])

    def test_worker_refusal_cancels_stalled_guest_and_restores_mode(self):
        with clients() as (server, peers):
            server.setblocking(True)
            with shared_listener(server, peers, '--peer-workers', '2', '--timeout', '60') as child:
                peers[0].connect(server.getsockname())
                self.assertEqual(receive(peers[0], 6), b'ready\n')
                peers[2].connect(server.getsockname())
                peers[1].connect(server.getsockname())
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(peers[0].recv(1), b'')
            if os.name == 'posix':
                self.assertTrue(os.get_blocking(server.fileno()))
            self.assert_pending(server, peers[1])

    def test_worker_slot_reuse_while_first_peer_is_idle(self):
        with clients() as (server, peers):
            with shared_listener(server, peers, '--peer-workers', '2') as child:
                for peer in peers[:2]:
                    peer.connect(server.getsockname())
                    self.assertEqual(receive(peer, 6), b'ready\n')
                peers[2].connect(server.getsockname())
                self.assertTrue(select.select([server], [], [], 30)[0])
                for i in (1, 2, 0):
                    if i == 2:
                        self.assertEqual(receive(peers[i], 6), b'ready\n')
                    peers[i].shutdown(socket.SHUT_WR)
                    self.assertEqual(receive(peers[i], 6), b'done\n')
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (0, b'', b''))

    def test_second_accept_timeout_closes_each_copy_and_restores_mode(self):
        for mode in ('blocking', 'nonblocking'):
            with self.subTest(mode=mode), clients(2) as (server, peers):
                server.setblocking(mode == 'blocking')
                peers[0].connect(server.getsockname())
                args = Mock(peer=endpoint(peers[0]), next_peer=[endpoint(peers[1])],
                            shared_socket=mode, accept_local=endpoint(server), timeout=0.5,
                            peer_workers=None, parallel_peers=False, poll_peers=False)
                shared = server.dup()
                copies = []
                duplicate = socket.socket.dup

                def record(sock):
                    self.assertIs(sock, shared)
                    copies.append(duplicate(sock))
                    return copies[-1]

                with patch.object(run, 'shared_socket', return_value=shared) as handoff, \
                        patch.object(socket.socket, 'dup', record), \
                        patch.object(run, 'run_session', return_value=0) as guest:
                    with self.assertRaises(TimeoutError):
                        run.serve_peers(args, None, run.threaded_relay)
                handoff.assert_called_once()
                guest.assert_called_once()
                self.assertEqual(len(copies), 2)
                for sock in [shared, *copies]:
                    self.assertEqual(sock.fileno(), -1)
                    self.assertEqual(sock.getblocking(), mode == 'blocking')
                peers[1].connect(server.getsockname())
                self.assert_pending(server, peers[1])

    def test_validate_entire_list_before_handoff(self):
        with clients(2) as (server, peers):
            args = Mock(peer=endpoint(peers[0]), next_peer=list(map(endpoint, peers)),
                        shared_socket='blocking', accept_local=endpoint(server))
            with patch.object(run, 'shared_socket') as handoff:
                with self.assertRaisesRegex(ValueError, 'only once'):
                    run.serve_peers(args, None, run.threaded_relay)
                args.next_peer = [endpoint(peers[1]), '[::1]:1000']
                with self.assertRaisesRegex(ValueError, 'same address family'):
                    run.serve_peers(args, None, run.threaded_relay)
                handoff.assert_not_called()

    def test_threaded_relay_cancellation_unblocks_both_guest_pipe_pumps(self):
        cancelled = threading.Event()
        killed = threading.Event()
        blocked = threading.Barrier(2, action=cancelled.set, timeout=60)

        def pipe_io(_):
            blocked.wait()
            if not killed.wait(60):
                raise TimeoutError('guest was not stopped')
            raise BrokenPipeError

        stream, guest = Mock(), Mock()
        stream.recv.return_value = b'x'
        guest.stdout.read.side_effect = guest.stdin.write.side_effect = pipe_io
        guest.poll.return_value = None
        guest.kill.side_effect = killed.set
        with self.assertRaisesRegex(InterruptedError, 'cancelled'):
            run.threaded_relay(stream, guest, 60, cancelled=cancelled)
        guest.kill.assert_called_once_with()
