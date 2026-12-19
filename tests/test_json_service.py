"""Exercise a complete REST session over the four ordinary Crank runners."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/json_service/main.crk"
BACKENDS = ("interpreter", "native", "wasm", "direct-wasm")


def request(method, slot, body=b""):
    first = f"{method} /levels/{slot} HTTP/1.1\r\nHost: local\r\n"
    if method == "PUT":
        first += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    return (first + "\r\n").encode() + body


class JsonServiceTests(unittest.TestCase):
    def session(self, backend, messages):
        result = subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", backend, APP],
                                input=messages, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = result.stdout
        responses = []
        while data:
            head, boundary, data = data.partition(b"\r\n\r\n")
            self.assertTrue(boundary)
            line, mime, size = head.split(b"\r\n")
            self.assertEqual(mime, b"Content-Type: application/json")
            self.assertTrue(line.startswith(b"HTTP/1.1 "))
            self.assertTrue(size.startswith(b"Content-Length: "))
            n = int(size.split()[-1])
            self.assertLessEqual(n, len(data))
            responses.append((int(line.split()[1]), json.loads(data[:n])))
            data = data[n:]
        return responses

    def test_pipelined_updates_and_errors(self):
        missing = (404, {"error": "missing_level"})
        invalid = (422, {"error": "invalid_level"})
        bad = [b"101", b"-1", b"01", b"null", b"5.5", b"42 false", b"[]", b"18446744073709551616"]
        messages = [request("GET", 0), request("PUT", 0, b"0"), request("PUT", 9, b" " * 29 + b"100")]
        messages.extend(request("PUT", 9, value) for value in bad)
        messages.extend([request("GET", 9), request("PUT", 9, b"41"), request("DELETE", 9),
                         request("GET", 9), request("GET", 0), request("PUT", 9, b"12")[:-1]])
        expected = [missing, (201, 0), (201, 100), *[invalid] * len(bad), (200, 100), (200, 41),
                    (200, 41), missing, (200, 0), (400, {"error": "invalid_request"})]
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.assertEqual(self.session(backend, b"".join(messages)), expected)

    def test_bad_framing_ends_session(self):
        duplicate = request("PUT", 1, b"4").replace(b"Length: 1", b"Length: 1\r\nContent-Length: 1")
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.assertEqual(self.session(backend, duplicate + request("GET", 1)),
                                 [(400, {"error": "invalid_request"})])

    def test_size_limits(self):
        for message, code, error in [(b"x" * 128, 431, "header_too_large"),
                                     (request("PUT", 2, b"1" * 33), 413, "body_too_large")]:
            with self.subTest(code=code):
                self.assertEqual(self.session("interpreter", message), [(code, {"error": error})])
