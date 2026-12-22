"""Independent native TCP grants are validated before the guest starts."""
from contextlib import ExitStack
from pathlib import Path
import os
import socket
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from test_connected_stream import HOST, pair, receive, run


SOURCE = Path(__file__).parent / 'fixtures' / 'stream-native-grants.crk'


def launch_grants(primary, grants, *, source=SOURCE, options=(), backend='native', cwd=None):
    stream, _, peer = primary
    argv = [sys.executable, HOST, source, '--backend', backend, '--network',
            '--peer', peer, '--timeout', '10', *options]
    if os.name == 'nt':
        mode = 'blocking' if stream.gettimeout() is None else 'nonblocking'
        argv += ['--shared-socket', mode]
        for _, _, allowed in grants:
            argv += ['--grant-shared', allowed]
        child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for granted, _, _ in [primary, *grants]:
                record = granted.share(child.pid)
                child.stdin.write(len(record).to_bytes(2, 'little') + record)
            child.stdin.close()
            child.stdin = None
            return child
        except BaseException:
            child.kill()
            child.communicate()
            raise
    argv += ['--fd', str(stream.fileno())]
    for granted, _, allowed in grants:
        argv += ['--grant-fd', f'{granted.fileno()},{allowed}']
    return subprocess.Popen(argv, cwd=cwd, pass_fds=(stream.fileno(), *(g[0].fileno() for g in grants)),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'requires native TCP grants')
class NativeNetworkGrantTests(unittest.TestCase):
    launch = staticmethod(launch_grants)

    def test_ready_write_progresses_while_two_independent_reads_would_block(self):
        self.check_ready_write(fill_output=False)

    def test_ready_write_progresses_with_a_full_output_buffer(self):
        self.check_ready_write(fill_output=True)

    def check_ready_write(self, *, fill_output):
        with ExitStack() as stack:
            first, second, ready = [stack.enter_context(pair()) for _ in range(3)]
            if fill_output:
                first[0].setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                first[1].setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                ready[1].sendall(b'w')
            with self.launch(first, [second, ready]) as host:
                try:
                    first[0].close()
                    second[0].close()
                    ready[0].close()
                    self.assertEqual(receive(ready[1], 1), b'w' if fill_output else b'!')
                    second[1].sendall(b'b')
                    first[1].sendall(b'a')
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_two_execution_slots_progress_and_cancel_a_wait_on_two_grants(self):
        source = SOURCE.with_name('stream-native-grants-cancel.crk')
        options = ('--clock', '--parallel-io', '--threads', '2')
        with ExitStack() as stack:
            first, second, ready = [stack.enter_context(pair()) for _ in range(3)]
            with self.launch(first, [second, ready], source=source, options=options) as host:
                try:
                    first[0].close()
                    second[0].close()
                    ready[0].close()
                    # The peers withhold input until cancellation is confirmed.
                    # Source-order execution would time out before the second byte.
                    observed = receive(ready[1], 2)
                    if observed == b'!c':
                        second[1].sendall(b'b')
                        first[1].sendall(b'a')
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    self.assertEqual(observed, b'!c')
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_short_read_and_eof_release_both_slots_for_a_ready_write(self):
        source = SOURCE.with_name('stream-native-grants-short.crk')
        options = ('--clock', '--parallel-io', '--threads', '2')
        with ExitStack() as stack:
            first, second, ready = [stack.enter_context(pair()) for _ in range(3)]
            with self.launch(first, [second, ready], source=source, options=options) as host:
                try:
                    for stream, _, _ in (first, second, ready):
                        stream.close()
                    # Neither read can complete until the third task writes.
                    observed = receive(ready[1], 1)
                    if observed == b'!':
                        first[1].sendall(b'a')
                        second[1].shutdown(socket.SHUT_WR)
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    self.assertEqual(observed, b'!')
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_suspended_read_helper_and_direct_read_release_both_slots(self):
        source = SOURCE.with_name('stream-native-grants-suspend.crk')
        options = ('--clock', '--parallel-io', '--threads', '2')
        with ExitStack() as stack:
            first, second, ready = [stack.enter_context(pair()) for _ in range(3)]
            first[1].sendall(b'a')
            second[1].sendall(b'b')
            with self.launch(first, [second, ready], source=source, options=options) as host:
                try:
                    first[0].close()
                    second[0].close()
                    ready[0].close()
                    self.assertEqual(receive(ready[1], 1), b'!')
                    second[1].sendall(b'd')
                    self.assertEqual(receive(ready[1], 1), b'c')
                    first[1].sendall(b'c')
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_full_output_helper_suspends_and_resumes_from_cancelled_prefix(self):
        source = SOURCE.with_name('stream-native-grants-suspend.crk')
        options = ('--clock', '--parallel-io', '--threads', '2')
        with ExitStack() as stack:
            first, second, ready = [stack.enter_context(pair()) for _ in range(3)]
            first[0].setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            first[1].setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            second[1].sendall(b'b')
            ready[1].sendall(b'w')
            with self.launch(first, [second, ready], source=source, options=options) as host:
                try:
                    first[0].close()
                    second[0].close()
                    ready[0].close()
                    self.assertEqual(receive(ready[1], 1), b'!')
                    second[1].sendall(b'd')
                    self.assertEqual(receive(ready[1], 1), b'c')
                    # Drain only after the independent job and cancellation. The
                    # second scope must reuse this grant at the accepted offset.
                    size = 1048576
                    wire = receive(first[1], size + 1)
                    out, err = host.communicate(timeout=15)
                    self.assertEqual((host.returncode, err), (0, b''))
                    sent = int(out.strip())
                    self.assertGreater(sent, 0)
                    self.assertLess(sent, size)
                    self.assertEqual(len(wire), size)
                    self.assertEqual(wire, b'x' * sent + b'y' * (size - sent))
                finally:
                    if host.poll() is None:
                        host.kill()

    @unittest.skipUnless(os.name == 'nt', 'requires shared Winsock event registration')
    def test_restore_blocking_with_live_shared_winsock_registration(self):
        import ctypes
        ws = ctypes.WinDLL('ws2_32')
        ws.WSACreateEvent.restype = ctypes.c_void_p
        ws.WSACloseEvent.argtypes = [ctypes.c_void_p]
        ws.WSAEventSelect.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_long]
        with pair() as (stream, _, _), stream.dup() as guest:
            event = ws.WSACreateEvent()
            self.assertTrue(event)
            try:
                self.assertEqual(ws.WSAEventSelect(guest.fileno(), event, 1), 0)
                run.restore_windows_grants([stream], True)
                self.assertTrue(stream.getblocking())
            finally:
                ws.WSACloseEvent(event)

    def test_native_cleanup_disarms_all_shared_events_before_restoring_modes(self):
        # A terminated guest leaves the event registration on the socket.
        first, second = Mock(), Mock()
        first.fileno.return_value = 0x100000001
        second.fileno.return_value = 2
        winsock = Mock()
        events = set((first.fileno(), second.fileno()))

        def clear(fd, event, mask):
            self.assertEqual((event, mask), (None, 0))
            events.remove(fd)
            return 0

        winsock.WSAEventSelect.side_effect = clear

        def fail(mode):
            self.assertNotIn(second.fileno(), events)
            raise OSError('mode change failed')

        second.setblocking.side_effect = fail
        with patch('ctypes.WinDLL', return_value=winsock, create=True):
            with self.assertRaisesRegex(OSError, 'mode change failed'):
                run.restore_windows_grants([first, second], True)
        self.assertFalse(events)
        first.setblocking.assert_called_once_with(True)
        second.setblocking.assert_called_once_with(True)

    def test_darwin_grants_distinguish_local_endpoints_and_reject_aliases(self):
        with socket.socket() as listener, ExitStack() as stack:
            listener.bind(('127.0.0.1', 0))
            listener.listen(2)
            streams = []
            for _ in range(2):
                stream = stack.enter_context(socket.create_connection(listener.getsockname(), 5))
                stack.enter_context(listener.accept()[0])
                streams.append(stream)
            alias = stack.enter_context(streams[0].dup())
            identities = set()
            with patch.object(run.sys, 'platform', 'darwin'):
                for stream in streams:
                    run.register_grant(stream, identities)
                with self.assertRaisesRegex(ValueError, 'distinct sockets'):
                    run.register_grant(alias, identities)
            self.assertEqual(len(identities), 2)

    def test_duplicate_socket_identity_is_rejected_even_with_different_fds(self):
        with pair() as primary, primary[0].dup() as alias:
            duplicate = alias, primary[1], primary[2]
            with self.launch(primary, [duplicate]) as host:
                _, err = host.communicate(timeout=15)
                self.assertEqual(host.returncode, 1)
                self.assertIn(b'distinct sockets', err)

    def test_wrong_peer_is_rejected_before_launch(self):
        with pair() as first, pair() as second:
            wrong = second[0], second[1], first[2]
            with self.launch(first, [wrong]) as host:
                _, err = host.communicate(timeout=15)
                self.assertEqual(host.returncode, 1)
                self.assertIn(b'endpoint not granted', err)
