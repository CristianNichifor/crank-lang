"""A single bounded HTTP exchange over an explicitly granted TCP connection."""
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/http_pair"
REQUEST = b"POST /upper HTTP/1.1\r\nHost: crank.local\r\nContent-Length: "
REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: "
END = b"\r\nConnection: close\r\n\r\n"


@unittest.skipUnless(os.name == "posix", "crank-stream requires POSIX descriptor passing")
class PairTests(unittest.TestCase):
    def test_client_and_server_agree_before_eof(self):
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                result = subprocess.run([sys.executable, APP / "run.py", "--backend", backend],
                                        capture_output=True, timeout=100)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"Verified HTTP reply: HELLO CRANK!\n")

    def test_real_wire_bytes_and_body_bounds(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(30)
            target = f"127.0.0.1:{listener.getsockname()[1]}"
            for body in (b"", bytes(range(256)) * 4):
                with self.subTest(size=len(body)), subprocess.Popen(
                        [ROOT / "crank-stream", APP / "server.crk", "--connect", target,
                         "--peer", target], stderr=subprocess.PIPE) as server:
                    with listener.accept()[0] as peer:
                        peer.settimeout(30)
                        size = str(len(body)).encode()
                        peer.sendall(REQUEST + size + END + body)
                        with peer.makefile("rb") as reader:
                            self.assertEqual(reader.read(2048), REPLY + size + END + body.upper())
                    _, err = server.communicate(timeout=10)
                    self.assertEqual(server.returncode, 0, err)


class InvalidMessages(unittest.TestCase):
    def test_bad_messages_never_succeed(self):
        for source, data in [
            ("server.crk", REQUEST + b"1025" + END),
            ("server.crk", REQUEST + b"01" + END + b"a"),
            ("server.crk", REQUEST + b"1\r\nContent-Length: 2" + END + b"ab"),
            ("server.crk", REQUEST + b"3" + END + b"ab"),
            ("client.crk", REPLY + b"12" + END + b"hello crank!"),
        ]:
            with self.subTest(data=data):
                result = subprocess.run([sys.executable, ROOT / "crank", "run", APP / source],
                                        input=data, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 1, result.stderr)
                expected = REQUEST + b"12" + END + b"Hello Crank!" if source == "client.crk" else b""
                self.assertEqual(result.stdout, expected)
