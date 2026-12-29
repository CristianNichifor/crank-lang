"""applications/http_service agrees with a model of it, and holds against clients that mean harm."""
from contextlib import contextmanager
import http.client
import os
from pathlib import Path
import random
import select
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from applications.http_service import oracle
from tests.test_kv import record
from tests.test_server import NIGHTLY, crowd, descriptors, until
from tools.connected_stream import _listen

ROOT = Path(__file__).resolve().parents[1]
APPLICATION = ROOT / "applications/http_service"
MAGIC = b"crank-kv 1\n"
GET = b"GET %s HTTP/1.1\r\nHost: here\r\n\r\n"
LONG = 60
# The budget of the program "tight".
WAITING = 1 << 20


def copied(folder, name, text):
    """A copy of the application in which one file is another."""
    home = folder / "http_service"
    shutil.copytree(APPLICATION, home, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(APPLICATION.parent / "kv/log", folder / "kv/log")
    (home / name).write_text(text)
    return home


def compile_service(folder, source=APPLICATION / "main.crk", *, sanitize=False, memory_limit=None):
    """The program, built into folder. Nothing of a listener is compiled in, so one build serves every test."""
    typed, _ = _listen.lowered(Path(source))
    from crank_lang.backends.c.backend import CBackend, build
    from crank_lang.backends.c.native_build import host_target
    if memory_limit is not None:
        build(typed, folder, target="native", native_simd=False, memory_limit=memory_limit)
        return folder / host_target().program_name
    if not sanitize: return _listen.built(typed, folder)
    (folder / "program.c").write_text(CBackend(typed).generate()[0])
    subprocess.run(["clang", "-std=c11", "-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                    folder / "program.c", "-lm", "-o", folder / "program"], check=True)
    return folder / "program"


def put(name, body, *more):
    head = [f"PUT /items/{name} HTTP/1.1", "Host: here", f"Content-Length: {len(body)}", *more, "", ""]
    return "\r\n".join(head).encode() + body


def chunked(name, body, sizes):
    out, at = f"PUT /items/{name} HTTP/1.1\r\nHost: here\r\nTransfer-Encoding: chunked\r\n\r\n".encode(), 0
    for size in sizes:
        part = body[at:at + size]
        if part: out += b"%x\r\n%s\r\n" % (len(part), part)
        at += size
    assert at >= len(body)
    return out + b"0\r\n\r\n"


def read_all(peer):
    out = b""
    while True:
        try: data = peer.recv(65536)
        except ConnectionResetError: raise AssertionError(f"reset after {out!r}") from None
        if not data: return out
        out += data


def reset(peer):
    """End the connection at once, without an end of the data that the other side could answer."""
    peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    peer.close()


def unsent(peer):
    """The bytes that the system of the other side has not taken yet."""
    import fcntl
    import termios
    return int.from_bytes(fcntl.ioctl(peer, termios.TIOCOUTQ, bytes(4)), sys.byteorder)


def upload_read(peer):
    """Whether all the uploaded bytes have left both TCP queues."""
    if unsent(peer):
        return False
    def endpoint(address):
        host, port = address
        ipv4 = int.from_bytes(socket.inet_aton(host), sys.byteorder)
        return f"{ipv4:08X}:{port:04X}"

    server = endpoint(peer.getpeername())
    client = endpoint(peer.getsockname())
    for entry in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        _, local, remote, _, queues, *_ = entry.split()
        if (local, remote) == (server, client):
            return int(queues.split(":")[1], 16) == 0
    return False


def read_answer(peer, head_only=False):
    """Exactly one answer."""
    out = b""
    while not out.endswith(b"\r\n\r\n"):
        byte = peer.recv(1)
        if not byte: raise AssertionError(f"ended after {out!r}")
        out += byte
    length = 0 if head_only else next((int(line[16:]) for line in out.split(b"\r\n") if line.startswith(b"Content-Length: ")), 0)
    while length:
        data = peer.recv(length)
        if not data: raise AssertionError(f"ended after {out!r}")
        out, length = out + data, length - len(data)
    return out


@unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "needs Linux and clang")
class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        folder = Path(scratch.name)
        # The second has short times and a short file; the third finds wrong memory accesses and leaks.
        limits = (APPLICATION / "limits.crk").read_text()
        for name, usual, short in (("REQUEST", 10000, 500), ("IDLE", 30000, 900), ("TAKE", 10000, 700), ("LINGER", 1000, 300)):
            assert f"{name}: i64 = {usual}" in limits
            limits = limits.replace(f"{name}: i64 = {usual}", f"{name}: i64 = {short}")
        assert "FILE: usize = 50331648" in limits
        limits = limits.replace("FILE: usize = 50331648", "FILE: usize = 200000")
        hasty = copied(folder, "limits.crk", limits)
        # Two more have a budget that a few clients use up, and the last has not the memory for one large body.
        small = (APPLICATION / "limits.crk").read_text()
        assert "WAITING: usize = 33554432" in small
        tight = copied(folder / "small", "limits.crk", small.replace("WAITING: usize = 33554432", f"WAITING: usize = {WAITING}"))
        for name in ("plain", "hasty", "checked", "tight", "tight-checked", "poor"): (folder / f"build-{name}").mkdir()
        cls.tight = compile_service(folder / "build-tight", tight / "main.crk")
        cls.tight_checked = compile_service(folder / "build-tight-checked", tight / "main.crk", sanitize=True)
        cls.poor = compile_service(folder / "build-poor", memory_limit=300_000)
        cls.plain = compile_service(folder / "build-plain")
        cls.hasty = compile_service(folder / "build-hasty", hasty / "main.crk")
        cls.checked = compile_service(folder / "build-checked", sanitize=True)

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)
        self.file = self.data / "items/items.kv"

    @contextmanager
    def listening(self, program=None, *arguments, places=8):
        """The program behind a listener on a port of the system, for peers of 127.0.0.0/8. Gives (child, address) and a way to stop waiting."""
        family, address, _ = _listen.local_endpoint("127.0.0.1:0")
        with _listen.bound_listener(family, address, 0, places) as listener:
            port = listener.getsockname()[1]
            text = _listen.grant_text(listener.fileno(), places, address, port, _listen.peer_ranges(["127.0.0.0/8"], address), places)
            started = []

            def start():
                started.append(_listen.start(program or self.plain, list(arguments), self.data, listener, text, _listen.SERVER_VARIABLE, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
                listener.close()
                return started[0]
            try: yield start, ("127.0.0.1", port)
            finally:
                for child in started:
                    if child.poll() is None: child.kill()
                    child.communicate()

    @contextmanager
    def service(self, clients, program=None, status=0, said=b""):
        """That many connected clients, and the program that serves them and then ends."""
        with self.listening(program, "--clients", str(clients)) as (start, address):
            peers = []
            try:
                # They wait at the door before the program starts, so it finds them whatever it does first.
                for _ in range(clients):
                    peer = socket.create_connection(address, timeout=LONG)
                    peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    peers.append(peer)
                child = start()
                yield peers, child
                for peer in peers: peer.close()
                out, err = child.communicate(timeout=LONG)
                self.assertEqual((child.returncode, out, err), (status, said, b""))
            finally:
                for peer in peers: peer.close()

    def check(self, cases, program=None):
        """Each case is what one client writes, in parts; all answers are those of the model, one client after another."""
        cases = list(cases)
        for start in range(0, len(cases), 8):
            some = cases[start:start + 8]
            with self.service(len(some), program) as (peers, _):
                for peer, parts in zip(peers, some):
                    expected, _ = self.model.talk(b"".join(parts))
                    try:
                        for part in parts:
                            peer.sendall(part)
                            if len(parts) > 1: time.sleep(0.0005)
                        peer.shutdown(socket.SHUT_WR)
                    except (BrokenPipeError, ConnectionResetError): pass
                    with self.subTest(parts=[part[:200] for part in parts][:4]): self.assertEqual(read_all(peer), expected)
                    peer.close()

    @property
    def model(self):
        if not hasattr(self, "_model"): self._model = oracle.Service()
        return self._model

    def random_value(self, rng):
        return rng.choice([b"1", b" [1, 2]\n", b'{"a":{"b":null}}', b'"\xc3\xa9\\u00e9"', b"", b"{", b"nul", b"[1,]", b'"\xff"', b"01", b"-0.5e+3",
                           b'"%s"' % (b"x" * rng.randrange(3000)), b'"%s"' % (b"y" * rng.choice([65534, 65533, 65000]))])

    def random_request(self, rng):
        """Method, path, body or None, whether it is chunked."""
        path = rng.choice(["/health", "/items", "/items?all", "/", "/items/", "/items/a%20b", "/items/" + "n" * rng.choice([64, 65]),
                           *(f"/items/{name}" for name in "abcdefgh" * 3)])
        method = rng.choice(["GET", "GET", "HEAD", "PUT", "PUT", "PUT", "DELETE", "POST"])
        return method, path, self.random_value(rng) if method == "PUT" or rng.random() < 0.1 else None, rng.random() < 0.4

    def sequences(self, rng, program, rounds, steps):
        for _ in range(rounds):
            with self.service(4, program) as (peers, child):
                clients = []
                for peer in peers:
                    client = http.client.HTTPConnection("here")
                    client.sock, client.auto_open = peer, 0
                    clients.append(client)
                for _ in range(steps):
                    method, path, body, cut = self.random_request(rng)
                    client = rng.choice(clients)
                    # http.client adds a length of 0 to a PUT without a body.
                    framed = body is not None or method in ("PUT", "POST")
                    if body and cut:
                        at = rng.randrange(len(body) + 1)
                        client.request(method, path, iter([part for part in (body[:at], body[at:]) if part]), encode_chunked=True,
                                       headers={"Transfer-Encoding": "chunked"})
                    else: client.request(method, path, body)
                    expected, _ = self.model.ask(method, path, body or b"", framed=framed)
                    answer = client.getresponse()
                    head, _, text = expected.partition(b"\r\n\r\n")
                    first, *fields = head.decode().split("\r\n")
                    self.assertEqual((f"HTTP/1.1 {answer.status} {answer.reason}", [": ".join(field) for field in answer.getheaders()], answer.read()),
                                     (first, fields, text), (method, path, body and body[:50]))
            self.assertEqual(self.stored(), self.model.items)

    def stored(self):
        """The items as the file has them, read without the program."""
        data, items = self.file.read_bytes(), {}
        self.assertTrue(data.startswith(MAGIC))
        at = len(MAGIC)
        while at < len(data):
            key, value = int.from_bytes(data[at + 4:at + 8], "little"), int.from_bytes(data[at + 8:at + 12], "little")
            deleted, key = key >> 31, key & 0x7FFFFFFF
            name, text = data[at + 16:at + 16 + key], data[at + 16 + key:at + 16 + key + value]
            self.assertEqual(data[at:at + 16 + key + value], record(name, text, deleted))
            if deleted: del items[name.decode()]
            else: items[name.decode()] = text
            at += 16 + key + value
        return items

    def test_random_requests_of_four_clients_agree_with_the_model(self):
        self.sequences(random.Random(1), self.plain, 12, 120)

    def test_random_requests_have_no_wrong_access_and_leak_nothing(self):
        self.sequences(random.Random(2), self.checked, 4, 100)


    HOSTILE = [
        # Both ways to frame a body, a length twice, and what is no length (RFC 9112, 6.3).
        *(b"PUT /items/s HTTP/1.1\r\nHost: here\r\n" + fields + b"\r\n\r\n0\r\n\r\nGET /items HTTP/1.1\r\nHost: here\r\n\r\n" for fields in (
            b"Content-Length: 5\r\nTransfer-Encoding: chunked", b"Transfer-Encoding: chunked\r\nContent-Length: 5",
            b"Content-Length: 5\r\nContent-Length: 5", b"Content-Length: 5\r\nContent-Length: 6", b"Content-Length: 5, 5",
            b"Content-Length: +5", b"Content-Length: -5", b"Content-Length: 0x5", b"Content-Length: 5 5", b"Content-Length:",
            b"Content-Length: 99999999999999999999999999", b"Content-Length: 65537", b"Content-Length : 5", b"Content-Length\t: 5",
            b"Transfer-Encoding: chunked, chunked", b"Transfer-Encoding: gzip, chunked", b"Transfer-Encoding: identity",
            b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked", b"Transfer-Encoding: xchunked", b"Transfer-Encoding:\x0bchunked",
            b"Transfer-Encoding : chunked", b" Transfer-Encoding: chunked", b"X: y\r\n Transfer-Encoding: chunked", b"X: y\nTransfer-Encoding: chunked",
            b"Transfer-Encoding: chunked\r\nTrailer: x", b"X: a\x00b", b"X: \xe9", b"X_Y: z", b"Expect: 100-continue", b"Connection: upgrade",
            b"Host: there", b"X", b": x")),
        # Wrong chunks.
        *(b"PUT /items/c HTTP/1.1\r\nHost: here\r\nTransfer-Encoding: chunked\r\n\r\n" + body for body in (
            b"1\r\n1\r\n0\r\n\r\n", b"1\r\n12\r\n0\r\n\r\n", b"2\r\n1\r\n0\r\n\r\n", b"1\n1\n0\n\n", b"\r\n", b"g\r\n", b" 1\r\n1\r\n", b"0x1\r\n",
            b"1;x=y\r\n1\r\n0\r\n\r\n", b"-1\r\n", b"10001\r\n", b"ffffffffffffffff\r\n", b"10000000000000000\r\n", b"00000000000000001\r\n",
            b"0000000000000001\r\n7\r\n0\r\n\r\n", b"0\r\nX: y\r\n\r\n", b"0\r\n\r\nGET / HTTP/1.1\r\nHost: here\r\n\r\n", b"1\r\n1\r\n0\r\n",
            b"8000\r\n" + b" " * 0x8000 + b"\r\n8000\r\n" + b" " * 0x7FFF + b"1\r\n1\r\n1\r\n0\r\n\r\n",
            b"8000\r\n" + b" " * 0x8000 + b"\r\n8000\r\n" + b" " * 0x7FFF + b"1\r\n0\r\n\r\n")),
        # No request at all, or not one of this protocol.
        b"", b"\r\n", b"\r\n\r\n", b"\n", b"x", b"GET", b"GET /health HTTP/1.1\r\n", b"GET /health\r\n\r\n", b"GET /health HTTP/1.0\r\n\r\n",
        b"GET /health HTTP/2.0\r\nHost: here\r\n\r\n", b"GET  /health HTTP/1.1\r\nHost: here\r\n\r\n", b"get /health HTTP/1.1\r\nHost: here\r\n\r\n",
        b"GET health HTTP/1.1\r\nHost: here\r\n\r\n", b"GET /he alth HTTP/1.1\r\nHost: here\r\n\r\n", b"GET /health HTTP/1.1\r\n\r\n",
        b"GET /health HTTP/1.1\r\nHost:\r\n\r\n", b"GET http://here/health HTTP/1.1\r\nHost: here\r\n\r\n", b"OPTIONS * HTTP/1.1\r\nHost: here\r\n\r\n",
        b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + bytes(range(256)), b"\r\n" + GET % b"/health", b"\r\n\r\n" + GET % b"/health",
        # Right ones behind one another, the last after "close", or without a length.
        GET % b"/health" * 3, GET % b"/health" + b"GET /items HTTP/1.1\r\nHost: here\r\nConnection: close\r\n\r\n" + GET % b"/health",
        b"PUT /items/n HTTP/1.1\r\nHost: here\r\n\r\n[1]", b"GET /health HTTP/1.1\r\nHost: here\r\nContent-Length: 3\r\n\r\nabc" + GET % b"/items",
        b"POST /health HTTP/1.1\r\nHost: here\r\nContent-Length: 3\r\n\r\nabc" + GET % b"/items", b"FOO /items/n HTTP/1.1\r\nHost: here\r\n\r\n",
        # What an ordinary client or a proxy may send as well (RFC 9110 and 9112): forms of the target, fields nobody knows, old versions.
        *(line + b"\r\nHost: here\r\n\r\n" + GET % b"/items" for line in (
            b"GET http://here/health HTTP/1.1", b"GET HTTP://here:80/items?x=/y HTTP/1.1", b"GET http://here HTTP/1.1", b"GET http://here?/health HTTP/1.1",
            b"GET http:///health HTTP/1.1", b"GET http://me@here/health HTTP/1.1", b"GET http://here:x/health HTTP/1.1", b"GET https://here/health HTTP/1.1",
            b"GET http://[1.2]/health HTTP/1.1", b"GET http://[::1]:80/health HTTP/1.1",
            b"GET HTTPS://here/health HTTP/1.1", b"GET ftp://here/health HTTP/1.1", b"GET /health#x HTTP/1.1", b"GET /https:// HTTP/1.1",
            b"OPTIONS http://here HTTP/1.1", b"GET * HTTP/1.1", b"OPTIONS *x HTTP/1.1", b"CONNECT here:80 HTTP/1.1", b"get /health HTTP/1.1",
            b"M-SEARCH /health HTTP/1.1", b"G(T /health HTTP/1.1", b"GET /health HTTP/1.2", b"GET /health HTTP/3.0", b"GET /health HTTP/11", b"GET /health http/1.1",
            b"GET /health HTTP/1.0", b"GET /health HTTP/1.1 ", b"GET /health\tHTTP/1.1")),
        *(b"PUT /items/v HTTP/1.1\r\nHost: here\r\nContent-Length: 1\r\n" + fields + b"\r\n\r\n7" + GET % b"/items/v" for fields in (
            b"X_Y: z", b"X: \xe9\t|", b"X:", b"X: a\x7f", b"X: a\rb", b"X\t: a", b": a", b"Connection: upgrade\r\nUpgrade: h2c", b"Connection: ,close , x",
            b"Connection: x\r\nConnection: CLOSE", b"Connection: a b", b"Trailer: x", b"Expect: 100-Continue", b"Expect: x", b"Expect:",
            b"Expect: x\r\nExpect: 100-continue")),
        *(b"GET /health HTTP/1.1\r\nHost: " + host + b"\r\n\r\n" for host in (
            b"here:80", b"here:", b":80", b"a b", b"a/b", b"a@b", b"%41", b"%4", b"[::1]:80", b"[::1", b"[]", b"[1.2]", b"[:::]", b"[1::2::3]", b"[::1.2.3]", b"[::1.2.3.4]", b"[12345::]", b"[1:2]",
            b"[1:2:3:4:5:6:7:8]", b"[v1.a]", b"[fe80::1%25eth0]", b"a,b", b"\there\t")),
        *(b"PUT /items/v HTTP/1.1\r\nHost: here\r\n" + fields + b"\r\n\r\n1\r\n7\r\n0\r\n\r\n" for fields in (
            b"Transfer-Encoding: Chunked", b"Transfer-Encoding: chunked, gzip", b"Transfer-Encoding: gzip;q=1, chunked", b"Transfer-Encoding: , chunked",
            b"Transfer-Encoding:\tchunked", b"Transfer-Encoding: gzip\r\nTransfer-Encoding: chunked", b"Content-Length:\t5", b"Content-Length: 05")),
        # HTTP/1.0 without a host, and with a coding that it does not have.
        b"GET /health HTTP/1.0\r\n\r\n" + GET % b"/health", b"PUT /items/v HTTP/1.0\r\nExpect: x\r\nContent-Length: 1\r\n\r\n8",
        b"PUT /items/v HTTP/1.0\r\nTransfer-Encoding: chunked\r\n\r\n1\r\n7\r\n0\r\n\r\n",
        # Chunk extensions and trailers are dropped, up to 4096 bytes of them in one request.
        *(b"PUT /items/t HTTP/1.1\r\nHost: here\r\nTransfer-Encoding: chunked\r\n\r\n" + body + GET % b"/items/t" for body in (
            b"1;a=\"b;c\"\r\n7\r\n0;x\r\nX: y\r\nContent-Length: 9\r\n\r\n", b"1;\n\r\n7\r\n0\r\n\r\n",
            b"1 \t;a\r\n7\r\n0 ;\r\n\r\n", b"1 \r\n7\r\n0\r\n\r\n", b"1\t\r\n7\r\n0\r\n\r\n", b"1 2\r\n7\r\n0\r\n\r\n", b" 1\r\n7\r\n0\r\n\r\n",
            b"1" + b" " * 4096 + b";\r\n7\r\n0\r\n\r\n", b"1\r\n7\r\n0\r\nX : y\r\n\r\n",
            b"1\r\n7\r\n0\r\n X: y\r\n\r\n", b"1\r\n7\r\n0\r\nX: y\n\r\n", b"1\r\n7\r\n0\r\nX\r\n\r\n",
            b"1;" + b"x" * 4095 + b"\r\n7\r\n0\r\n\r\n", b"1;" + b"x" * 4095 + b"\r\n7\r\n0;\r\n\r\n", b"1\r\n7\r\n0\r\nX:" + b"y" * 4095 + b"\r\n\r\n")),
    ]

    def test_hostile_bytes_get_the_answer_of_the_model(self):
        for program in (self.plain, self.checked):
            self._model = oracle.Service()
            shutil.rmtree(self.data / "items", ignore_errors=True)
            self.check([[case] for case in self.HOSTILE], program)

    def test_random_damage_gets_the_answer_of_the_model(self):
        rng = random.Random(3)
        plain = put("a", b"[1, 2]", "X-Y: z") + chunked("b", b'{"k": "v"}', [3, 3, 30]) + GET % b"/items/a" + GET % b"/items"
        rare = (b"\r\nPUT http://here:80/items/a?q HTTP/1.1\r\nHost: here\r\nConnection: a, b\r\nTransfer-Encoding: chunked\r\n\r\n1;x=y\r\n7\r\n0\r\nX: y\r\n\r\n"
                + GET % b"/items/a" + b"GET /items HTTP/1.0\r\nX:\r\n\r\n")
        cases = []
        for turn in range(600):
            data = bytearray(rare if turn % 3 == 2 else plain)
            for _ in range(rng.randint(1, 3)):
                at = rng.randrange(len(data))
                kind = rng.randrange(3)
                if kind == 0: data[at] = rng.choice(b"\r\n :0159afAGPT/\x00\xff,")
                elif kind == 1: del data[at:at + rng.randint(1, 4)]
                else: data[at:at] = data[max(0, at - rng.randint(1, 20)):at]
            cases.append([bytes(data)])
        self.check(cases)
        self.check(cases[:80], self.checked)

    def test_a_client_that_waits_is_told_to_go_on(self):
        """RFC 9110, 10.1.1: at once and once, not after a part of the body, not for a body that is refused, and not to HTTP/1.0."""
        waits, go_on = "Expect: 100-continue", b"HTTP/1.1 100 Continue\r\n\r\n"
        for case, told, last in ((put("a", b"[1]", waits), True, 201), (chunked("a", b"[1]", [3]).replace(b"\r\n\r\n", b"\r\nExpect: 100-continue\r\n\r\n", 1), True, 204),
                                 (put("a", b"[1]", waits).replace(b"HTTP/1.1", b"HTTP/1.0"), False, 204), (put("a", b"[1]", "Expect: other"), False, 417),
                                 (put("a", b" " * 65537, waits), False, 413)):
            head, _, body = case.partition(b"\r\n\r\n")
            with self.subTest(head=head), self.service(1) as ([peer], _):
                peer.sendall(head + b"\r\n\r\n")
                if told: self.assertEqual(read_answer(peer), go_on)
                if last < 400:
                    for byte in body: peer.sendall(bytes([byte]))
                self.assertTrue(read_answer(peer).startswith(b"HTTP/1.1 %d " % last))
        with self.service(1) as ([peer], _):
            peer.sendall(put("a", b"[1]", waits))
            self.assertTrue(read_answer(peer).startswith(b"HTTP/1.1 204 "))

    def test_a_request_may_be_cut_anywhere(self):
        whole = (put("a", b"[1, 2]") + b"\r\n" + chunked("b", b'{"k": "v"}', [3, 3, 30]) + GET % b"/items/b"
                 + b"DELETE /items/a HTTP/1.1\r\nhost: here\r\nCONNECTION: Close\r\n\r\n")
        self.check([whole[:at], whole[at:]] for at in range(1, len(whole)))
        self.check([[whole[at:at + 1] for at in range(len(whole))]])
        rng = random.Random(4)
        cases = []
        for _ in range(24):
            cuts = sorted(rng.sample(range(1, len(whole)), 6))
            cases.append([whole[a:b] for a, b in zip([0, *cuts], [*cuts, len(whole)])])
        self.check(cases, self.checked)
        # Every beginning of it, as if the client went away.
        self.check([whole[:at]] for at in range(1, len(whole), 3))

    def test_the_limits_are_exact(self):
        def head(size):
            start, end = b"GET /health HTTP/1.1\r\nHost: here\r\nX: ", b"\r\n\r\n"
            return start + b"y" * (size - len(start) - len(end)) + end
        text = lambda size: b'"%s"' % (b"z" * (size - 2))
        cases = [[head(8192) + GET % b"/items"], [head(8193)], [head(9000)], [b"y" * 20000], [b"GET /" + b"y" * 8192], [put("a", text(65536))],
                 [put("a", text(65537))], [chunked("b", text(65536), [1000] * 66)], [chunked("b", text(65537), [1000] * 66)],
                 [chunked("c", text(2000), [1] * 2000)], [put("n" * 64, b"1")], [put("n" * 65, b"1")], [put("d", b"[" * 64 + b"]" * 64)]]
        for program in (self.plain, self.checked):
            self._model = oracle.Service()
            shutil.rmtree(self.data / "items", ignore_errors=True)
            self.check(cases, program)
        # core:json has at most 64 lists in one another.
        with self.service(1) as ([peer], _):
            peer.sendall(put("d", b"[" * 65 + b"]" * 65))
            self.assertTrue(read_answer(peer).startswith(b"HTTP/1.1 400 "))

    def test_there_is_room_for_so_many_items(self):
        many = b"".join(put(f"i{number}", b"%d" % number) for number in range(503))
        self.check([[many + put("i7", b"8") + b"DELETE /items/i7 HTTP/1.1\r\nHost: here\r\n\r\n" + put("x", b"1") + put("y", b"1") + GET % b"/items"]])
        self.assertEqual(self.stored(), self.model.items)

    def test_the_file_is_written_anew_before_it_is_too_long(self):
        with self.service(1, self.hasty) as ([peer], _):
            for turn in range(60):
                case = put(f"i{turn % 7}", b'"%s"' % (b"%d" % (turn % 10) * 9000))
                if turn % 10 == 9: case += f"DELETE /items/i{turn % 7} HTTP/1.1\r\nHost: here\r\n\r\n".encode()
                peer.sendall(case)
                expected, _ = self.model.talk(case)
                self.assertEqual(b"".join(read_answer(peer) for _ in range(case.count(b"Host:"))), expected)
                self.assertLessEqual(self.file.stat().st_size, 200000)
            self.assertEqual(self.stored(), self.model.items)

    def test_one_launch_listens_and_keeps_the_items_in_a_folder(self):
        """crank-stream itself: the launcher binds, the program accepts and writes into --files."""
        with subprocess.Popen([sys.executable, ROOT / "crank-stream", "--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8", "--max-connections", "8",
                               "--clock", "--files", self.data, APPLICATION / "main.crk", "--", "--clients", "2"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as launcher:
            try:
                address = launcher.stderr.readline().strip().removeprefix("crank-stream: listening on ")
                for method, status, text in (("PUT", 201, b'{"status":"created"}'), ("GET", 200, b"[1]")):
                    client = http.client.HTTPConnection(address, timeout=LONG)
                    client.request(method, "/items/a", b"[1]" if method == "PUT" else None)
                    answer = client.getresponse()
                    self.assertEqual((answer.status, answer.read()), (status, text))
                    self.assertEqual(self.stored(), {"a": b"[1]"})
                    client.close()
                self.assertEqual((launcher.wait(LONG), launcher.stdout.read(), launcher.stderr.read()), (0, "", ""))
            finally:
                if launcher.poll() is None: launcher.kill()

    def test_thousands_of_clients_in_turn_and_many_at_once(self):
        """3,000 connections one after another, then 2,400 from 24 threads on the eight places: no answer is wrong and no place is lost."""
        turns, threads, rounds = 3000, 24, 100
        with self.listening(None, "--clients", str(turns + threads * rounds + 16)) as (start, address):
            child = start()

            def eight_at_once():
                """The open descriptors of the program while eight clients have an answer and stay."""
                peers = [socket.create_connection(address, timeout=LONG) for _ in range(8)]
                try:
                    for peer in peers: peer.sendall(GET % b"/health")
                    for peer in peers: self.assertEqual(read_answer(peer), oracle.answer(200, b'{"status":"ok"}'))
                    return len(list(Path(f"/proc/{child.pid}/fd").iterdir()))
                finally:
                    for peer in peers: peer.close()
            before = eight_at_once()

            def ask(case, expected):
                with socket.create_connection(address, timeout=LONG) as peer:
                    peer.sendall(case)
                    peer.shutdown(socket.SHUT_WR)
                    return read_all(peer) == expected
            for turn in range(turns):
                case = put(f"t{turn % 40}", b"%d" % turn) if turn % 10 == 0 else GET % (b"/items/t%d" % (turn % 40)) + GET % b"/health"
                self.assertTrue(ask(case, self.model.talk(case)[0]), turn)
            bad = []

            def clients(seed):
                # Each thread has items of its own, so its answers do not depend on the others.
                model = oracle.Service()
                for turn in range(rounds):
                    case = put(f"c{seed}-{turn % 3}", b'"%s"' % (b"v" * (seed * turn % 3000))) + GET % (b"/items/c%d-%d" % (seed, turn % 3))
                    if turn % 7 == 6: case += b"DELETE /items/c%d-%d HTTP/1.1\r\nHost: here\r\n\r\n" % (seed, turn % 3)
                    expected, _ = model.talk(case)
                    try:
                        if not ask(case, expected): bad.append((seed, turn))
                    except OSError as why: bad.append((seed, turn, repr(why)))
                with lock: self.model.items.update(model.items)
            lock = threading.Lock()
            workers = [threading.Thread(target=clients, args=(seed,)) for seed in range(threads)]
            for worker in workers: worker.start()
            for worker in workers: worker.join()
            self.assertEqual(bad, [])
            # All eight places are still there, and the program holds no descriptor more than at the start.
            self.assertEqual(eight_at_once(), before)
            out, err = child.communicate(timeout=LONG)
            self.assertEqual((child.returncode, out, err), (0, b"", b""))
        self.assertEqual(self.stored(), self.model.items)

    def test_many_answers_wait_for_a_slow_reader(self):
        """The client writes 300 requests before it reads, for more than the buffers between them hold."""
        self.model.items["big"] = b'"%s"' % (b"b" * 60000)
        with self.service(2) as ([peer, other], child):
            peer.sendall(put("big", self.model.items["big"]))
            read_answer(peer)
            peer.sendall(GET % b"/items/big" * 300)
            time.sleep(0.3)
            other.sendall(GET % b"/health")
            read_answer(other)
            self.assertLess(self.peak(child), 12000)
            expected, _ = self.model.ask("GET", "/items/big")
            for _ in range(300): self.assertEqual(read_answer(peer), expected)

    def test_a_client_that_only_writes_fills_no_memory(self):
        long = b"GET /items/big HTTP/1.1\r\nHost: here\r\nX: " + b"x" * 8000 + b"\r\n\r\n"
        with self.service(1) as ([peer], child):
            peer.sendall(put("big", b'"%s"' % (b"b" * 60000)))
            read_answer(peer)
            peer.settimeout(1)
            # Far more than the buffers of the system between the two hold.
            with self.assertRaises(TimeoutError):
                for _ in range(10000): peer.sendall(long)
            self.assertLess(self.peak(child), 12000)

    def peak(self, child):
        """The most memory that the program had, in KiB."""
        return int(next(line for line in Path(f"/proc/{child.pid}/status").read_text().splitlines() if line.startswith("VmHWM")).split()[1])

    def test_nobody_waits_for_a_client_that_stops(self):
        with self.service(8) as (peers, child):
            peers[0].sendall(b"PUT /items/a HTTP/1.1\r\nHost: he")
            peers[1].sendall(b"PUT /items/a HTTP/1.1\r\nHost: here\r\nContent-Length: 50\r\n\r\n[")
            peers[2].sendall(b"PUT /items/a HTTP/1.1\r\nHost: here\r\nTransfer-Encoding: chunked\r\n\r\n5\r\n[")
            for turn in range(20):
                for peer in peers[3:]:
                    peer.sendall(put(f"t{turn}", b"1"))
                    self.assertIn(read_answer(peer)[:12], (b"HTTP/1.1 201", b"HTTP/1.1 204"))
            descriptors = lambda: len(list(Path(f"/proc/{child.pid}/fd").iterdir()))
            before = descriptors()
            # In no order of their slots; each connection is closed at once.
            for number, slot in enumerate((4, 0, 7, 3, 1), 1):
                peers[slot].close()
                until = time.monotonic() + LONG
                while descriptors() != before - number and time.monotonic() < until: time.sleep(0.01)
                self.assertEqual(descriptors(), before - number)
                peers[5].sendall(GET % b"/health")
                read_answer(peers[5])
            peers[2].sendall(b"1,2]\r\n0\r\n\r\n")
            self.assertTrue(read_answer(peers[2]).startswith(b"HTTP/1.1 201 "))
        self.assertEqual(self.stored()["a"], b"[1,2]")

    def test_slow_clients_are_let_go(self):
        with self.service(5, self.hasty) as (peers, child):
            silent, head, body, taker, dripper = peers
            start = time.monotonic()
            head.sendall(b"GET /health HT")
            body.sendall(put("a", b"[1, 2]")[:-1])
            slow = oracle.refusal(408)
            taker.sendall(put("big", b'"%s"' % (b"b" * 65000)))
            read_answer(taker)
            taker.sendall(GET % b"/items/big" * 400)
            # A byte now and then does not make the time longer.
            got = b""
            for byte in GET % b"/health" + b"x" * 200:
                try:
                    dripper.sendall(bytes([byte]))
                    dripper.setblocking(False)
                    got += dripper.recv(1000)
                except BlockingIOError: pass
                except (BrokenPipeError, ConnectionResetError): break
                finally: dripper.settimeout(LONG)
                if got: break
                time.sleep(0.05)
            self.assertEqual(got, slow)
            self.assertEqual(read_all(head), slow)
            self.assertEqual(read_all(body), slow)
            self.assertGreater(time.monotonic() - start, 0.5)
            self.assertEqual(read_all(silent), b"")
            self.assertGreater(time.monotonic() - start, 0.9)
            # All connections end, also that of the client that takes nothing.
            child.wait(LONG)
        self.assertEqual(self.stored().keys(), {"big"})

    def test_a_refused_client_can_read_the_answer(self):
        """It is still writing when the answer comes; a reset would take the answer away."""
        for _ in range(5):
            with self.service(1) as ([peer], _):
                peer.sendall(b"PUT /items/a HTTP/1.1\r\nHost: here\r\nContent-Length: 300000\r\n\r\n")
                try:
                    for _ in range(30): peer.sendall(b"z" * 10000)
                    peer.shutdown(socket.SHUT_WR)
                except (BrokenPipeError, ConnectionResetError): self.fail("the service closed while the client wrote")
                self.assertEqual(read_all(peer), oracle.refusal(413))

    def test_what_was_answered_survives_a_kill(self):
        rng = random.Random(5)
        touched = set()
        for turn in range(12):
            with self.service(3, status=-signal.SIGKILL) as (peers, child):
                # Each client owns a disjoint set of keys and has at most one
                # outstanding change. Only a verified reply advances the model.
                sent = {}
                for step in range(rng.randrange(40, 80)):
                    slot = rng.randrange(3)
                    if slot in sent:
                        _, previous = sent[slot]
                        self.assertEqual(read_answer(peers[slot]), self.model.talk(previous)[0])
                    name, value = f"k{slot}-{rng.randrange(5)}", b'"%d-%d-%s"' % (turn, step, b"v" * rng.randrange(20000))
                    touched.add(name)
                    if step % 4 == 0 and name in self.model.items:
                        request = b"DELETE /items/%s HTTP/1.1\r\nHost: here\r\n\r\n" % name.encode()
                    else:
                        request = put(name, value)
                    peers[slot].sendall(request)
                    sent[slot] = name, request
                child.send_signal(signal.SIGKILL)
                child.wait()
            # Each outstanding PUT or DELETE may have committed. Keep checking
            # previously deleted keys too, so a stale value cannot reappear.
            pending = dict(sent.values())
            with self.service(1) as ([peer], _):
                for name in sorted(touched):
                    request = GET % f"/items/{name}".encode()
                    peer.sendall(request)
                    answer = read_answer(peer)
                    expected = self.model.talk(request)[0]
                    if answer != expected and name in pending:
                        self.model.talk(pending[name])
                        expected = self.model.talk(request)[0]
                    self.assertEqual(answer, expected, (turn, name, answer[:80]))
            self.assertEqual(self.stored(), self.model.items)

    def test_a_file_that_ends_anywhere_in_the_last_record_is_taken_up(self):
        first = MAGIC + record(b"a", b"1") + record(b"b", b"[2]") + record(b"a", b"3") + record(b"c", b"4") + record(b"c", b"", True)
        last = record(b"b", b'"last"')
        self.file.parent.mkdir()
        for tail, value in [*((last[:cut], b"[2]") for cut in range(len(last))), (last, b'"last"'), (b"\0" * 100, b"[2]")]:
            self.file.write_bytes(first + tail)
            with self.service(1) as ([peer], _):
                peer.sendall(GET % b"/items/b" + GET % b"/items")
                self.assertEqual(read_answer(peer) + read_answer(peer), oracle.answer(200, value) + oracle.answer(200, b'["a","b"]'))
            self.assertEqual(self.file.read_bytes(), MAGIC + record(b"a", b"3") + record(b"b", value))

    def test_a_damaged_file_is_left_alone(self):
        good = MAGIC + record(b"a", b"1") + record(b"b", b"2")
        self.file.parent.mkdir()
        for data, said in ((good[:15] + b"x" + good[16:], b"is damaged; nothing was changed"),
                           (good + b"\0" * 20 + b"x", b"is damaged; nothing was changed"), (b"something else", b"is not a store"), (b"", b"is not a store")):
            self.file.write_bytes(data)
            with self.service(1, status=2, said=b"http_service: items.kv %s\n" % said) as ([peer], child): child.wait(LONG)
            self.assertEqual(self.file.read_bytes(), data)

    def test_nothing_is_answered_when_it_cannot_be_kept(self):
        with self.service(2, status=2, said=b"http_service: permission denied\n") as ([peer, other], child):
            peer.sendall(put("a", b"1"))
            read_answer(peer)
            self.file.chmod(0o400)
            if os.access(self.file, os.W_OK): self.skipTest("this user may write to every file")
            peer.sendall(put("a", b"2"))
            self.assertEqual(read_all(peer), b"")
            child.wait(LONG)
        self.assertEqual(self.stored(), {"a": b"1"})

    @contextmanager
    def staying(self, program=None, places=8):
        """The service without a number of clients: it ends when it is asked to, with status 0 and nothing said."""
        with self.listening(program, places=places) as (start, address):
            child = start()
            yield child, address[1]
            child.send_signal(signal.SIGTERM)
            out, err = child.communicate(timeout=LONG)
            self.assertEqual((child.returncode, out, err), (0, b"", b""))

    def test_all_send_the_largest_body_at_once(self):
        """The budget has room for a few of them; the others get 503, and small requests go on."""
        body = b'"%s"' % (b"w" * 65534)
        for program in (self.tight, self.tight_checked):
            with self.subTest(program=program): self.largest(body, program)

    def largest(self, body, program):
        shutil.rmtree(self.data / "items", ignore_errors=True)
        with self.staying(program, 200) as (child, port), crowd(self, port, 2) as (small, other), crowd(self, port, 100) as peers:
            small.sendall(GET % b"/health")
            read_answer(small)
            before = self.peak(child)
            for peer in peers: peer.sendall(put("w", body)[:-1])
            most = WAITING * 3 // 4 // 65535
            until(lambda: len(select.select(peers, [], [], 0)[0]) >= 100 - most)
            answers = [put("s", b"1"), GET % b"/items/s", GET % b"/health", b"DELETE /items/s HTTP/1.1\r\nHost: here\r\n\r\n"]
            if program == self.tight: self.assertLess(self.peak(child) - before, 4 * WAITING // 1024)
            for case in answers:
                small.sendall(case)
                self.assertEqual(read_answer(small), self.model.talk(case)[0])
            # A small request that is not whole has room as well.
            other.sendall(put("s", b"[1, 2]")[:-1])
            refused = set(select.select(peers, [], [], 0)[0])
            for peer in refused: self.assertEqual(read_all(peer), oracle.refusal(503))
            self.assertLess(len(refused), 100)
            for peer in peers:
                if peer in refused: continue
                peer.sendall(body[-1:])
                self.assertIn(read_answer(peer)[:12], (b"HTTP/1.1 201", b"HTTP/1.1 204"))
            other.sendall(b"]")
            self.assertEqual(read_answer(other)[:12], b"HTTP/1.1 201")
            # All of the budget is there again.
            for _ in range(2 * most):
                small.sendall(put("w", body))
                self.assertEqual(read_answer(small)[:12], b"HTTP/1.1 204")

    def test_answers_that_nobody_takes_stay_in_the_budget(self):
        big = b'"%s"' % (b"b" * 65000)
        with self.staying(self.tight, 200) as (child, port), crowd(self, port, 1) as [small], crowd(self, port, 40) as peers:
            small.sendall(put("big", big))
            read_answer(small)
            before = self.peak(child)
            # More than the system holds for one client, so that each of them leaves some with the service.
            for peer in peers: peer.sendall(GET % b"/items/big" * 150)
            whole, busy, ended = oracle.answer(200, big), oracle.refusal(503), 0
            for peer in peers:
                small.sendall(GET % b"/health")
                self.assertEqual(read_answer(small)[:12], b"HTTP/1.1 200")
                got = bytearray()
                while len(got) < 150 * len(whole):
                    try: data = peer.recv(1 << 20)
                    except ConnectionResetError: break
                    if not data: break
                    got += data
                count = len(got) // len(whole)
                self.assertEqual(got[:count * len(whole)], whole * count)
                rest = bytes(got[count * len(whole):])
                # Whole answers and then 503, or an end in the middle for those who took nothing for 10 seconds.
                self.assertTrue(rest == busy or whole.startswith(rest), rest[:200])
                ended += rest == busy
            self.assertGreater(ended, 0)
            self.assertLess(self.peak(child) - before, 4 * WAITING // 1024)

    def test_a_stop_during_requests_and_answers(self):
        """Whole answers go out, the last one says so, silent clients are let go, and nobody new gets in."""
        big = b'"%s"' % (b"b" * 65000)
        with self.listening(None, places=8) as (start, address):
            child = start()
            with crowd(self, address[1], 4) as (idle, half, taker, waiting):
                for peer in (idle, half, waiting):
                    peer.sendall(GET % b"/health")
                    read_answer(peer)
                taker.sendall(put("big", big) + GET % b"/items/big")
                read_answer(taker)
                half.sendall(put("a", b"[1, 2]")[:-3])
                waiting.sendall(GET % b"/health")
                read_answer(waiting)
                child.send_signal(signal.SIGTERM)
                self.assertEqual(read_all(idle), b"")
                child.send_signal(signal.SIGTERM)
                child.send_signal(signal.SIGINT)
                with self.assertRaises(OSError):
                    with socket.create_connection(address, timeout=LONG) as late:
                        late.sendall(GET % b"/health")
                        if not late.recv(1): raise ConnectionError
                half.sendall(b" 2]")
                self.assertEqual(read_all(half), oracle.answer(201, b'{"status":"created"}', close=True))
                self.assertEqual(read_all(taker), oracle.answer(200, big))
                self.assertEqual(read_all(waiting), b"")
            out, err = child.communicate(timeout=LONG)
            self.assertEqual((child.returncode, out, err), (0, b"", b""))
        self.assertEqual(self.stored(), {"a": b"[1, 2]", "big": big})

    def test_what_was_answered_is_kept_when_the_service_stops_in_the_same_turn(self):
        """A change comes behind an answer that is sent in one piece, and the signal comes with both, while the service works for others, who then go away."""
        big = b'"%s"' % (b"b" * (65536 - len(oracle.answer(200, b'""')) - 4))
        self.assertEqual(len(oracle.answer(200, big)), 65536)
        for turn in range(16):
            shutil.rmtree(self.data / "items", ignore_errors=True)
            with self.listening(places=50) as (start, address):
                child = start()
                with crowd(self, address[1], 1) as [peer], crowd(self, address[1], 40) as others:
                    peer.sendall(put("big", big))
                    read_answer(peer)
                    # Until the system takes such an answer in one piece.
                    for _ in range(20):
                        peer.sendall(GET % b"/items/big")
                        read_answer(peer)
                    for other in others: other.sendall(put("other", big))
                    time.sleep(turn * 0.0005)
                    peer.sendall(GET % b"/items/big" + put("new", b"42", "Connection: close"))
                    for other in others: reset(other)
                    child.send_signal(signal.SIGTERM)
                    got = read_all(peer)
                out, err = child.communicate(timeout=LONG)
                self.assertEqual((child.returncode, out, err), (0, b"", b""))
            self.assertEqual(b"HTTP/1.1 201 " in got, "new" in self.stored())

    def test_acknowledged_writes_survive_stop_under_buffer_pressure(self):
        big = b'"' + b"b" * 65000 + b'"'
        body = b'"' + b"w" * 65534 + b'"'
        health = GET % b"/health"
        holders = 20

        def exchange(peer, request):
            peer.sendall(request)
            self.assertEqual(read_answer(peer), self.model.talk(request)[0])

        with self.listening(self.tight_checked, places=holders + 8) as (start, address):
            child = start()
            with (socket.socket() as slow, crowd(self, address[1], 5) as peers,
                  crowd(self, address[1], holders) as waiting):
                idle, other_idle, busy, writer, probe = peers
                slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                slow.settimeout(LONG)
                slow.connect(address)
                exchange(probe, put("big", big))
                exchange(probe, put("old", b"false"))
                for peer in (*waiting, slow, *peers):
                    exchange(peer, health)
                opened = descriptors(child)
                # The unread responses are larger than the socket buffers. The last request
                # must still be waiting while other clients get responses.
                slow.sendall(GET % b"/items/big" * 512 + put("slow-tail", b"1"))
                until(lambda: bool(select.select([slow], [], [], 0)[0]))

                # The incomplete bodies compete for the three quarters reserved for large requests.
                pending = put("unfinished", body)[:-1]
                for peer in waiting:
                    peer.sendall(pending)
                large_limit = (WAITING - WAITING // 4) // len(body)
                until(lambda: len(select.select(waiting, [], [], 0)[0]) >= holders - large_limit)
                for peer in select.select(waiting, [], [], 0)[0]:
                    self.assertEqual(read_all(peer), oracle.refusal(503))

                batch = [put("busy", str(value).encode()) for value in range(64)]
                batch += [b"DELETE /items/old HTTP/1.1\r\nHost: here\r\n\r\n"]
                busy.sendall(b"".join(batch))
                exchange(probe, GET % b"/items/slow-tail")
                for request in batch:
                    self.assertEqual(read_answer(busy), self.model.talk(request)[0])

                for peer in waiting:
                    reset(peer)
                until(lambda: descriptors(child) <= opened - holders)

                self.assertEqual(self.stored(), self.model.items)
                # The released buffers make room for two large, incomplete
                # uploads, which must keep their places when the service stops.
                recovering = ((writer, "recovered"), (probe, "also-recovered"))
                for peer, name in recovering:
                    request = put(name, body, "Expect: 100-continue")
                    peer.sendall(request[:-len(body)])
                    self.assertEqual(read_answer(peer), b"HTTP/1.1 100 Continue\r\n\r\n")
                    peer.sendall(body[:-1])
                for peer, _ in recovering:
                    until(lambda: bool(select.select([peer], [], [], 0)[0]) or upload_read(peer))
                    if select.select([peer], [], [], 0)[0]:
                        self.fail(f"upload answered before completion: {read_answer(peer)!r}")
                child.send_signal(signal.SIGTERM)
                for peer in (idle, other_idle):
                    self.assertEqual(read_all(peer), b"")
                for peer, name in recovering:
                    peer.sendall(body[-1:])
                    peer.shutdown(socket.SHUT_WR)
                    expected, _ = self.model.ask("PUT", f"/items/{name}", body, close=True)
                    self.assertEqual(read_all(peer), expected)
                reset(slow)

            out, err = child.communicate(timeout=LONG)
            self.assertEqual((child.returncode, out, err), (0, b"", b""))

        self.assertEqual(self.stored(), self.model.items)
        with self.service(1) as ([peer], _):
            exchange(peer, GET % b"/items")
            for name in sorted(self.model.items):
                exchange(peer, GET % f"/items/{name}".encode())

    def test_clients_that_are_gone_leave_no_memory_behind(self):
        """Their places stay empty; each group alone fits into the budget."""
        body = b'"%s"' % (b"w" * 65534)
        with self.staying(self.tight, 200) as (child, port), crowd(self, port, 1) as [small]:
            small.sendall(GET % b"/health")
            read_answer(small)
            baseline = descriptors(child)
            with crowd(self, port, 180) as peers:
                # A completed connect can still be in the listener backlog.
                # Count releases only after the service has accepted every peer.
                until(lambda: descriptors(child) == baseline + len(peers))
                before = self.peak(child)
                for at in range(0, len(peers), 6):
                    group = peers[at:at + 6]
                    for peer in group: peer.sendall(put("w", body)[:-1])
                    # The service has read all that they wrote.
                    until(lambda: all(unsent(peer) == 0 for peer in group))
                    small.sendall(GET % b"/health")
                    read_answer(small)
                    self.assertEqual(select.select(group, [], [], 0)[0], [])
                    for peer in group: reset(peer)
                    remaining = len(peers) - at - len(group)
                    until(lambda: descriptors(child) == baseline + remaining)
            self.assertLess(self.peak(child) - before, 4 * WAITING // 1024)

    def test_a_client_that_needs_too_much_memory_ends_alone(self):
        """The program may have 300,000 bytes: too few for a body of 64 KiB beside its own, enough for others."""
        with self.staying(self.poor) as (child, port), crowd(self, port, 1) as [other]:
            for turn in range(5):
                with socket.create_connection(("127.0.0.1", port), timeout=LONG) as peer:
                    try: peer.sendall(put("large", b'"%s"' % (b"w" * 65534)))
                    except ConnectionError: pass
                    try: self.assertEqual(peer.recv(1), b"")
                    except ConnectionResetError: pass
                other.sendall(put("a", b"%d" % turn) + GET % b"/items")
                self.assertIn(read_answer(other)[:12], (b"HTTP/1.1 201", b"HTTP/1.1 204"))
                self.assertEqual(read_answer(other), oracle.answer(200, b'["a"]'))
        self.assertEqual(self.stored(), {"a": b"4"})

    def together(self, size):
        """So many clients, each with requests of its own, silent between them."""
        with self.staying(self.checked, size) as (child, port), crowd(self, port, size) as peers:
            for turn in range(3):
                cases = [put(f"c{at % 400}", b"%d" % at) if turn == 1 and at % 5 == 0 else GET % (b"/health" if at % 2 else b"/items/none") for at in range(size)]
                for peer, case in zip(peers, cases): peer.sendall(case)
                for peer, case in zip(peers, cases):
                    answer = read_answer(peer)
                    if case.startswith(b"PUT"): self.assertIn(answer[:12], (b"HTTP/1.1 201", b"HTTP/1.1 204"))
                    else: self.assertEqual(answer, oracle.answer(200, b'{"status":"ok"}') if b"health" in case else oracle.answer(404, b'{"error":"no such item"}'))

    def test_a_thousand_clients_at_once(self): self.together(1000)

    @unittest.skipUnless(NIGHTLY, "the nightly run sets CRANK_NIGHTLY=1")
    def test_five_thousand_clients_at_once(self): self.together(5000)

    @unittest.skipUnless(NIGHTLY, "the nightly run sets CRANK_NIGHTLY=1")
    def test_measure_work_per_request_with_idle_peers(self):
        """Measure child CPU time after setup, with one active connection and a fixed request count."""
        request = GET % b"/health"
        expected = self.model.talk(request)[0]
        requests = 1000
        for size in (0, 1000, 5000):
            with self.subTest(idle_peers=size), self.staying(places=size + 1) as (child, port):
                with crowd(self, port, 1) as [active]:
                    active.sendall(request)
                    self.assertEqual(read_answer(active), expected)
                    before = descriptors(child)
                    with crowd(self, port, size):
                        until(lambda: descriptors(child) == before + size)
                        stat = Path(f"/proc/{child.pid}/schedstat")
                        samples = []
                        for _ in range(3):
                            start = int(stat.read_text().split()[0])
                            for _ in range(requests):
                                active.sendall(request)
                                self.assertEqual(read_answer(active), expected)
                            end = int(stat.read_text().split()[0])
                            self.assertGreater(end, start)
                            samples.append((end - start) / requests)
                        print(f"{size} idle peers, child CPU ns per GET /health "
                              f"{statistics.median(samples):.0f} median "
                              f"({min(samples):.0f}–{max(samples):.0f}, {requests} requests per sample)", flush=True)

    def test_a_client_that_never_stops_writing_ends_at_its_deadline(self):
        """There is something to read in every turn, and still a request has only so long."""
        with self.staying(self.hasty) as (child, port), crowd(self, port, 1) as [peer]:
            start = time.monotonic()
            peer.sendall(b"PUT /items/a HTTP/1.1\r\nHost: here\r\nTransfer-Encoding: chunked\r\n\r\n1;")
            stop = threading.Event()

            def write():
                try:
                    while not stop.is_set():
                        peer.sendall(b"x")
                        time.sleep(0.0002)
                except OSError: pass
            writer = threading.Thread(target=write)
            writer.start()
            try: self.assertEqual(read_all(peer), oracle.refusal(408))
            finally:
                stop.set()
                writer.join()
            self.assertGreater(time.monotonic() - start, 0.5)

    def connect(self, peer, address, host):
        """Connect as soon as the program listens. After a refused attempt a socket can lose the port that it is bound to."""
        listens = f"0100007F:{address[1]:04X} 00000000:0000 0A"
        until = time.monotonic() + 120
        while listens not in Path("/proc/net/tcp").read_text():
            if host.poll() is not None: self.fail(f"crank-stream ended with {host.returncode}: {host.stderr.read()}")
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        peer.settimeout(120)
        peer.connect(address)

    def test_it_listens_at_an_address_of_its_own_on_all_backends(self):
        with tempfile.TemporaryDirectory() as folder:
            for backend in ("native", "interpreter", "wasm", "direct-wasm"):
                if "wasm" in backend and not shutil.which("node"): continue
                with self.subTest(backend=backend), socket.socket() as first, socket.socket() as second, socket.socket() as own:
                    for one in (first, second): one.bind(("127.0.0.1", 0))
                    # It is free until the program has started: below the ports that the system gives to connections, so that none of them takes it.
                    for port in random.sample(range(20000, 32000), 100):
                        try: own.bind(("127.0.0.1", port))
                        except OSError: continue
                        break
                    names = [f"127.0.0.1:{one.getsockname()[1]}" for one in (first, second, own)]
                    own_address = own.getsockname()
                    own.close()
                    home = copied(Path(folder) / backend, "endpoints.crk", 'module applications.http_service.endpoints\n'
                                  f'pub const LOCAL: str = "{names[2]}"\npub const PEERS: [2]str = [2]str {{ "{names[0]}", "{names[1]}" }}\n')
                    host = subprocess.Popen([sys.executable, ROOT / "crank-stream", home / "listen.crk", "--backend", backend, "--network", "--clock",
                                             "--guest-listen", names[2], "--peer", names[0], "--also-peer", names[1], "--timeout", "120"],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    model = oracle.Service()
                    try:
                        for peer, case in ((first, put("a", b"[1]") + GET % b"/items/a"),
                                           (second, GET % b"/items" + chunked("b", b"[2]", [2, 2]) + b"GET /" + b"x" * 8192)):
                            self.connect(peer, own_address, host)
                            peer.sendall(case)
                            expected, _ = model.talk(case)
                            peer.shutdown(socket.SHUT_WR)
                            self.assertEqual(read_all(peer), expected)
                        self.assertEqual((host.wait(120), host.stdout.read(), host.stderr.read()), (0, b"", b""))
                    finally:
                        if host.poll() is None: host.kill()
                        host.communicate()


if __name__ == "__main__":
    unittest.main()
