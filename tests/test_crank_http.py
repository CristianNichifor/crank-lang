"""Exercise a persistent connection on each engine and native listener handoff."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "applications" / "crank_http"
HEALTH = b"GET /health HTTP/1.1\r\nHost: local\r\n\r\n"


def post(body):
    return b"POST /sum HTTP/1.1\r\nHost: local\r\nContent-Length: %d\r\n\r\n" % len(body) + body


@contextmanager
def session():
    with socket.socket() as listener, socket.socket() as peer:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        peer.settimeout(60)
        peer.connect(listener.getsockname())
        fd = listener.fileno()
        args = [sys.executable, ROOT / "crank-stream", HERE / "main.crk",
                "--network", "--backend", "native", "--timeout", "60",
                "--fd", str(fd), "--accept-local", "%s:%s" % listener.getsockname(),
                "--peer", "%s:%s" % peer.getsockname()]
        with subprocess.Popen(args, pass_fds=(fd,)) as guest:
            try:
                with peer.makefile("rb") as stream:
                    yield peer, stream
                    if stream.read(1):
                        raise AssertionError("extra data after last response")
                if guest.wait(60):
                    raise AssertionError(f"guest exited with {guest.returncode}")
            finally:
                if guest.poll() is None:
                    guest.terminate()


class Loopback(unittest.TestCase):
    def reply(self, stream, status, expected, close=False):
        self.assertTrue(stream.readline().startswith(f"HTTP/1.1 {status} ".encode()))
        self.assertEqual(stream.readline(), b"Content-Type: application/json\r\n")
        length = stream.readline()
        self.assertTrue(length.startswith(b"Content-Length: "))
        if close:
            self.assertEqual(stream.readline(), b"Connection: close\r\n")
        self.assertEqual(stream.readline(), b"\r\n")
        self.assertEqual(json.loads(stream.read(int(length.split(b":")[1]))), expected)

    def test_connected_session_on_each_engine(self):
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(60)
                endpoint = "%s:%s" % listener.getsockname()
                command = [sys.executable, ROOT / "crank-stream", HERE / "main.crk",
                           "--network", "--backend", backend, "--timeout", "60",
                           "--connect", endpoint, "--peer", endpoint]
                with subprocess.Popen(command) as guest:
                    try:
                        with listener.accept()[0] as peer, peer.makefile("rb") as stream:
                            peer.settimeout(60)
                            peer.sendall(post(b"[2147483647,1]") + post(b"[1,]")
                                         + HEALTH[:-2] + b"Connection: close\r\n\r\n")
                            self.reply(stream, 200, {"sum": 2147483648})
                            self.reply(stream, 400, {"error": "expected i32 array"})
                            self.reply(stream, 200, {"status": "ok"}, close=True)
                            self.assertEqual(stream.read(1), b"")
                        self.assertEqual(guest.wait(60), 0)
                    finally:
                        if guest.poll() is None:
                            guest.terminate()

    @unittest.skipUnless(os.name == "posix", "uses the POSIX inherited listener grant")
    def test_fragment_pipeline_and_close(self):
        with session() as (peer, stream):
            peer.sendall(HEALTH)
            self.reply(stream, 200, {"status": "ok"})
            message = post(b"[4,-1,2]")
            peer.sendall(message[:-3])
            time.sleep(.02)
            peer.sendall(message[-3:] + post(b"[1,]") + post(b"[]" + b" " * 4094)
                         + HEALTH.replace(b"/health", b"/missing")
                         + HEALTH[:-2] + b"Connection: close\r\n\r\n" + HEALTH)
            self.reply(stream, 200, {"sum": 5})
            self.reply(stream, 400, {"error": "expected i32 array"})
            self.reply(stream, 200, {"sum": 0})
            self.reply(stream, 404, {"error": "not found"})
            self.reply(stream, 200, {"status": "ok"}, close=True)

    @unittest.skipUnless(os.name == "posix", "uses the POSIX inherited listener grant")
    def test_oversized_header_closes_before_next_request(self):
        with session() as (peer, stream):
            peer.sendall(HEALTH[:-2] + b"X: " + b"a" * 4096 + b"\r\n\r\n" + HEALTH)
            self.reply(stream, 400, {"error": "invalid request"}, close=True)

    @unittest.skipUnless(os.name == "posix", "uses the POSIX inherited listener grant")
    def test_exact_head_limit_and_partial_next_head(self):
        prefix = HEALTH[:-2] + b"X: "
        exact = prefix + b"a" * (4096 - len(prefix) - 4) + b"\r\n\r\n"
        with session() as (peer, stream):
            peer.sendall(exact + HEALTH[:-1])
            peer.shutdown(socket.SHUT_WR)
            self.reply(stream, 200, {"status": "ok"})
            self.reply(stream, 400, {"error": "invalid request"}, close=True)

    @unittest.skipUnless(os.name == "posix", "uses the POSIX inherited listener grant")
    def test_head_upgrade_and_http_1_0(self):
        with session() as (peer, stream):
            peer.sendall(HEALTH.replace(b"GET", b"HEAD") + HEALTH[:-2] + b"Connection: Upgrade\r\nUpgrade: h2c\r\n\r\n"
                         + b"GET /health HTTP/1.0\r\nConnection: keep-alive\r\n\r\n" + HEALTH)
            self.assertEqual([stream.readline() for _ in range(4)],
                             [b"HTTP/1.1 404 Not Found\r\n", b"Content-Type: application/json\r\n", b"Content-Length: 21\r\n", b"\r\n"])
            self.reply(stream, 200, {"status": "ok"})
            self.reply(stream, 200, {"status": "ok"}, close=True)

    @unittest.skipUnless(os.name == "posix", "uses the POSIX inherited listener grant")
    def test_clean_eof(self):
        with session() as (peer, stream):
            peer.sendall(HEALTH)
            self.reply(stream, 200, {"status": "ok"})
            peer.shutdown(socket.SHUT_WR)


if __name__ == "__main__":
    unittest.main()
