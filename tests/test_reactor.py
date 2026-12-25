"""Keep the Crank ABI and Linux transport testable without PostgreSQL or Go."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications" / "reactor"


class ReactorTests(unittest.TestCase):
    def test_worker(self):
        subprocess.run([sys.executable, ROOT / "crank.py", "test", APP / "worker.crk",
                        "--backend", "all"], cwd=ROOT, timeout=180, check=True)


HOST = "127.0.0.1"
REQUEST = b"GET / HTTP/1.1\r\nHost: local\r\n\r\n"


def reply(stream, expected=200):
    status = stream.readline()
    assert status.startswith(f"HTTP/1.1 {expected} ".encode()), status
    length = None
    while (line := stream.readline()) != b"\r\n":
        assert line, "incomplete headers"
        if line.startswith(b"Content-Length: "):
            length = int(line.split(b":")[1])
    assert length is not None
    data = stream.read(length)
    assert len(data) == length
    return data


@unittest.skipUnless(sys.platform == "linux" and shutil.which("cc"), "Linux epoll and cc")
class Transport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        server = Path(tmp.name) / "server"
        subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-pthread", "-Wall", "-Wextra",
                        "-Werror", str(APP / "server.c"), str(APP / "transport" / "stub.c"),
                        "-o", str(server)], check=True)
        for _ in range(5):
            with socket.socket() as a, socket.socket() as b:
                a.bind((HOST, 0))
                b.bind((HOST, 0))
                cls.port, cls.extra = a.getsockname()[1], b.getsockname()[1]
            cls.server = subprocess.Popen([server], env=dict(os.environ, HOST=HOST, PORT=str(cls.port),
                                          EXTRA_PORT=str(cls.extra), WORKERS="4", MAX_INFLIGHT="64"))
            until = time.monotonic() + 30
            # It ends at once if another test took one of the ports in between.
            while cls.server.poll() is None:
                try:
                    cls.connect().close()
                except ConnectionRefusedError:
                    if time.monotonic() > until:
                        cls.server.kill()
                        cls.server.wait()
                        raise TimeoutError("reactor startup")
                    time.sleep(0.02)
                else:
                    cls.addClassCleanup(cls.shutdown)
                    return
        raise RuntimeError(f"reactor exited with {cls.server.returncode}")

    @classmethod
    def shutdown(cls):
        cls.server.terminate()
        try:
            code = cls.server.wait(30)
            if code:
                raise RuntimeError(f"server exited with {code}")
        finally:
            if cls.server.poll() is None:
                cls.server.kill()
                cls.server.wait()

    @classmethod
    def connect(cls, port=None):
        return socket.create_connection((HOST, port or cls.port), timeout=30)

    def test_fragmented_body_pipeline_and_close(self):
        message = b"POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 6\r\n\r\n"
        with self.connect(self.extra) as sock, sock.makefile("rb") as stream:
            for part in (message[:-2], message[-2:], b"A\x00"):
                sock.sendall(part)
                time.sleep(.01)
            sock.sendall(b"BCDE" + message + b"second" +
                         b"GET / HTTP/1.1\r\nHost: local\r\nConnection: keep-alive, Close\r\n\r\n" + REQUEST)
            self.assertEqual(reply(stream), b"A\x00BCDE")
            self.assertEqual(reply(stream), b"second")
            self.assertEqual(reply(stream), b"")
            self.assertEqual(stream.read(1), b"")

    def test_reject_ambiguous_frames(self):
        for bad in (b"Content-Length: 0\r\ncontent-length: 0", b"Content-Length: +1",
                    b"Content-Length: 16385", b"Content-Length : 3", b"Transfer-Encoding: chunked",
                    b"X: x\r\n Content-Length: 2", b"Host: duplicate", b"X: \x00"):
            with self.subTest(header=bad), self.connect() as sock, sock.makefile("rb") as stream:
                sock.sendall(REQUEST[:-2] + bad + b"\r\n\r\n" + REQUEST)
                self.assertEqual(reply(stream, 400), b"")
                self.assertEqual(stream.read(1), b"")

    def test_backpressure_and_concurrency(self):
        def run(i):
            body = bytes([i]) * 16384
            message = b"POST / HTTP/1.1\r\nHost: local\r\nContent-Length: 16384\r\n\r\n" + body
            with self.connect() as sock, sock.makefile("rb") as stream:
                sock.sendall(message)
                self.assertEqual(reply(stream), body)
                sock.sendall(REQUEST)
                self.assertEqual(reply(stream), b"")

        with self.connect() as slow, slow.makefile("rb") as stream:
            slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            slow.sendall(REQUEST.replace(b"/ ", b"/large ") * 6)
            with ThreadPoolExecutor(max_workers=16) as pool:
                list(pool.map(run, range(96)))
            for _ in range(6):
                self.assertEqual(reply(stream), b"x" * 1000000)

    def test_disconnected_worker_and_fd_reuse(self):
        with self.connect() as sock:
            sock.sendall(REQUEST.replace(b"/ ", b"/delay "))
        for _ in range(20):
            with self.connect() as sock, sock.makefile("rb") as stream:
                sock.sendall(REQUEST)
                self.assertEqual(reply(stream), b"")


if __name__ == "__main__":
    unittest.main()
