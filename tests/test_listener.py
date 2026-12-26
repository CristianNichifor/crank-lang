"""core:listener and crank-stream --listen: the launcher binds, the program accepts (slices L1 and L2)."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

from tools.connected_stream import _listen

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/listener"
HOST = ROOT / "crank-stream"
LOCAL = "127.0.0.1"
LONG = 120
NOT_GRANTED = "open: no connected stream granted"
# What a child process started by the program can see of the grant.
CHILD = textwrap.dedent("""\
    import os, stat
    print("child variable:", "CRANK_LISTEN" in os.environ)
    found = []
    for number in range(3, 64) if os.name == "posix" else ():
        try: found.append(number) if stat.S_ISSOCK(os.fstat(number).st_mode) else None
        except OSError: pass
    print("child sockets:", found, flush=True)
""")
# Start a program with the same variable twice in its environment, which no dictionary can hold.
TWICE = textwrap.dedent("""\
    import ctypes, sys
    program, first, second = (word.encode() for word in sys.argv[1:4])
    words = (ctypes.c_char_p * 2)(program, None)
    entries = (ctypes.c_char_p * 3)(b"CRANK_LISTEN=" + first, b"CRANK_LISTEN=" + second, None)
    ctypes.CDLL(None, use_errno=True).execve(program, words, entries)
    sys.exit(99)
""")

BUILDS = {}
_folder = None


def setUpModule():
    """Each program is built once: nothing of a grant is compiled in, so one binary serves every test."""
    global _folder
    if not shutil.which("clang"): return
    _folder = tempfile.TemporaryDirectory(prefix="crank-listener-")
    for name in ("echo-one", "echo-many", "probe"):
        typed, _ = _listen.lowered(FIXTURES / f"{name}.crk")
        BUILDS[name] = _listen.built(typed, Path(_folder.name) / name)


def tearDownModule():
    if _folder is not None: _folder.cleanup()


def has_ipv6():
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe: probe.bind(("::1", 0))
    except OSError: return False
    return True


@contextmanager
def served(name, *arguments, places=8, ranges=("127.0.0.0/8",), local=LOCAL, text=None, capture=True, before=None):
    """The built program behind a listener on a port of the system. Gives (child, port).
    before gets the port while the listener has no program yet: its clients wait at the door."""
    family, address, _ = _listen.local_endpoint(f"[{local}]:0" if ":" in local else f"{local}:0")
    with tempfile.TemporaryDirectory() as cwd, _listen.bound_listener(family, address, 0) as listener:
        port = listener.getsockname()[1]
        if text is None:
            text = _listen.grant_text(listener.fileno(), places, address, port, _listen.peer_ranges(list(ranges), address))
        options = {"stdout": subprocess.PIPE} if capture else {}
        if before is not None: before(port)
        child = _listen.start(BUILDS[name], list(arguments), cwd, listener, text.format(fd=listener.fileno(), port=port), **options)
        with child:
            listener.close()
            try: yield child, port
            finally:
                if child.poll() is None: child.kill()
                if child.stdout is not None: child.stdout.close()


def said(child):
    """The lines of a program that has to end by itself."""
    try: out, _ = child.communicate(timeout=LONG)
    except subprocess.TimeoutExpired:
        child.kill()
        raise
    return out.decode().splitlines()


def connect(port, local=LOCAL):
    peer = socket.create_connection((local, port), timeout=LONG)
    peer.settimeout(LONG)
    return peer


def read_all(peer):
    """What the peer gets until the other side ends, or None when the connection is reset instead."""
    out = b""
    while True:
        try: data = peer.recv(65536)
        except ConnectionError: return None if not out else out
        if not data: return out
        out += data


def exchange(peer, data):
    """Send data, end the sending side and give what comes back."""
    got = []
    reader = threading.Thread(target=lambda: got.append(read_all(peer)))
    reader.start()
    try:
        peer.sendall(data)
        peer.shutdown(socket.SHUT_WR)
    except OSError: pass
    reader.join()
    return got[0]


def reset(peer):
    """End the connection with a reset."""
    peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0" if os.name != "nt" else b"\1\0\0\0")
    peer.close()


def crank_stream(*arguments, timeout=LONG):
    return subprocess.run([sys.executable, HOST, *map(str, arguments)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


class Launcher(unittest.TestCase):
    """What crank-stream refuses before it binds anything."""
    GRANT = ("--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8", "--max-connections", "2", "--clock")

    def refused(self, *arguments, source=FIXTURES / "echo-one.crk"):
        done = crank_stream(*arguments, source)
        self.assertNotEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("listening on", done.stderr)
        return done.stderr

    @unittest.skipIf(os.name == "nt", "a signal ends a process at once on Windows")
    def test_no_signal_leaves_the_program_behind(self):
        """One comes while the program starts, or several at each step of its end."""
        for early in (False, True):
            with self.subTest(early=early):
                made, stops = [], _listen.Stops()
                for number in (signal.SIGTERM, signal.SIGINT): self.addCleanup(signal.signal, number, signal.signal(number, stops))

                class Child(subprocess.Popen):
                    def wait(self, timeout=None):
                        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGTERM): signal.raise_signal(number)
                        return super().wait(timeout)

                def start(*_):
                    made.append(Child([sys.executable, "-c", "import signal; signal.pause()"]))
                    if early: signal.raise_signal(signal.SIGTERM)
                    return made[0]
                with mock.patch.object(_listen, "start", start), socket.socket() as listener, self.assertRaises(SystemExit) as ended:
                    _listen.launch("program", [], ".", listener, "", None, stops=stops)
                self.assertEqual((ended.exception.code, made[0].returncode), (128 + (signal.SIGTERM if early else signal.SIGINT), -signal.SIGKILL))

    def test_no_default_range_and_no_default_count(self):
        self.assertIn("anyone must be typed as 0.0.0.0/0", self.refused("--listen", "127.0.0.1:0", "--max-connections", "2"))
        self.assertIn("--max-connections N with 1 <= N <= 8", self.refused("--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8"))
        for count in ("0", "9", "-1"):
            with self.subTest(count=count):
                self.assertIn("--max-connections", self.refused("--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8", "--max-connections", count))

    def test_other_backends_are_refused_with_one_message(self):
        for backend in ("interpreter", "wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                self.assertIn(_listen.NATIVE_ONLY, self.refused(*self.GRANT, "--backend", backend))

    def test_addresses_and_ranges(self):
        v4, v6 = _listen.local_endpoint("127.0.0.1:0")[1], _listen.local_endpoint("[::1]:8080")[1]
        for text in ("0.0.0.0:80", "[::]:80", "localhost:80", "127.0.0.1", "127.0.0.1:65536", "127.0.0.1:080", "[::ffff:127.0.0.1]:80", "[fe80::1%eth0]:80"):
            with self.subTest(local=text), self.assertRaises(ValueError): _listen.local_endpoint(text)
        self.assertEqual([str(found) for found in _listen.peer_ranges(["10.1.2.3/8", "0.0.0.0/0"], v4)], ["10.0.0.0/8", "0.0.0.0/0"])
        self.assertEqual([str(found) for found in _listen.peer_ranges(["::/0", "fe80::1/10"], v6)], ["::/0", "fe80::/10"])
        refused = (([], v4), (["127.0.0.1"], v4), (["127.0.0.0/33"], v4), (["::/0"], v4), (["::ffff:127.0.0.0/104"], v4), (["0.0.0.0/0"], v6),
                   (["::ffff:10.0.0.0/104"], v6), (["::ffff:0:0/96"], v6), (["10.0.0.0/8"] * 9, v4), (["any"], v4))
        for texts, address in refused:
            with self.subTest(ranges=texts[:2], family=address.version), self.assertRaises(ValueError): _listen.peer_ranges(texts, address)

    def test_only_the_words_before_the_program_arguments_choose_the_mode(self):
        self.assertTrue(_listen.asked(["--listen", "127.0.0.1:0", "a.crk"]))
        self.assertTrue(_listen.asked(["a.crk", "--listen=127.0.0.1:0", "--", "x"]))
        self.assertFalse(_listen.asked(["a.crk", "--peer", "127.0.0.1:9", "--", "--listen"]))
        self.assertEqual(_listen.own_arguments(["a.crk", "--", "--", "-x"]), (["a.crk"], ["--", "-x"]))

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_a_program_gets_only_what_was_granted(self):
        self.assertIn("forbidden effects: clock", self.refused(*self.GRANT[:-1]))
        self.assertIn("forbidden effects: env, process", self.refused(*self.GRANT, source=FIXTURES / "probe.crk"))
        self.assertIn("requires a program using core:listener", self.refused(*self.GRANT, source=ROOT / "tools/connected_stream/reverse.crk"))
        self.assertIn("not an existing folder", self.refused(*self.GRANT, "--files", FIXTURES / "none"))


@unittest.skipUnless(shutil.which("clang"), "requires Clang")
class Grant(unittest.TestCase):
    """What the runtime takes as a grant, and what a program and its children see of it."""

    def test_without_the_grant_nothing_opens(self):
        with tempfile.TemporaryDirectory() as cwd:
            done = subprocess.run([BUILDS["probe"], "stale"], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=LONG,
                                  env={name: value for name, value in os.environ.items() if name != _listen.VARIABLE})
        self.assertEqual((done.returncode, done.stdout.decode().splitlines()), (3, ["variable: environment variable not set", NOT_GRANTED]))

    def test_the_variable_is_hidden_from_the_program(self):
        with served("probe") as (child, port):
            self.assertEqual(said(child), ["variable: environment variable not set", "open: granted"])
            self.assertEqual(child.returncode, 0)

    @unittest.skipUnless(os.name == "posix", "the child reports its descriptors, which a Windows process cannot list")
    def test_a_child_process_gets_neither_the_variable_nor_the_socket(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "child.py"
            script.write_text(CHILD)
            with served("probe", "child", sys.executable, str(script)) as (child, port):
                lines = said(child)
        self.assertEqual(lines, ["variable: environment variable not set", "child variable: False", "child sockets: []", "child status: 0", "open: granted"])

    def test_a_forged_variable_grants_nothing(self):
        good = "1,{fd},8,{port},127.0.0.1,127.0.0.0/8"
        forged = {
            "another version": "2,{fd},8,{port},127.0.0.1,127.0.0.0/8",
            "no place": "1,{fd},0,{port},127.0.0.1,127.0.0.0/8",
            "too many places": "1,{fd},9,{port},127.0.0.1,127.0.0.0/8",
            "another port": "1,{fd},8,1,127.0.0.1,127.0.0.0/8",
            "another address": "1,{fd},8,{port},127.0.0.2,127.0.0.0/8",
            "another family": "1,{fd},8,{port},::1,::1/128",
            "no range": "1,{fd},8,{port},127.0.0.1",
            "an empty range": "1,{fd},8,{port},127.0.0.1,",
            "a range of the other family": "1,{fd},8,{port},127.0.0.1,::/0",
            "IPv4 inside IPv6": "1,{fd},8,{port},127.0.0.1,::ffff:127.0.0.0/104",
            "a prefix too long": "1,{fd},8,{port},127.0.0.1,127.0.0.0/33",
            "no prefix length": "1,{fd},8,{port},127.0.0.1,127.0.0.0",
            "nine ranges": "1,{fd},8,{port},127.0.0.1" + ",127.0.0.0/8" * 9,
            "more text": good + ",",
            "more text after a range": good + "x",
            "a second grant behind the first": good + ";" + good,
            "a sign": "1,+{fd},8,{port},127.0.0.1,127.0.0.0/8",
            "a blank": " " + good,
            "a leading zero": "1,0{fd},8,{port},127.0.0.1,127.0.0.0/8",
            "a standard stream": "1,1,8,{port},127.0.0.1,127.0.0.0/8",
            "no descriptor": "1,999,8,{port},127.0.0.1,127.0.0.0/8",
            "a number too large": "1,99999999999999999999,8,{port},127.0.0.1,127.0.0.0/8",
            "too long": good + ",127.0.0.0/8" * 2 + " " * 512,
            "nothing": "",
        }
        # There the launcher writes the handle of its pipe in place of a descriptor.
        if os.name == "nt":
            for case in ("a standard stream", "no descriptor", "a leading zero", "a sign", "a number too large"): del forged[case]
        for case, text in forged.items():
            with self.subTest(case=case), served("probe", text=text) as (child, port):
                self.assertEqual((said(child)[-1], child.returncode), (NOT_GRANTED, 3))
        with served("probe", text=good) as (child, port):
            self.assertEqual((said(child)[-1], child.returncode), ("open: granted", 0))

    @unittest.skipUnless(os.name == "posix", "descriptors are passed by number on POSIX only")
    def test_only_a_listening_tcp_socket_on_the_address_is_taken(self):
        """The variable is honest about the address; the descriptor it names is something else."""
        def answer(made):
            with tempfile.TemporaryDirectory() as cwd:
                number, port = made.fileno(), made.getsockname()[1] if isinstance(made, socket.socket) else 9
                done = subprocess.run([BUILDS["probe"]], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=LONG, pass_fds=(number,),
                                      env={**os.environ, _listen.VARIABLE: f"1,{number},8,{port},127.0.0.1,127.0.0.0/8"})
            return done.stdout.decode().splitlines()[-1]
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bound:
            bound.bind((LOCAL, 0))
            # Darwin may refuse the question; there such a socket fails at its first accept.
            if sys.platform == "linux": self.assertEqual(answer(bound), NOT_GRANTED, "bound, not listening")
            bound.listen(1)
            self.assertEqual(answer(bound), "open: granted")
            with socket.create_connection(bound.getsockname()) as connected:
                self.assertEqual(answer(connected), NOT_GRANTED, "a connection")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagrams:
            datagrams.bind((LOCAL, 0))
            self.assertEqual(answer(datagrams), NOT_GRANTED, "UDP")
        with tempfile.TemporaryFile() as plain:
            self.assertEqual(answer(plain), NOT_GRANTED, "a file")

    @unittest.skipUnless(os.name == "posix", "the runtime is compiled alone with the system's own headers")
    def test_ranges_hold_peers_of_their_family_alone(self):
        """The rule itself, without a socket: a listener for all addresses is not bound here."""
        cases = (("4", ["10.0.0.0/8", "127.0.0.1/32"], {"10.255.0.1": "in", "11.0.0.1": "out", "127.0.0.1": "in", "127.0.0.2": "out",
                                                         "::1": "out", "::ffff:10.0.0.1": "out", "::10.0.0.1": "out"}),
                 ("4", ["0.0.0.0/0"], {"203.0.113.9": "in", "::": "out", "::ffff:203.0.113.9": "out"}),
                 ("4", ["192.168.4.0/23"], {"192.168.5.255": "in", "192.168.6.0": "out", "192.168.3.255": "out"}),
                 ("6", ["::/0"], {"2001:db8::1": "in", "::1": "in", "10.0.0.1": "out", "::ffff:10.0.0.1": "out", "::ffff:0.0.0.0": "out"}),
                 ("6", ["fe80::/10", "2001:db8:0:1::/65"], {"febf::1": "in", "fec0::1": "out", "2001:db8:0:1:7fff::": "in", "2001:db8:0:1:8000::": "out"}))
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "ranges"
            subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-I", ROOT / "runtime/c", ROOT / "tests/support/listener-ranges.c", "-o", probe], check=True)
            for width, ranges, peers in cases:
                with self.subTest(ranges=ranges):
                    done = subprocess.run([probe, width, *ranges, "--", *peers], capture_output=True, text=True, timeout=LONG)
                    self.assertEqual(dict(line.split() for line in done.stdout.splitlines()), peers, done.returncode)

    @unittest.skipUnless(os.name == "posix", "the runtime is compiled alone with the system's own headers")
    def test_places_and_socket_checks_hold_without_the_library(self):
        """What core:listener never asks for: a second token, a keep without a token, a close that fails, errors of accept."""
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "places"
            for system in ([], ["-DWITHOUT_SO_PROTOCOL"]):
                with self.subTest(system=system):
                    subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", *system, "-I", ROOT / "runtime/c", ROOT / "tests/support/listener-places.c",
                                    "-o", probe], check=True)
                    done = subprocess.run([probe], capture_output=True, text=True, timeout=LONG)
                    self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, "all held"), done.stdout)

    @unittest.skipUnless(os.name == "posix", "an environment with one name twice is made with execve")
    def test_a_repeated_variable_grants_nothing(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as made, tempfile.TemporaryDirectory() as cwd:
            made.bind((LOCAL, 0))
            made.listen(1)
            good = f"1,{made.fileno()},8,{made.getsockname()[1]},127.0.0.1,127.0.0.0/8"
            for first, second, expected in ((good, good, NOT_GRANTED), (good, "", NOT_GRANTED), ("", good, NOT_GRANTED)):
                with self.subTest(first=bool(first), second=bool(second)):
                    done = subprocess.run([sys.executable, "-I", "-c", TWICE, BUILDS["probe"], first, second], cwd=cwd, stdin=subprocess.DEVNULL,
                                          capture_output=True, timeout=LONG, pass_fds=(made.fileno(),))
                    self.assertEqual(done.stdout.decode().splitlines(), ["variable: environment variable not set", expected], done.stderr)

    @unittest.skipUnless(shutil.which("nm") and os.name == "posix", "requires nm")
    def test_a_built_program_cannot_open_a_socket(self):
        for name in ("echo-one", "echo-many"):
            with self.subTest(program=name):
                listed = subprocess.run(["nm", "-u", BUILDS[name]], capture_output=True, text=True, check=True).stdout
                wanted = {line.split()[-1].lstrip("_").split("@")[0] for line in listed.splitlines() if line.strip()}
                self.assertIn("accept", wanted)
                self.assertEqual(wanted & {"socket", "socketpair", "bind", "listen", "connect", "accept4", "sendto", "sendmsg", "getaddrinfo"}, set())


@unittest.skipUnless(shutil.which("clang"), "requires Clang")
class Peers(unittest.TestCase):
    """Who gets in, how many, and what a name of the table is worth."""

    def test_a_peer_outside_the_range_never_reaches_the_program(self):
        with served("echo-many", "once", ranges=("10.0.0.0/8", "192.168.0.0/16")) as (child, port):
            for _ in range(20):
                with connect(port) as peer:
                    # Nothing is given back: the runtime closed the connection before the program saw it.
                    self.assertIn(exchange(peer, b"let me in"), (b"", None))
            self.assertEqual(child.wait(timeout=LONG), 0)
        with served("echo-many", "once", ranges=("10.0.0.0/8", "127.0.0.1/32")) as (child, port):
            with connect(port) as peer: self.assertEqual(exchange(peer, b"let me in"), b"let me in")

    @unittest.skipUnless(has_ipv6(), "requires ::1")
    def test_ipv6_ranges(self):
        with served("echo-many", "once", local="::1", ranges=("fe80::/10", "::2/128")) as (child, port):
            with connect(port, "::1") as peer: self.assertIn(exchange(peer, b"six"), (b"", None))
        with served("echo-many", "once", local="::1", ranges=("::1/128",)) as (child, port):
            with connect(port, "::1") as peer: self.assertEqual(exchange(peer, b"six"), b"six")

    def test_at_most_n_connections(self):
        with served("probe", "full", places=2) as (child, port):
            peers = [connect(port) for _ in range(3)]
            try:
                lines = said(child)
                self.assertEqual(lines[1:], ["open: granted", "capacity: 2", "third: container full", "third after a close: 0"])
                # Closing the listener ended the two it kept; the third had got its answer first.
                self.assertEqual(sorted(read_all(peer) or b"" for peer in peers), [b"", b"", b"in"])
            finally:
                for peer in peers: peer.close()

    def test_a_stale_or_invented_name_is_gone(self):
        with served("probe", "stale", places=4) as (child, port):
            peers = [connect(port) for _ in range(3)]
            try:
                gone = "the name is not that of a connection the listener keeps"
                self.assertEqual(said(child)[1:], ["open: granted", f"second close: {gone}", "places: 0 1 0", f"old read: {gone}", f"old write: {gone}",
                                                   f"old release: {gone}", f"nobody: {gone}", "third: wrote 1"])
                # The old name closed nothing and wrote nothing: the client in its place got only its own byte.
                self.assertEqual([read_all(peer) for peer in peers], [b"", b"", b"x"])
            finally:
                for peer in peers: peer.close()

    def test_a_released_connection_is_a_token_again(self):
        with served("probe", "release") as (child, port):
            with connect(port) as peer:
                self.assertEqual(said(child)[1:], ["open: granted", "token: wrote", "old name: the name is not that of a connection the listener keeps"])
                self.assertEqual(read_all(peer), b"token")

    def test_a_name_cannot_be_made_and_a_second_listener_cannot_be_opened(self):
        """So a name of another listener cannot exist: the host is used up by the first open."""
        cases = {"E206": 'import "core:listener"\nfn main() { let made = listener.Peer { slot: 0, turn: 0 } }\n',
                 "E160": 'import "core:listener"\nfn main(system: Host) -> listener.Error!void {\nlet a = try listener.open(move system)\n'
                         'listener.close(move a)\nlet b = try listener.open(move system)\nlistener.close(move b)\n}\n',
                 "E331": 'import "core:listener"\nfn main(system: Host) -> listener.Error!void {\nlet a = try listener.open(move system)\n}\n'}
        with tempfile.TemporaryDirectory() as folder:
            for code, source in cases.items():
                with self.subTest(code=code):
                    path = Path(folder) / f"{code}.crk"
                    path.write_text(source)
                    done = subprocess.run([sys.executable, ROOT / "crank", "check", path], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LONG)
                    self.assertIn(f"error[{code}]", done.stdout + done.stderr)


@unittest.skipUnless(shutil.which("clang"), "requires Clang")
class Service(unittest.TestCase):
    """The two programs of the design under load: no wrong byte, no place and no descriptor lost."""

    def descriptors(self, child):
        return sorted(os.listdir(f"/proc/{child.pid}/fd"))

    def test_one_at_a_time_through_the_launcher(self):
        """crank-stream itself, with a folder and arguments: 2,000 clients in turn, then four at once."""
        with tempfile.TemporaryDirectory() as data:
            launcher = subprocess.Popen([sys.executable, HOST, "--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8", "--max-connections", "4",
                                         "--clock", "--files", data, FIXTURES / "echo-one.crk", "--", "once"],
                                        stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            try:
                line = launcher.stderr.readline()
                found = re.fullmatch(r"crank-stream: listening on 127\.0\.0\.1:(\d+)\n", line)
                self.assertTrue(found, line)
                port = int(found.group(1))
                for turn in range(2000):
                    data_sent = bytes((turn + at) % 251 for at in range(1 + turn * 37 % 3000))
                    with connect(port) as peer: self.assertEqual(exchange(peer, data_sent), data_sent, turn)
                peers = [connect(port) for _ in range(4)]
                try: self.assertEqual([exchange(peer, b"%d" % at) for at, peer in enumerate(peers)], [b"0", b"1", b"2", b"3"])
                finally:
                    for peer in peers: peer.close()
                self.assertEqual(launcher.wait(timeout=LONG), 0, launcher.stderr.read())
                # The program had the only listener: after its end nobody answers at the port.
                with self.assertRaises(OSError): socket.create_connection((LOCAL, port), timeout=5).close()
            finally:
                if launcher.poll() is None: launcher.kill()
                launcher.wait()
                launcher.stderr.close()

    def test_clients_that_left_before_they_were_accepted(self):
        """Forty resets are in the queue before the program runs, forty more come while it does."""
        def leave(port):
            for turn in range(40):
                peer = connect(port)
                if turn % 2: peer.sendall(b"gone")
                reset(peer)
        with served("echo-many", "once", places=2, before=leave, capture=False) as (child, port):
            with connect(port) as peer: self.assertEqual(exchange(peer, b"here"), b"here")
            leave(port)
            with connect(port) as peer: self.assertEqual(exchange(peer, b"still here"), b"still here")
            self.assertEqual(child.wait(timeout=LONG), 0)

    def test_silent_and_half_closed_clients_keep_no_place(self):
        """The program's five seconds end those that say nothing, take nothing or closed their side alone."""
        with served("echo-many", "once", places=3, capture=False) as (child, port):
            silent, greedy = connect(port), connect(port)
            try:
                # It never reads its answers: the program stops reading it once they no longer fit.
                greedy.settimeout(0.5)
                with self.assertRaises(TimeoutError):
                    while True: greedy.sendall(bytes(65536))
                # The third place goes on serving meanwhile.
                for turn in range(50):
                    with connect(port) as peer: self.assertEqual(exchange(peer, b"%d" % turn), b"%d" % turn)
                self.assertEqual(read_all(silent) or b"", b"")
                # Both places are back: three at once are served.
                peers = [connect(port) for _ in range(3)]
                try:
                    for peer in peers: peer.sendall(b"all")
                    self.assertEqual([peer.recv(8) for peer in peers], [b"all"] * 3)
                finally:
                    for peer in peers: peer.close()
            finally:
                silent.close()
                greedy.close()
            self.assertEqual(child.wait(timeout=LONG), 0)

    def test_many_at_once_in_one_loop(self):
        """3,900 clients from 30 threads on 8 places; some are cut off in the middle."""
        bad, most = [], [0]
        with served("echo-many", "once", capture=False) as (child, port):
            def clients(seed):
                for turn in range(130):
                    try:
                        data = bytes((seed + turn + at) % 251 for at in range(1 + (seed * 37 + turn * 101) % 5000))
                        with connect(port) as peer:
                            if (seed + turn) % 13 == 0:
                                # Leave in the middle, with a reset: the place must come back.
                                peer.sendall(data[:7])
                                reset(peer)
                                continue
                            got = exchange(peer, data)
                            if got != data: bad.append((seed, turn, None if got is None else len(got), len(data)))
                    except OSError as why: bad.append((seed, turn, repr(why)))
                    if sys.platform == "linux" and turn % 16 == 0:
                        try: most[0] = max(most[0], len(self.descriptors(child)))
                        except OSError: pass
            # After its first client the program has started for certain, and the end of that client is its close.
            with connect(port) as peer: self.assertEqual(exchange(peer, b"first"), b"first")
            before = self.descriptors(child) if sys.platform == "linux" else None
            threads = [threading.Thread(target=clients, args=(seed,)) for seed in range(30)]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            self.assertEqual(bad, [])
            # No place was lost: eight at once are all served together.
            peers = [connect(port) for _ in range(8)]
            try:
                for at, peer in enumerate(peers): peer.sendall(b"%d" % at)
                self.assertEqual([peer.recv(8) for peer in peers], [b"%d" % at for at in range(8)])
                if before is not None:
                    # Never more than the eight places, and every descriptor is closed on exec.
                    self.assertLessEqual(most[0], len(before) + 8)
                    for number in set(self.descriptors(child)) - {"0", "1", "2"}:
                        flags = int(re.search(r"flags:\s+(\d+)", Path(f"/proc/{child.pid}/fdinfo/{number}").read_text()).group(1), 8)
                        self.assertTrue(flags & os.O_CLOEXEC, number)
            finally:
                for peer in peers: peer.close()
            if before is not None:
                for _ in range(40):
                    if self.descriptors(child) == before: break
                    threading.Event().wait(0.05)
                self.assertEqual(self.descriptors(child), before)
            self.assertEqual(child.wait(timeout=LONG), 0)


class Backends(unittest.TestCase):
    """Where no listener exists the program learns it, the same way everywhere."""

    def run_on(self, backend):
        return subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", backend, FIXTURES / "echo-one.crk"], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=LONG, env={name: value for name, value in os.environ.items() if name != _listen.VARIABLE})

    def test_the_interpreter_says_unavailable(self):
        self.assertEqual(self.run_on("interpreter").returncode, 7)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_direct_wasm_says_unavailable(self):
        self.assertEqual(self.run_on("direct-wasm").returncode, 7)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "requires Clang and Node")
    def test_clang_wasm_says_unavailable(self):
        self.assertEqual(self.run_on("wasm").returncode, 7)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_native_without_the_launcher_is_not_granted(self):
        self.assertEqual(self.run_on("native").returncode, 3)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_a_build_with_fixed_connections_has_no_listener(self):
        """Connections that are compiled in and a listener do not go together: such a build says ListenerUnavailable."""
        from crank_lang.backends.c.backend import CBackend
        plain = CBackend(_listen.lowered(FIXTURES / "echo-one.crk")[0]).generate()[0]
        self.assertIn("uni_listen_start(void)", plain)
        emitter = CBackend(_listen.lowered(FIXTURES / "echo-one.crk")[0])
        emitter._network_grants = (100,)
        fixed = emitter.generate()[0]
        self.assertNotIn("uni_listen_start(void)", fixed)
        self.assertIn("return -5;", fixed)


class Tools(unittest.TestCase):
    """The tools that list permissions and effects name listen."""

    def test_effects_and_fix_permissions_show_listen(self):
        done = subprocess.run([sys.executable, ROOT / "crank", "effects", FIXTURES / "echo-many.crk"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LONG)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout, r'"listen": \[\s*"main"')
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            shutil.copy(FIXTURES / "echo-many.crk", entry)
            done = subprocess.run([sys.executable, ROOT / "crank", "fix", "permissions", entry], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LONG)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertRegex((Path(folder) / "crank.toml").read_text(), r'project = \[.*"network", "listen"')


if __name__ == "__main__":
    unittest.main()
