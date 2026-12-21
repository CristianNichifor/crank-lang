"""One WASI guest request, one exact grant, and no contact before matching."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_net_endpoints import bound, exchange, guest
from tools.wasi_socket.run import main


ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ("clang", "direct")


class GuestGrantTests(unittest.TestCase):
    def test_bad_launch_arguments_rejected_before_loading_module(self):
        for args in [
            ["--guest-listen", "[::1]:4000"],
            ["--guest-listen", "0.0.0.0:4000"],
            ["--guest-dial", "--connect"],
            ["--guest-dial", "--guest-listen", "127.0.0.1:4000"],
            *[["--guest-dial", "--timeout", s] for s in ("0", "nan", "inf", "86401")],
        ]:
            with self.subTest(args=args), redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit) as exc:
                main([__file__, "--peer", "127.0.0.1:3000", *args])
            self.assertEqual(exc.exception.code, 2, err.getvalue())
            self.assertNotIn("Wasmtime", err.getvalue())


@unittest.skipUnless(find_spec("wasmtime"), "requires Python Wasmtime")
class WasiGuestEndpoints(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))

    def build(self, backend, peer, local=None, *, source=None):
        path = self.folder / "main.crk"
        output = self.folder / backend
        if source is None:
            guest(path, peer, local)
        else:
            path.write_text(source, encoding="utf-8")
        process = subprocess.run([sys.executable, ROOT / "crank", "build", path, "--target", "wasm",
                                  "--wasi", "--wasi-requests", "--wasm-backend", backend, "-o", output],
                                 capture_output=True, timeout=90)
        self.assertEqual(process.returncode, 0, process.stderr)
        return str(output / "module.wasm")

    def test_dial_and_denial_before_contact(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                server, peer = bound(self.stack)
                other, wrong = bound(self.stack)
                server.listen(1)
                other.listen(1)
                module = self.build(backend, peer)
                args = [sys.executable, "-m", "tools.wasi_socket.run", module]
                for denied in (["--guest-dial", "--peer", wrong], ["--guest-listen", wrong, "--peer", peer]):
                    denial = subprocess.run([*args, *denied], cwd=ROOT, capture_output=True, timeout=30)
                    self.assertEqual(denial.returncode, 31, denial.stderr)
                for listener in (server, other):
                    listener.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        listener.accept()
                server.settimeout(15)

                # A preconnected grant uses descriptor 3. No control bytes may
                # leak there when running a descriptor 4 request module.
                conflict = subprocess.run([*args, "--connect", "--peer", peer], cwd=ROOT,
                                          capture_output=True, timeout=30)
                self.assertEqual(conflict.returncode, 31, conflict.stderr)
                with server.accept()[0] as stream:
                    stream.settimeout(15)
                    self.assertEqual(stream.recv(1), b"")

                def echo():
                    with server.accept()[0] as stream:
                        return exchange(stream)

                with ThreadPoolExecutor(1) as pool:
                    response = pool.submit(echo)
                    ok = subprocess.run([*args, "--guest-dial", "--peer", peer], cwd=ROOT, capture_output=True, timeout=30)
                    self.assertEqual(ok.returncode, 0, ok.stderr)
                    self.assertEqual(response.result(), b"\0\xff\r\n")

    def test_dial_then_stalled_read_can_resume_after_the_deadline(self):
        template = (ROOT / "tests/fixtures/stream-net-wait.crk").read_text(encoding="utf-8")
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                server, peer = bound(self.stack)
                server.listen(1)
                source = template.replace('import "core:net"', 'import "core:net"\nimport "core:net_address"')
                source = source.replace(
                    "    mut conn = net.take(move system) catch return 1",
                    f'    let peer = net_address.parse_endpoint("{peer}") catch return 1\n'
                    "    mut conn = net.dial(move system, peer) catch return 1",
                )
                module = self.build(backend, peer, source=source)

                def stall_and_resume():
                    with server.accept()[0] as stream:
                        stream.settimeout(10)
                        with stream.makefile("rb") as reply:
                            stream.sendall(b"!ab")
                            prefix = reply.read(2)
                            stream.sendall(b"cd")
                            stream.shutdown(socket.SHUT_WR)
                            return prefix, reply.read()

                with ThreadPoolExecutor(1) as pool:
                    response = pool.submit(stall_and_resume)
                    self.assertEqual(main([module, "--guest-dial", "--peer", peer]), 0)
                    self.assertEqual(response.result(), (b"ab", b"abcd"))

    def test_accept_once_on_exact_listener(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                reserve, local = bound(self.stack)
                address = reserve.getsockname()
                client, peer = bound(self.stack)
                module = self.build(backend, peer, local)
                bind, listen = socket.socket.bind, socket.socket.listen
                replies = []

                def connect():
                    client.connect(address)
                    return exchange(client)

                def release_and_bind(server, target):
                    self.assertEqual(target, address)
                    reserve.close()
                    bind(server, target)

                def started(server, backlog):
                    listen(server, backlog)
                    replies.append(pool.submit(connect))

                # Avoid racing the host for the reserved port or connecting before listen.
                with ThreadPoolExecutor(1) as pool, patch.object(socket.socket, "bind", release_and_bind), \
                        patch.object(socket.socket, "listen", started):
                    self.assertEqual(main([module, "--peer", peer, "--guest-listen", local]), 0)
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0].result(), b"\0\xff\r\n")
