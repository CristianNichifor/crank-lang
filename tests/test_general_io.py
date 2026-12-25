"""A socket rendezvous that requires parking arbitrary nested user frames."""
from contextlib import ExitStack
from pathlib import Path
import os
import select
import subprocess
import tempfile
import shutil
import sys
import unittest

from test_connected_stream import pair, receive, run
from test_net_grants import launch_grants
from test_wasm_worker_network import BACKENDS

SOURCE = Path(__file__).parent / 'fixtures' / 'general-io.crk'


@unittest.skipUnless(sys.platform in ('linux', 'darwin', 'win32'), 'requires independent TCP grants')
class GeneralIOTests(unittest.TestCase):
    def exercise(self, backend, mode):
        options = ('--clock', '--threads', '2', '--parallel-io') if backend == 'native' else (
            '--clock', '--workers', '2')
        with ExitStack() as stack:
            grants = [stack.enter_context(pair()) for _ in range(3)]
            first, second, third = [peer for _, peer, _ in grants]
            first.sendall(b'a')
            third.sendall(mode)
            with launch_grants(grants[0], grants[1:], backend=backend, source=SOURCE, options=options) as host:
                try:
                    for stream, _, _ in grants:
                        stream.close()
                    # Both early reads stall until the last task reaches its loop.
                    # Starving that task must never appear to pass via a timeout.
                    marker = receive(third, 1)
                    if marker == b'!':
                        self.assertEqual(receive(first, 1), b'S')
                        third.sendall(b'0')
                        self.assertEqual(receive(third, 1), b'!')
                        first.sendall(b'b')
                        self.assertEqual(receive(first, 1), b'A')
                        second.sendall(mode)
                        self.assertEqual(receive(second, 1), b'B')
                        third.sendall(b'1')
                        if mode != b's':
                            # Completion propagates the first error only after the
                            # other tasks join and the deferred cleanup runs.
                            self.assertEqual(receive(third, 1), b'R')
                        first.sendall(b'c')
                    out, err = host.communicate(timeout=60)
                    self.assertEqual((host.returncode, out, err), (0, b'', b''))
                    self.assertEqual(marker, b'!')
                    self.assertEqual(receive(first, 2), b'Z')
                    for peer in (second, third):
                        self.assertEqual(peer.recv(1), b'')
                except OSError as error:
                    _, err = host.communicate(timeout=60)
                    self.fail(f"{error}, exit {host.returncode}, stderr {err!r}")
                finally:
                    if host.poll() is None:
                        host.kill()

    def test_native_three_user_tasks_share_two_slots(self):
        for mode in (b's', b'c', b't'):
            with self.subTest(mode=mode):
                self.exercise('native', mode)

    @unittest.skipUnless(shutil.which('node'), 'requires Node workers')
    def test_node_user_tasks_preserve_partial_transfers(self):
        for backend in BACKENDS:
            for mode in (b's', b'c', b't'):
                with self.subTest(backend=backend, mode=mode):
                    self.exercise(backend, mode)

    @unittest.skipUnless(os.name == 'posix', 'requires POSIX network pipe inheritance')
    def test_split_user_calls_make_progress_without_pool_workers(self):
        from crank_lang.backends.c.native_build import host_target

        with ExitStack() as stack:
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            pipes = run.NetworkPipes(stack)
            source = SOURCE.with_name('general-duplex.crk')
            run.command(source, 'native', folder, pipes.handles, parallel_io_threads=2)
            # Force only the pool's documented startup refusal state. Keep the
            # guest code, scheduler and real network pipe descriptors intact.
            module = folder / 'module.c'
            code = module.read_text()
            startup = 'if (!uni_pool.started) {'
            self.assertEqual(code.count(startup), 1)
            module.write_text(code.replace(startup, 'uni_pool.started = -1; ' + startup))
            target = host_target()
            exe = folder / target.program_name
            subprocess.run(['clang', '-std=c11', '-O2', *target.thread_options(2),
                            module, '-o', exe, *target.link_options(), *target.math_library()],
                           check=True, timeout=90)
            with subprocess.Popen([exe], cwd=folder, pass_fds=pipes.handles,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as guest:
                pipes.reader.close()
                pipes.writer.close()
                try:
                    for _ in range(2):
                        self.assertTrue(select.select([pipes.from_guest], [], [], 60)[0])
                        self.assertEqual(pipes.from_guest.read(1), b'!')
                    pipes.into_guest.write(b'AB')
                    out, err = guest.communicate(timeout=60)
                    self.assertEqual((guest.returncode, out, err), (0, b'66\n', b''))
                    self.assertEqual(pipes.from_guest.read(), b'')
                finally:
                    if guest.poll() is None:
                        guest.kill()
