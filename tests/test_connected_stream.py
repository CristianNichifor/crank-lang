"""Integration checks with granted TCP streams, pipes and live Crank programs."""
from contextlib import contextmanager
import errno
import os
import shutil
import socket
import tempfile
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

from tools.connected_stream import run

HOST = run.ROOT / 'crank-stream'


@contextmanager
def pair(host='127.0.0.1'):
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    with socket.socket(family) as listener, socket.socket(family) as stream:
        listener.bind((host, 0))
        listener.listen(1)
        stream.settimeout(60)
        stream.connect(listener.getsockname())
        with listener.accept()[0] as peer:
            peer.settimeout(60)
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


def launch(stream, peer, backend, source=run.HERE / 'reply.crk', timeout=60, accept_local=None,
           request_bytes=None, network=False, clock=False, parallel_io_threads=None):
    fd = stream.fileno()
    cmd = [sys.executable, HOST, source, '--peer', peer, '--backend', backend, '--timeout', str(timeout)]
    if network:
        cmd.append('--network')
    if clock:
        cmd.append('--clock')
    if parallel_io_threads is not None:
        cmd.extend(['--parallel-io', '--threads', str(parallel_io_threads)])
    if request_bytes is not None:
        cmd.extend(['--request-bytes', str(request_bytes)])
    if accept_local is not None:
        cmd.extend(['--accept-local', accept_local])
    if os.name == 'nt':
        mode = 'blocking' if stream.gettimeout() is None else 'nonblocking'
        child = subprocess.Popen([*cmd, '--shared-socket', mode], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            child.stdin.write(stream.share(child.pid))
            child.stdin.close()
            child.stdin = None
            return child
        except BaseException:
            child.kill()
            child.wait()
            raise
    return subprocess.Popen([*cmd, '--fd', str(fd)], pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class SharedSocketTests(unittest.TestCase):
    def test_fragmented_and_invalid_handoffs(self):
        chunks = iter([b'abc', b'def'])
        available = Mock(side_effect=[0, 3, 3, BrokenPipeError()])
        self.assertEqual(run.read_share(available, lambda n: next(chunks), run.time.monotonic() + 5), b'abcdef')
        for counts, message in (([4097], 'oversized'), ([3, 4094], 'oversized'), ([BrokenPipeError()], 'empty')):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                run.read_share(Mock(side_effect=counts), lambda n: b'a' * n, run.time.monotonic() + 5)
        with self.assertRaisesRegex(TimeoutError, 'handoff timed out'):
            run.read_share(lambda: 0, Mock(), run.time.monotonic() + 0.02)

    def test_shared_listener_closes_only_its_copy(self):
        with listening() as (server, client, local, peer):
            client.connect(server.getsockname())
            duplicate = server.dup()
            with patch.object(run, 'shared_socket', return_value=duplicate):
                with run.granted_stream(None, peer, local, 2, 'blocking') as accepted:
                    self.assertEqual(duplicate.fileno(), -1)
                    self.assertEqual(accepted.getpeername(), client.getsockname())
                self.assertEqual(accepted.fileno(), -1)
            self.assertGreaterEqual(server.fileno(), 0)

    def test_shared_listener_restores_mode_after_timeout(self):
        for mode in ('blocking', 'nonblocking'):
            with self.subTest(mode=mode), listening() as (server, client, local, peer):
                duplicate = server.dup()
                with patch.object(run, 'shared_socket', return_value=duplicate):
                    with self.assertRaises(TimeoutError), run.granted_stream(None, peer, local, 0.05, mode):
                        self.fail('unexpected accept')
                self.assertEqual(duplicate.fileno(), -1)
                self.assertEqual(duplicate.getblocking(), mode == 'blocking')
                if os.name == 'posix':
                    self.assertEqual(os.get_blocking(server.fileno()), mode == 'blocking')

    def test_shared_stream_restores_mode_on_guest_failure(self):
        with pair() as (stream, peer, name):
            stream.setblocking(True)
            duplicate = stream.dup()
            with patch.object(run, 'shared_socket', return_value=duplicate):
                with self.assertRaisesRegex(RuntimeError, 'failed guest'):
                    with run.granted_stream(None, name, None, 2, 'blocking') as owned:
                        owned.settimeout(0.2)
                        raise RuntimeError('failed guest')
            self.assertEqual(duplicate.fileno(), -1)
            if os.name == 'posix':
                self.assertTrue(os.get_blocking(stream.fileno()))
            peer.sendall(b'x')
            self.assertEqual(stream.recv(1), b'x')

    @unittest.skipUnless(os.name == 'nt', 'Winsock socket sharing')
    def test_bad_share_and_stalled_pipe_fail_before_guest(self):
        argv = [sys.executable, HOST, 'absent.crk', '--shared-socket', 'blocking', '--peer',
                '127.0.0.1:8080', '--timeout', '0.2']
        for data in (b'', b'bad', b'x' * 4097):
            result = subprocess.run(argv, input=data, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'connected stream:', result.stderr)
            self.assertNotIn(b'absent.crk', result.stderr)
            self.assertNotIn(b'Traceback', result.stderr)
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            self.assertEqual(child.wait(timeout=60), 1)
            self.assertIn(b'handoff timed out', child.stderr.read())


class ConnectedStreamTests(unittest.TestCase):
    def test_strict_grant_syntax(self):
        for text in ['localhost:80', '127.0.0.1:0', '127.0.0.1:080', '127.0.0.1:65536', '::1:80',
                     '[::ffff:127.0.0.1]:80', '[fe80::1%1]:80', '[::1]:-1', '[]:80', '[::]:80', '0.0.0.0:80']:
            with self.subTest(text=text), self.assertRaises(ValueError):
                run.peer_grant(text)

    def test_non_stream_or_unconnected_socket_refused(self):
        grant = run.peer_grant('127.0.0.1:80')
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            with socket.socket(socket.AF_INET, kind) as stream:
                with self.assertRaises((ValueError, OSError)):
                    run.check_peer(stream, grant)

    def test_peer_mismatch_rejected_before_compilation_or_read(self):
        with pair() as (stream, peer, name):
            peer.sendall(b'unread')
            with launch(stream, name.replace('127.0.0.1', '127.0.0.2'), 'native', 'absent.crk') as child:
                out, err = child.communicate(timeout=60)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'endpoint not granted', err)
                self.assertEqual(out, b'')
            self.assertEqual(receive(stream, 6), b'unread')

    def test_host_effect_rejection(self):
        with pair() as (stream, peer, name):
            with launch(stream, name, 'interpreter', run.ROOT / 'tests/pass/time-wall-sleep.crk') as child:
                out, err = child.communicate(timeout=60)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'clock', err)
                self.assertEqual(out, b'')

    def test_session_timeout_terminates_guest(self):
        with pair() as (stream, peer, name):
            with launch(stream, name, 'interpreter', timeout=0.1) as child:
                _, err = child.communicate(timeout=60)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'timed out', err)
            # The passing process still owns its descriptor.
            peer.sendall(b'x')
            self.assertEqual(stream.recv(1), b'x')

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'requires Node and Clang')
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
                            out, err = child.communicate(timeout=60)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                        finally:
                            if child.poll() is None:
                                child.kill()


@contextmanager
def listening(host='127.0.0.1'):
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    with socket.socket(family) as server, socket.socket(family) as client:
        server.bind((host, 0))
        server.listen(2)
        client.settimeout(60)
        client.bind((host, 0))
        name = f'[{host}]' if family == socket.AF_INET6 else host
        yield server, client, f'{name}:{server.getsockname()[1]}', f'{name}:{client.getsockname()[1]}'


class InheritedListenerTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'checks POSIX descriptor duplication and listener fallback')
    def test_unavailable_listener_option_still_requires_accept_and_both_grants(self):
        actual = socket.socket.getsockopt

        def unsupported(stream, level, option, *args):
            if (level, option) == (socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
                raise OSError(errno.ENOPROTOOPT, 'unsupported option')
            return actual(stream, level, option, *args)

        with listening() as (server, client, local, peer), patch.object(socket.socket, 'getsockopt', unsupported):
            client.connect(server.getsockname())
            with self.assertRaisesRegex(ValueError, 'listening TCP socket'):
                run.check_listener(client)
            with self.assertRaises(PermissionError), run.granted_stream(
                    os.dup(server.fileno()), peer, local.replace('127.0.0.1', '127.0.0.2'), 1):
                self.fail('unexpected accept')
            with run.granted_stream(os.dup(server.fileno()), peer, local, 1) as stream:
                self.assertEqual(stream.getpeername(), client.getsockname())

    def test_wrong_local_grant_leaves_queued_connection_untouched(self):
        with listening() as (server, client, local, peer):
            client.connect(server.getsockname())
            client.sendall(b'unread')
            wrong = local.replace('127.0.0.1', '127.0.0.2')
            with launch(server, peer, 'native', 'absent.crk', accept_local=wrong) as child:
                _, err = child.communicate(timeout=60)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'endpoint not granted', err)
            server.settimeout(30)
            with server.accept()[0] as queued:
                self.assertEqual(receive(queued, 6), b'unread')

    def test_wrong_peer_closed_before_compilation_without_accepting_next(self):
        with listening() as (server, denied, local, _), socket.socket() as allowed:
            denied.connect(server.getsockname())
            allowed.settimeout(60)
            allowed.connect(server.getsockname())
            peer = f'127.0.0.1:{allowed.getsockname()[1]}'
            with launch(server, peer, 'native', 'absent.crk', accept_local=local) as child:
                out, err = child.communicate(timeout=60)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'endpoint not granted', err)
                self.assertEqual(out, b'')
            self.assertEqual(denied.recv(1), b'')
            server.settimeout(30)
            with server.accept()[0] as queued:
                self.assertEqual(queued.getpeername(), allowed.getsockname())

    def test_timeout_preserves_listener_mode_and_parent_can_still_accept(self):
        for blocking in (True, False):
            with self.subTest(blocking=blocking), listening() as (server, client, local, peer):
                server.setblocking(blocking)
                with launch(server, peer, 'native', 'absent.crk', timeout=0.05, accept_local=local) as child:
                    _, err = child.communicate(timeout=60)
                    self.assertNotEqual(child.returncode, 0)
                    self.assertIn(b'timed out', err)
                if os.name == 'posix':
                    self.assertEqual(os.get_blocking(server.fileno()), blocking)
                client.connect(server.getsockname())
                server.settimeout(30)
                with server.accept()[0] as queued:
                    self.assertEqual(queued.getpeername(), client.getsockname())

    def test_connected_socket_rejected_in_listener_mode(self):
        with pair() as (stream, peer, name):
            local = f'127.0.0.1:{stream.getsockname()[1]}'
            with launch(stream, name, 'native', 'absent.crk', accept_local=local) as child:
                _, err = child.communicate(timeout=60)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(b'listening TCP socket', err)

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'requires Node and Clang')
    def test_accept_one_checked_peer_before_live_duplex(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            for host in ('127.0.0.1', '::1'):
                with self.subTest(backend=backend, host=host), listening(host) as (server, client, local, peer):
                    with launch(server, peer, backend, accept_local=local) as child:
                        try:
                            client.connect(server.getsockname())
                            self.assertEqual(receive(client, 6), b'ready\n')
                            if os.name == 'posix':
                                self.assertTrue(os.get_blocking(server.fileno()))
                            client.sendall(b'\xff\x00OK')
                            self.assertEqual(receive(client, 4), b'\xff\x00OK')
                            client.shutdown(socket.SHUT_WR)
                            self.assertEqual(receive(client, 5), b'done\n')
                            self.assertEqual(client.recv(1), b'')
                            out, err = child.communicate(timeout=60)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                        finally:
                            if child.poll() is None:
                                child.kill()


def outbound_command(target, grant, backend='interpreter', source=run.HERE / 'reply.crk'):
    return [sys.executable, HOST, source, '--connect', target, '--peer', grant,
            '--backend', backend, '--timeout', '60']


class NetworkGuestTests(unittest.TestCase):
    source = run.ROOT / 'tests/fixtures/stream-net.crk'

    def test_network_helper_text_cannot_enable_runtime(self):
        from crank_lang.backends.c.backend import CBackend
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'ordinary.crk'
            source.write_text('fn main() { print("uni_net_take()") }\n')
            backend = CBackend(run.program(source, 'native'))
            backend.generate()
            self.assertNotIn('c_network_runtime.h', backend.runtime_headers)

    def test_explicit_grant_and_compatible_program_required_before_connect(self):
        with listening() as (server, _, local, other):
            typed = outbound_command(local, local, source=self.source)
            for args, message in (
                    (typed, b'explicit --network'),
                    ([*outbound_command(local, local), '--network'], b'requires a program using core:net'),
                    ([*outbound_command(local, other, source=self.source), '--network'], b'endpoint not granted')):
                with self.subTest(message=message):
                    result = subprocess.run(args, timeout=60, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.accept()

    @unittest.skipUnless(sys.platform == 'win32'
                         or (sys.platform == 'linux' and Path('/proc/self/fd').is_dir()),
                         'requires Linux or native Windows scratch file grants')
    def test_mixed_file_write_finishes_while_network_read_is_stalled(self):
        self.check_mixed_stream('parallel-mixed-io.crk')

    @unittest.skipUnless(sys.platform.startswith('linux') and Path('/proc/self/fd').is_dir(),
                         'scratch file grants require Linux')
    def test_duplex_transfer_and_file_write_finish_while_read_is_stalled(self):
        self.check_mixed_stream('parallel-duplex-io.crk', outgoing=b'hello')

    @unittest.skipUnless(os.name == 'posix', 'select on anonymous pipes requires POSIX')
    def test_duplex_read_yields_to_write_when_pool_startup_fails(self):
        from contextlib import ExitStack
        import select
        from crank_lang.backends.c.backend import CBackend

        runtime_text = CBackend.runtime_text

        def without_workers(backend, name):
            text = runtime_text(backend, name)
            if name == 'c_runtime.h':
                startup = 'if (!uni_pool.started) {'
                self.assertIn(startup, text)
                text = text.replace(startup, 'uni_pool.started = -1; ' + startup)
            return text

        source = run.ROOT / 'tests/support/parallel-duplex-steps.crk'
        with ExitStack() as stack:
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            pipes = run.NetworkPipes(stack)
            with patch.object(CBackend, 'runtime_text', without_workers):
                argv = run.command(source, 'native', folder, pipes.handles, parallel_io_threads=2)
            with subprocess.Popen(argv, cwd=folder, pass_fds=pipes.handles,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as guest:
                pipes.reader.close()
                pipes.writer.close()
                try:
                    # No input until the later spawn has sent its marker.
                    self.assertTrue(select.select([pipes.from_guest], [], [], 60)[0])
                    self.assertEqual(pipes.from_guest.read(5), b'hello')
                    pipes.into_guest.write(b'A')
                    out, err = guest.communicate(timeout=60)
                    self.assertEqual(guest.returncode, 0, err)
                    self.assertEqual(out.strip(), b'65')
                finally:
                    if guest.poll() is None:
                        guest.kill()

    def check_mixed_stream(self, filename, outgoing=b''):
        source = run.ROOT / 'tests/support' / filename
        with tempfile.TemporaryDirectory() as tmp, listening() as (server, _, target, _):
            args = [*outbound_command(target, target, 'native', source), '--network',
                    '--scratch-files', '--parallel-io', '--threads', '2']
            with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,
                                  env={**os.environ, 'TMPDIR': tmp, 'TEMP': tmp, 'TMP': tmp}) as host:
                try:
                    server.settimeout(60)
                    with server.accept()[0] as peer:
                        peer.settimeout(60)
                        if outgoing:
                            self.assertEqual(receive(peer, len(outgoing)), outgoing)
                        deadline = time.monotonic() + 60
                        written = b''
                        while time.monotonic() < deadline:
                            result = next(Path(tmp).glob('crank-stream-*/scratch/result'), None)
                            if result is not None:
                                written = result.read_bytes()
                                if written == b'ready':
                                    break
                            time.sleep(0.01)
                        self.assertEqual(written, b'ready')
                        peer.sendall(b'A')
                        peer.shutdown(socket.SHUT_WR)
                        out, err = host.communicate(timeout=60)
                        self.assertEqual((host.returncode, out.splitlines(), err), (0, [b'65'], b''))
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_denied_held_stream_never_reaches_guest(self):
        with pair() as (stream, peer, name):
            peer.sendall(b'unread')
            wrong = name.replace('127.0.0.1', '127.0.0.2')
            with launch(stream, wrong, 'interpreter', self.source, network=True) as host:
                out, err = host.communicate(timeout=60)
                self.assertEqual((host.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(receive(stream, 6), b'unread')

    def test_interpreter_and_native_transfer_over_dedicated_pipes(self):
        for backend in ('interpreter', 'native'):
            with self.subTest(backend=backend), listening() as (server, _, target, _):
                args = [*outbound_command(target, target, backend, self.source), '--network']
                with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as host:
                    try:
                        host.stdin.write(b'never forward stdin')
                        host.stdin.flush()
                        server.settimeout(60)
                        with server.accept()[0] as peer:
                            peer.settimeout(60)
                            self.assertEqual(receive(peer, 6), b'ready\n')
                            for data in (b'a', bytes(range(256)) * 4):
                                peer.sendall(data)
                                self.assertEqual(receive(peer, len(data)), data)
                            peer.shutdown(socket.SHUT_WR)
                            self.assertEqual(receive(peer, 5), b'done\n')
                            self.assertEqual(peer.recv(1), b'')
                        out, err = host.communicate(timeout=60)
                        self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    finally:
                        if host.poll() is None:
                            host.kill()

    def test_accepted_connection_session_timeout_releases_peer(self):
        with listening() as (server, client, local, peer):
            client.connect(server.getsockname())
            # The session starts before the program is compiled, which takes over a second on a busy machine.
            with launch(server, peer, 'interpreter', self.source, timeout=6, accept_local=local,
                        network=True) as host:
                self.assertEqual(receive(client, 6), b'ready\n')
                out, err = host.communicate(timeout=20)
                self.assertEqual((host.returncode, out), (1, b''))
                self.assertIn(b'timed out', err)
                self.assertEqual(client.recv(1), b'')


class RequestTests(unittest.TestCase):
    def test_receive_response_after_finishing_request(self):
        source = run.ROOT / 'tests/fixtures/stream-request.crk'
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), listening() as (server, _, target, _):
                args = [*outbound_command(target, target, backend, source), '--request-bytes', '7']
                with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    try:
                        server.settimeout(60)
                        with server.accept()[0] as peer:
                            peer.settimeout(60)
                            self.assertEqual(receive(peer, 7), b'request')
                            self.assertEqual(peer.recv(1), b'')
                            peer.sendall(b'\xff')
                            peer.sendall(b'\0\n')
                            # Keep our write side open until the guest has consumed the response.
                            out, err = child.communicate(timeout=60)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                    finally:
                        if child.poll() is None:
                            child.kill()

    def test_inherited_request_checks_grant_before_shutdown(self):
        source = run.ROOT / 'tests/fixtures/stream-request.crk'
        with pair() as (stream, peer, target):
            wrong = target.replace('127.0.0.1:', '127.0.0.2:')
            with launch(stream, wrong, 'interpreter', source, request_bytes=0) as denied:
                _, err = denied.communicate(timeout=60)
                self.assertEqual(denied.returncode, 1, err)
                self.assertIn(b'endpoint not granted', err)
            # Retain the parent copy. A denied zero-length request must not
            # half-close it, and an authorized request finishes even this copy.
            with launch(stream, target, 'interpreter', source, request_bytes=7) as child:
                try:
                    self.assertEqual(receive(peer, 7), b'request')
                    self.assertEqual(peer.recv(1), b'')
                    peer.sendall(b'\xff\0\n')
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out, err), (0, b'', b''))
                finally:
                    if child.poll() is None:
                        child.kill()

    def test_request_size_checked_before_connect(self):
        with listening() as (server, _, target, _):
            for size in ('-1', '18446744073709551616'):
                args = [*outbound_command(target, target), '--request-bytes', size]
                result = subprocess.run(args, timeout=60, capture_output=True)
                self.assertEqual(result.returncode, 2, result.stderr)
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.accept()

    def test_exact_length_and_errors_on_both_relays(self):
        relays = [run.threaded_relay]
        if os.name == 'posix':
            relays.append(run.relay)
        cases = ((0, b'', None), (0, b'x', 'exceeds'), (3, b'abcd', 'exceeds'),
                 (4, b'abc', 'shorter'), (4, b'abcd', None))
        for relay in relays:
            for size, data, error in cases:
                with self.subTest(relay=relay.__name__, size=size, data=data), pair() as (stream, peer, _):
                    program = f'import sys; sys.stdout.buffer.write({data!r})'
                    with subprocess.Popen([sys.executable, '-c', program], bufsize=0,
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guest:
                        if error:
                            with self.assertRaisesRegex(ValueError, error):
                                relay(stream, guest, 5, request_bytes=size)
                        else:
                            self.assertEqual(relay(stream, guest, 5, request_bytes=size), 0)
                    # No excess byte reaches the peer, even if it shared a pipe write.
                    self.assertEqual(receive(peer, len(data[:size])), data[:size])
                    if size <= len(data):
                        self.assertEqual(peer.recv(1), b'')

    def test_half_close_follows_final_short_send(self):
        stream = Mock()
        request = run.RequestBody(stream, run.CHUNK + 5)
        self.assertEqual(request.capacity(), run.CHUNK)
        request.sent(run.CHUNK - 2)
        self.assertEqual(request.capacity(), 7)
        request.sent(6)
        stream.shutdown.assert_not_called()
        request.sent(1)
        stream.shutdown.assert_called_once_with(socket.SHUT_WR)

    def test_relays_send_only_unsent_suffixes_before_half_close(self):
        relays = [run.threaded_relay]
        if os.name == 'posix':
            relays.append(run.relay)
        data = b'\x00\r\n\xff'
        program = f'import sys; sys.stdout.buffer.write({data!r})'
        for relay in relays:
            with self.subTest(relay=relay.__name__), pair() as (stream, peer, _):
                socket_calls = Mock(wraps=stream)
                socket_calls.send.side_effect = lambda chunk, *flags: stream.send(chunk[:1], *flags)
                with subprocess.Popen([sys.executable, '-c', program], bufsize=0,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guest:
                    self.assertEqual(relay(socket_calls, guest, 5, request_bytes=len(data)), 0)
                self.assertEqual(receive(peer, len(data)), data)
                self.assertEqual(peer.recv(1), b'')
                self.assertEqual([bytes(call.args[0]) for call in socket_calls.send.call_args_list],
                                 [data[0:], data[1:], data[2:], data[3:]])
                socket_calls.shutdown.assert_called_once_with(socket.SHUT_WR)

    def test_late_send_keeps_transferred_byte_without_finishing_request(self):
        relays = [run.threaded_relay]
        if os.name == 'posix':
            relays.append(run.relay)
        for relay in relays:
            with self.subTest(relay=relay.__name__), pair() as (stream, peer, _):
                socket_calls = Mock(wraps=stream)
                clock = [0]

                def late_send(chunk, *flags):
                    count = stream.send(chunk, *flags)
                    clock[0] = 2
                    return count

                socket_calls.send.side_effect = late_send
                program = 'import sys; sys.stdout.buffer.write(b"x")'
                with subprocess.Popen([sys.executable, '-c', program], bufsize=0,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guest:
                    with patch.object(run, 'time', Mock(monotonic=lambda: clock[0])):
                        with self.assertRaisesRegex(TimeoutError, 'idle stream'):
                            relay(socket_calls, guest, 10, idle_timeout=1, request_bytes=1)
                self.assertEqual(receive(peer, 1), b'x')
                socket_calls.send.assert_called_once()
                socket_calls.shutdown.assert_not_called()


class ThreadedRelayTests(unittest.TestCase):
    def test_binary_half_close_and_guest_status(self):
        # Exercise the Windows pipe relay on every host, including Linux CI.
        program = ('import sys; data = sys.stdin.buffer.read(); '
                   'sys.stdout.buffer.write(data + b"!"); sys.exit(7)')
        with pair() as (stream, peer, _):
            data = bytes(range(256)) * 8
            peer.sendall(data)
            peer.shutdown(socket.SHUT_WR)
            with subprocess.Popen([sys.executable, '-c', program], bufsize=0,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guest:
                self.assertEqual(run.threaded_relay(stream, guest, 10, 5), 7)
            self.assertEqual(receive(peer, len(data) + 1), data + b'!')

    def test_deadlines_release_blocked_pumps(self):
        for timeout, idle, message in ((0.15, None, 'stream session'), (10, 0.15, 'idle stream')):
            with self.subTest(message=message), pair() as (stream, peer, _):
                peer.sendall(b'x' * 32768)
                with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'],
                                      bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as guest:
                    with self.assertRaisesRegex(TimeoutError, message):
                        run.threaded_relay(stream, guest, timeout, idle)
                    self.assertNotEqual(guest.wait(timeout=60), 0)

    def test_deadline_after_guest_pipe_read_prevents_tcp_send(self):
        clock = [0]
        child, stream = Mock(), Mock()
        child.poll.return_value = None

        def late_read(size):
            clock[0] = 2
            return b'late'

        child.stdout.read.side_effect = late_read
        stream.recv.return_value = b''
        with patch.object(run, 'time', Mock(monotonic=lambda: clock[0])):
            with self.assertRaisesRegex(TimeoutError, 'stream session'):
                run.threaded_relay(stream, child, timeout=1)
        child.stdout.read.assert_called_once_with(run.CHUNK)
        stream.send.assert_not_called()
        child.kill.assert_called_once_with()

    @unittest.skipUnless(os.name == 'nt', 'Windows-specific CLI restriction')
    def test_windows_refuses_inherited_descriptors(self):
        for flags in ([], ['--accept-local', '127.0.0.1:8000']):
            result = subprocess.run([sys.executable, HOST, 'absent.crk', '--fd', '3',
                                     '--peer', '127.0.0.1:8080', *flags], timeout=60, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b'Windows requires --shared-socket', result.stderr)


class OutboundStreamTests(unittest.TestCase):
    def test_denial_precedes_socket_creation(self):
        target = run.endpoint('127.0.0.1:8080')
        for grant in ('127.0.0.1:8081', '127.0.0.2:8080', '[::1]:8080'):
            with self.subTest(grant=grant), patch.object(socket, 'socket') as create:
                with self.assertRaises(PermissionError), run.outbound_stream(target, run.peer_grant(grant), 1):
                    self.fail('unexpected connection')
                create.assert_not_called()

    def test_timeout_closes_socket_without_retry_or_lookup(self):
        target = run.endpoint('[::1]:8080')
        with (socket.socket(socket.AF_INET6) as stream,
              patch.object(socket.socket, 'connect', side_effect=TimeoutError) as connect,
              patch.object(socket, 'getaddrinfo', side_effect=AssertionError),
              patch.object(socket, 'socket', return_value=stream) as create):
            with self.assertRaises(TimeoutError), run.outbound_stream(target, run.peer_grant('[::1]:8080'), 0.125):
                self.fail('unexpected connection')
            create.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            connect.assert_called_once_with(('::1', 8080))
            self.assertEqual(stream.gettimeout(), 0.125)
            self.assertEqual(stream.fileno(), -1)

    def test_refused_connection_without_fallback(self):
        target = '127.0.0.1:8080'
        with patch.object(socket.socket, 'connect', side_effect=ConnectionRefusedError) as connect:
            with self.assertRaises(ConnectionRefusedError), run.outbound_stream(
                    run.endpoint(target), run.peer_grant(target), 3):
                self.fail('unexpected connection')
            connect.assert_called_once_with(('127.0.0.1', 8080))

    def test_non_listening_port_never_hands_off_a_stream(self):
        # Keep the port reserved without listening, so it cannot be claimed
        # by a different test in between address selection and connect.
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            target = f'127.0.0.1:{reserved.getsockname()[1]}'
            # Darwin can drop the SYN while the bound port is reserved.
            errors = (ConnectionRefusedError, TimeoutError) if sys.platform == 'darwin' else ConnectionRefusedError
            with self.assertRaises(errors), run.outbound_stream(
                    run.endpoint(target), run.peer_grant(target), 3):
                self.fail('unexpected connection')

    def test_changed_peer_after_connect_prevents_handoff(self):
        with listening() as (server, _, local, _):
            with (patch.object(socket.socket, 'getpeername', return_value=('127.0.0.2', server.getsockname()[1])),
                  self.assertRaises(PermissionError),
                  run.outbound_stream(run.endpoint(local), run.peer_grant(local), 3)):
                self.fail('unexpected guest handoff')
            server.settimeout(30)
            with server.accept()[0] as remote:
                remote.settimeout(30)
                self.assertEqual(remote.recv(1), b'')

    def test_invalid_cli_or_program_does_not_connect(self):
        with listening() as (server, _, local, other):
            valid = outbound_command(local, local)
            for args, message in (
                    (outbound_command(local, other, source='absent.crk'), b'endpoint not granted'),
                    (valid + ['--fd', '3'], b'not allowed'),
                    (valid + ['--accept-local', local], b'requires --fd'),
                    (outbound_command(local, local, source=run.ROOT / 'tests/pass/time-wall-sleep.crk'), b'clock')):
                with self.subTest(message=message):
                    result = subprocess.run(args, timeout=60, capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
            server.setblocking(False)
            with self.assertRaises(BlockingIOError):
                server.accept()

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'requires Node and Clang')
    def test_outbound_duplex_and_half_close(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            for host in ('127.0.0.1', '::1'):
                with self.subTest(backend=backend, host=host), listening(host) as (server, _, target, _):
                    grant = target.replace('[::1]', '[0:0:0:0:0:0:0:1]')
                    args = outbound_command(target, grant, backend)
                    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                        try:
                            server.settimeout(60)
                            with server.accept()[0] as peer:
                                peer.settimeout(60)
                                self.assertEqual(receive(peer, 6), b'ready\n')
                                for data in (b'a', b'\x00\xffz', bytes(range(256)) * 300):
                                    peer.sendall(data)
                                    self.assertEqual(receive(peer, len(data)), data)
                                peer.shutdown(socket.SHUT_WR)
                                self.assertEqual(receive(peer, 5), b'done\n')
                                self.assertEqual(peer.recv(1), b'')
                            out, err = child.communicate(timeout=60)
                            self.assertEqual((child.returncode, out, err), (0, b'', b''))
                        finally:
                            if child.poll() is None:
                                child.kill()


@unittest.skipUnless(os.name == 'posix', 'requires POSIX descriptor passing')
class StreamCommandTests(unittest.TestCase):
    def test_usage_and_grant_errors_do_not_start_a_session(self):
        for args, code, message in (
                (['--help'], 0, b'usage: crank-stream'),
                (['absent.crk', '--fd', '3'], 2, b'--peer'),
                (['absent.crk', '--shared-socket', 'blocking', '--peer', '127.0.0.1:42'], 2, b'requires Windows'),
                (['absent.crk', '--fd', str(2**32 + 3), '--peer', '127.0.0.1:42'], 2, b'fd between'),
                (['absent.crk', '--connect', '127.0.0.1:42', '--peer', '127.0.0.1:43'], 1,
                 b'endpoint not granted')):
            with self.subTest(args=args):
                result = subprocess.run([HOST, *args], capture_output=True, timeout=60)
                self.assertEqual(result.returncode, code)
                self.assertIn(message, result.stderr if code else result.stdout)
                self.assertEqual(result.stdout if code else result.stderr, b'')
                self.assertNotIn(b'Traceback', result.stderr)

    def test_idle_limit_must_be_positive_finite_and_bounded(self):
        for limit in ('0', '-1', 'nan', 'inf', '86401'):
            with self.subTest(limit=limit):
                result = subprocess.run([HOST, 'absent.crk', '--fd', '3', '--peer', '127.0.0.1:42',
                                         '--idle-timeout', limit], capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 2)
                self.assertIn(b'idle timeout', result.stderr)

    def test_idle_peer_releases_guest_and_session(self):
        with tempfile.TemporaryDirectory() as tmp, pair() as (stream, peer, name):
            fd = stream.fileno()
            cmd = [HOST, run.HERE / 'reply.crk', '--fd', str(fd), '--peer', name, '--idle-timeout', '0.2']
            with subprocess.Popen(cmd, pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={**os.environ, 'TMPDIR': tmp}) as child:
                stream.close()
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'idle stream timed out', err)
                # The idle budget includes interpreter startup.
                self.assertTrue(b'ready\n'.startswith(receive(peer, 6)))
                self.assertEqual(peer.recv(1), b'')
                self.assertFalse(list(Path(tmp).glob('crank-stream-*')))

    def test_network_activity_refreshes_only_idle_budget(self):
        # The guest writes at t=1, the socket sends at t=2 and receives at
        # t=4. Both transfers are needed to stay alive until the t=6 cap.
        child, stream = Mock(), Mock()
        child.stdout.fileno.return_value = 10
        child.stdin.fileno.return_value = 11
        child.stdout.closed = child.stdin.closed = False
        stream.send.return_value = 1
        stream.recv.return_value = b'x'
        clock = [0]

        def poll(ms):
            clock[0] += 1
            return {1: [(10, run.select.POLLIN)], 2: [(12, run.select.POLLOUT)],
                    4: [(12, run.select.POLLIN)]}.get(clock[0], [])

        with patch.object(run.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(run.select, 'poll') as polling, patch.object(os, 'set_blocking'), \
                patch.object(os, 'read', return_value=b'a'):
            polling.return_value.poll.side_effect = poll
            with self.assertRaisesRegex(TimeoutError, 'stream session timed out'):
                run.relay(stream, child, timeout=6, idle_timeout=3)
            self.assertEqual(clock[0], 6)
            stream.send.assert_called_once_with(b'a', socket.MSG_DONTWAIT)
            stream.recv.assert_called_once_with(run.CHUNK, socket.MSG_DONTWAIT)

    def test_late_poll_cannot_restart_idle_clock(self):
        child, stream = Mock(), Mock()
        child.stdout.fileno.return_value = 10
        child.stdin.fileno.return_value = 11
        child.stdout.closed = child.stdin.closed = False
        clock = [0]

        def late_poll(ms):
            clock[0] = 2
            return [(12, run.select.POLLIN)]

        with patch.object(run, 'time', Mock(monotonic=lambda: clock[0])), \
                patch.object(run.select, 'poll') as polling, patch.object(os, 'set_blocking'):
            polling.return_value.poll.side_effect = late_poll
            with self.assertRaisesRegex(TimeoutError, 'idle stream timed out'):
                run.relay(stream, child, timeout=30, idle_timeout=0.25)
            polling.return_value.poll.assert_called_once_with(250)
            stream.recv.assert_not_called()

    def test_termination_releases_guest_and_session(self):
        with tempfile.TemporaryDirectory() as tmp, pair() as (stream, peer, name):
            fd = stream.fileno()
            cmd = [HOST, run.HERE / 'reply.crk', '--fd', str(fd), '--peer', name]
            with subprocess.Popen(cmd, pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={**os.environ, 'TMPDIR': tmp}) as child:
                stream.close()
                try:
                    self.assertEqual(receive(peer, 6), b'ready\n')
                    self.assertTrue(list(Path(tmp).glob('crank-stream-*')))
                    child.terminate()
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out, err), (143, b'', b''))
                    self.assertEqual(peer.recv(1), b'')
                    self.assertFalse(list(Path(tmp).glob('crank-stream-*')))
                finally:
                    if child.poll() is None:
                        child.kill()

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'requires Node and Clang')
    def test_relocated_source_package_without_developer_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / 'Crank checkout'
            package.mkdir()
            shutil.copy2(HOST, package)
            for part in ('crank_lang', 'base', 'core', 'runtime', 'tools/connected_stream'):
                shutil.copytree(run.ROOT / part, package / part, ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copy2(run.ROOT / 'tests/exit/direct-error-status.crk', Path(tmp) / 'app.crk')
            env = os.environ.copy()
            env.pop('PYTHONPATH', None)
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend), pair() as (stream, peer, name):
                    fd = stream.fileno()
                    cmd = [package / HOST.name, 'app.crk', '--fd', str(fd), '--peer', name, '--backend', backend]
                    result = subprocess.run(cmd, pass_fds=(fd,), cwd=tmp, env=env, capture_output=True, timeout=30)
                    stream.close()
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (7, b'', b''))
                    self.assertEqual(peer.recv(1), b'')
