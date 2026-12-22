"""A native Crank guest serves complete HTTP conversations over loopback."""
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
        peer.settimeout(45)
        peer.connect(listener.getsockname())
        fd = listener.fileno()
        args = [sys.executable, ROOT / "crank-stream", HERE / "main.crk",
                "--network", "--backend", "native", "--timeout", "45",
                "--fd", str(fd), "--accept-local", "%s:%s" % listener.getsockname(),
                "--peer", "%s:%s" % peer.getsockname()]
        with subprocess.Popen(args, pass_fds=(fd,)) as guest:
            try:
                with peer.makefile("rb") as stream:
                    yield peer, stream
                    if stream.read(1):
                        raise AssertionError("extra data after last response")
                if guest.wait(10):
                    raise AssertionError(f"guest exited with {guest.returncode}")
            finally:
                if guest.poll() is None:
                    guest.terminate()


@unittest.skipUnless(os.name == "posix", "uses the POSIX inherited listener grant")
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

    def test_oversized_header_closes_before_next_request(self):
        with session() as (peer, stream):
            peer.sendall(HEALTH[:-2] + b"X: " + b"a" * 4096 + b"\r\n\r\n" + HEALTH)
            self.reply(stream, 400, {"error": "invalid request"}, close=True)

    def test_clean_eof(self):
        with session() as (peer, stream):
            peer.sendall(HEALTH)
            self.reply(stream, 200, {"status": "ok"})
            peer.shutdown(socket.SHUT_WR)


if __name__ == "__main__":
    unittest.main()
