"""core:server: one loop for thousands of connections behind crank-stream --listen (slices S1 and S2 of large-servers-design.md).

The cases are those of section 8 of the design. A case that needs a waiting client or a full table
never sleeps for it: it asks the service, or waits for what the kernel reports."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.test_listener import HOST, LOCAL, LONG, connect, crank_stream, has_ipv6, read_all, reset, said
from tools.connected_stream import _listen

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/server"
LINUX = sys.platform == "linux"
WINDOWS = sys.platform == "win32"
# The standard launcher accepts these hosts without the Windows experiment.
SERVER_HOSTS = {"linux", "darwin"}
SERVER_SUPPORTED = sys.platform in SERVER_HOSTS
# The fixtures wait up to 60 seconds; observable wakeups must arrive sooner.
WAKE_TIMEOUT = 10
NIGHTLY = os.environ.get("CRANK_NIGHTLY") == "1"
NO_GRANT = "open: the launcher granted no listener for a server"
HIDDEN = "variable: environment variable not set"
# As in tests/test_listener.py: one name twice, which no dictionary can hold.
TWICE = """
import ctypes, sys
program, first, second = (word.encode() for word in sys.argv[1:4])
words = (ctypes.c_char_p * 2)(program, None)
entries = (ctypes.c_char_p * 3)(b"CRANK_SERVE=" + first, b"CRANK_SERVE=" + second, None)
ctypes.CDLL(None, use_errno=True).execve(program, words, entries)
sys.exit(99)
"""

# What the program holds without a client: the standard streams, the door, the queue and the bell.
EMPTY = 6

BUILDS = {}
_folder = None


def compiled(name, *flags, memory_limit=None):
    """The program with the sanitizers, or with flags in place of them."""
    from crank_lang.backends.c.backend import CBackend
    folder = Path(_folder.name) / f"{name}-{len(BUILDS)}"
    folder.mkdir()
    emitter = CBackend(_listen.lowered(FIXTURES / f"{name}.crk")[0])
    emitter.memory_limit = memory_limit
    limit = f"#define UNI_MEMORY_LIMIT {memory_limit}ULL\n" if memory_limit else ""
    (folder / "program.c").write_text(limit + emitter.generate()[0])
    flags = flags or ("-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all")
    subprocess.run(["clang", "-std=c11", *flags, folder / "program.c", "-lm", "-o", folder / "program"], check=True)
    return folder / "program"


def setUpModule():
    """Build the fixtures once, with address and undefined-behaviour sanitizers."""
    global _folder
    if not SERVER_SUPPORTED or not shutil.which("clang"): return
    _folder = tempfile.TemporaryDirectory(prefix="crank-server-")
    for name in ("lines", "probe"): BUILDS[name] = compiled(name)
    if LINUX:
        for name in ("echo", "polls"): BUILDS[name] = compiled(name)
        BUILDS["plain"] = compiled("lines", "-O2")
        # Enough for the table and the clients of the tests, too little for one answer of 8 MB.
        BUILDS["bounded"] = compiled("lines", "-O2", memory_limit=8_000_000)


def tearDownModule():
    if _folder is not None: _folder.cleanup()


@contextmanager
def served(name, *arguments, places=8, ranges=("127.0.0.0/8",), local=LOCAL, text=None, before=None,
           environment=None, each=None, directory=None):
    """The built program behind a listener on a port of the system. Gives (child, port).
    before gets the port while the listener has no program yet: its clients wait at the door."""
    family, address, _ = _listen.local_endpoint(f"[{local}]:0" if ":" in local else f"{local}:0")
    with tempfile.TemporaryDirectory() as cwd, _listen.bound_listener(family, address, 0, places) as listener:
        port = listener.getsockname()[1]
        if text is None:
            text = _listen.grant_text(listener.fileno(), places, address, port, _listen.peer_ranges(list(ranges), address), each or places)
        if before is not None: before(port)
        child = _listen.start(BUILDS[name], [str(word) for word in arguments], directory or cwd, listener, text.format(fd=listener.fileno(), port=port),
                              _listen.SERVER_VARIABLE, stdout=subprocess.PIPE, **(environment or {}))
        with child:
            listener.close()
            try: yield child, port
            finally:
                if child.poll() is None: child.kill()
                child.stdout.close()
                if WINDOWS:
                    _listen.close_server_event(child)


def ask(peer, line):
    """Send one line and give the line that comes back."""
    peer.sendall(line + b"\n")
    return answer(peer)


def answer(peer):
    out = b""
    while not out.endswith(b"\n"):
        data = peer.recv(65536)
        if not data: raise AssertionError(f"ended after {out[:80]!r}")
        out += data
    return out[:-1]


def turns(peer):
    return int(ask(peer, b"turns"))


def descriptors(child):
    return len(os.listdir(f"/proc/{child.pid}/fd"))


def until(holds):
    """Wait for a state of the program that nobody reports. LONG is no measure, only the end of a test that failed."""
    end = time.monotonic() + LONG
    while not holds():
        if time.monotonic() > end: raise AssertionError("it never came to that")
        time.sleep(0.01)


def stopped(case, child, timeout=LONG):
    """Ask the program to stop and check that it exits cleanly."""
    if WINDOWS:
        case.assertIsNone(child.poll())
        case.assertEqual(_listen.ended(child, timeout), 0)
    else:
        child.send_signal(signal.SIGTERM)
    out, _ = child.communicate(timeout=timeout)
    case.assertEqual((child.returncode, out), (0, b""))


@contextmanager
def crowd(case, port, size):
    """So many connections at once, or a clear skip where the system does not allow them."""
    import resource
    needed = size + 200
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < needed: case.skipTest(f"needs {needed} open descriptors, the hard limit is {hard}")
    if soft != resource.RLIM_INFINITY and soft < needed:
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))
        case.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
    peers = []
    try:
        for _ in range(size): peers.append(connect(port))
        yield peers
    finally:
        for peer in peers: peer.close()


class Launcher(unittest.TestCase):
    """What crank-stream refuses before it binds anything."""
    GRANT = ("--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8", "--clock")

    def refused(self, *arguments, source=FIXTURES / "echo.crk"):
        done = crank_stream(*self.GRANT, *arguments, source)
        self.assertNotEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("listening on", done.stderr)
        return done.stderr

    def test_counts(self):
        maximum = 1_000_000 if LINUX else 512 if WINDOWS else 10_000
        for count in ("0", str(maximum + 1), "-1"):
            with self.subTest(count=count):
                self.assertIn(f"up to {maximum})", self.refused("--max-connections", count))
        # The table of core:listener still has eight places.
        self.assertIn("1 <= N <= 8 ", self.refused("--max-connections", "9", source=ROOT / "tests/fixtures/listener/echo-one.crk"))
        self.assertIn("--stop-timeout is for core:server", self.refused("--max-connections", "2", "--stop-timeout", "3", source=ROOT / "tests/fixtures/listener/echo-one.crk"))

    def test_the_limit_for_one_address(self):
        for count in ("0", "-1", "11"):
            with self.subTest(count=count): self.assertIn("--max-per-address N needs", self.refused("--max-connections", "10", "--max-per-address", count))
        self.assertIn("--max-per-address is for core:server", self.refused("--max-connections", "2", "--max-per-address", "1", source=ROOT / "tests/fixtures/listener/echo-one.crk"))
        if SERVER_SUPPORTED:
            for wide in ("0.0.0.0/0", "10.0.0.0/8", "127.0.0.0/7"):
                with self.subTest(wide=wide): self.assertIn("requires --max-per-address N", self.refused("--accept-from", wide, "--max-connections", "10"))

    def test_other_backends(self):
        for backend in ("interpreter", "wasm", "direct-wasm"):
            with self.subTest(backend=backend): self.assertIn(_listen.NATIVE_ONLY, self.refused("--max-connections", "9", "--backend", backend))

    def test_the_example_of_the_reference_is_the_one_that_runs(self):
        self.assertIn("```crk\n" + (FIXTURES / "echo.crk").read_text(encoding="utf-8").strip() + "\n```\n", (ROOT / "docs/reference/server.md").read_text(encoding="utf-8"))

    @unittest.skipIf(SERVER_SUPPORTED, "core:server runs here")
    def test_other_systems(self):
        self.assertIn("core:server runs on Linux and macOS only", self.refused("--max-connections", "9"))

    @unittest.skipUnless(LINUX, "needs Linux")
    def test_too_few_descriptors(self):
        done = subprocess.run(["sh", "-c", 'ulimit -n 500 && exec "$@"', "sh", sys.executable, HOST, *self.GRANT, "--max-connections", "1000", FIXTURES / "echo.crk"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LONG)
        self.assertEqual(done.returncode, 1)
        self.assertIn("--max-connections 1000 needs 1064 open descriptors, and the hard limit is 500", done.stderr)

    @unittest.skipUnless(LINUX, "needs Linux")
    def test_signals_at_any_point_of_a_launch(self):
        """While the program starts, while it runs, and again and again while it is being stopped: it is never left behind."""
        for stop_timeout, script, expected in (
                (None, "signal.pause()", -signal.SIGKILL),
                # It ends itself, with a status of its own. No signal.pause(): one that comes just before it is only noted, and it waits on.
                (LONG, "signal.signal(15, lambda *_: sys.exit(7)); print(flush=True)\nwhile True: time.sleep(0.01)", 7)):
            for early in (False, True):
                with self.subTest(stop_timeout=stop_timeout, early=early):
                    made, stops = [], _listen.Stops()
                    for number in (signal.SIGTERM, signal.SIGINT):
                        self.addCleanup(signal.signal, number, signal.signal(number, stops))

                    class Child(subprocess.Popen):
                        def wait(self, timeout=None):
                            # Python hears of a signal at its next step, so these come at each step of the end.
                            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGTERM): signal.raise_signal(number)
                            return super().wait(timeout)

                    def start(*_):
                        made.append(Child([sys.executable, "-c", "import signal, sys, time; " + script], stdout=subprocess.PIPE))
                        if stop_timeout: made[0].stdout.readline()
                        if early: signal.raise_signal(signal.SIGTERM)
                        return made[0]
                    status = None
                    with mock.patch.object(_listen, "start", start), socket.socket() as listener:
                        try: status = _listen.launch("program", [], ".", listener, "", None, stop_timeout=stop_timeout, stops=stops)
                        except SystemExit as ended: status = ended.code
                    first = signal.SIGTERM if early else signal.SIGINT
                    self.assertEqual((status, made[0].returncode), (7 if stop_timeout else 128 + first, expected))

    @unittest.skipUnless(LINUX, "needs Linux")
    def test_only_the_first_signal_ends_what_comes_before_the_program(self):
        stops = _listen.Stops()
        with self.assertRaises(SystemExit) as ended: stops(signal.SIGINT)
        self.assertEqual(ended.exception.code, 128 + signal.SIGINT)
        # The build folder is given back in peace.
        stops(signal.SIGTERM)

    def test_one_listener_for_one_module(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "both.crk"
            source.write_text('import "core:listener"\nimport "core:server"\nfn one(system: Host) -> i32 {\n'
                              '    let door = listener.open(move system) catch { return 1 }\n    listener.close(move door)\n    return 0\n}\n'
                              'fn main(system: Host) -> i32 {\n    mut heap = system_allocator()\n    if time.now(time.test_clock()) != time.now(time.test_clock()) { return one(move system) }\n'
                              '    let door = server.open(move system, mut heap) catch { return 1 }\n    server.close(move door)\n    return 0\n}\n')
            self.assertIn("core:listener or core:server, not both", self.refused("--max-connections", "2", source=source))


@contextmanager
def launched(case, *options, source=FIXTURES / "lines.crk", arguments=()):
    launcher = subprocess.Popen([sys.executable, HOST, "--listen", "127.0.0.1:0", "--accept-from", "127.0.0.0/8", "--max-connections", "300", "--clock",
                                 *options, source, "--", *arguments], stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        line = launcher.stderr.readline()
        found = re.fullmatch(r"crank-stream: listening on 127\.0\.0\.1:(\d+)\n", line)
        case.assertTrue(found, line)
        yield launcher, int(found.group(1))
    finally:
        if launcher.poll() is None: launcher.terminate()
        launcher.communicate(timeout=LONG)


@unittest.skipUnless(LINUX and shutil.which("clang"), "needs Linux and Clang")
class Launch(unittest.TestCase):
    """crank-stream itself, with a signal to it."""

    def test_the_example_of_the_design(self):
        with launched(self, source=FIXTURES / "echo.crk") as (launcher, port), crowd(self, port, 250) as peers:
            for at, peer in enumerate(peers): peer.sendall(b"%d\n" % at)
            self.assertEqual([answer(peer) for peer in peers], [b"%d" % at for at in range(250)])
            for peer in peers: peer.close()
            launcher.terminate()
            self.assertEqual((launcher.wait(timeout=LONG), launcher.stderr.read()), (0, ""))
            with self.assertRaises(OSError): socket.create_connection((LOCAL, port), timeout=5).close()

    def test_two_signals_at_the_same_moment(self):
        """The launcher finds both at once, as when it was not running for a while. The answer still goes out whole."""
        for pair in ((signal.SIGTERM, signal.SIGINT), (signal.SIGINT, signal.SIGTERM)):
            with self.subTest(pair=pair), launched(self, "--stop-timeout", str(LONG)) as (launcher, port), connect(port) as slow:
                slow.sendall(b"big 9000000\n")
                self.assertEqual(slow.recv(1), b"b")
                launcher.send_signal(signal.SIGSTOP)
                for number in pair: launcher.send_signal(number)
                launcher.send_signal(signal.SIGCONT)
                self.assertEqual(len(answer(slow)), 8999999)
                slow.close()
                self.assertEqual((launcher.wait(timeout=LONG), launcher.stderr.read()), (0, ""))

    def test_a_program_that_does_not_stop_is_killed(self):
        with launched(self, "--stop-timeout", "0.5") as (launcher, port), connect(port) as peer:
            ask(peer, b"x")
            launcher.terminate()
            self.assertEqual(launcher.wait(timeout=LONG), 128 + signal.SIGKILL)
            self.assertIn("did not stop within 0.5 s and was killed", launcher.stderr.read())
            self.assertIn(read_all(peer), (b"", None))


@unittest.skipUnless(LINUX and shutil.which("clang"), "needs Linux and Clang")
class Grant(unittest.TestCase):
    """What the runtime takes as a grant."""

    def test_the_variable_is_taken_and_hidden(self):
        with served("probe", places=10000) as (child, port): self.assertEqual((said(child), child.returncode), ([HIDDEN, "open: 10000"], 0))

    def test_without_the_grant_nothing_opens(self):
        for variable in (None, _listen.VARIABLE):
            with self.subTest(variable=variable), socket.create_server((LOCAL, 0)) as made:
                environment = {name: value for name, value in os.environ.items() if name not in (_listen.VARIABLE, _listen.SERVER_VARIABLE)}
                # The grant of core:listener is none for core:server.
                if variable: environment[variable] = f"1,{made.fileno()},8,{made.getsockname()[1]},127.0.0.1,127.0.0.0/8"
                done = subprocess.run([BUILDS["probe"]], stdin=subprocess.DEVNULL, capture_output=True, timeout=LONG, env=environment, pass_fds=(made.fileno(),))
                self.assertEqual((done.returncode, done.stdout.decode().splitlines()), (3, [HIDDEN, NO_GRANT]))

    def test_a_forged_variable_grants_nothing(self):
        good = "2,{fd},8,8,{port},127.0.0.1,127.0.0.0/8"
        forged = {
            "another version": "1,{fd},8,{port},127.0.0.1,127.0.0.0/8",
            "no place": "2,{fd},0,8,{port},127.0.0.1,127.0.0.0/8",
            "too many places": "2,{fd},1000001,8,{port},127.0.0.1,127.0.0.0/8",
            "no place for one address": "2,{fd},8,0,{port},127.0.0.1,127.0.0.0/8",
            "more for one address than all": "2,{fd},8,9,{port},127.0.0.1,127.0.0.0/8",
            "no limit for one address": "2,{fd},8,{port},127.0.0.1,127.0.0.0/8",
            "another port": "2,{fd},8,8,1,127.0.0.1,127.0.0.0/8",
            "another address": "2,{fd},8,8,{port},127.0.0.2,127.0.0.0/8",
            "no range": "2,{fd},8,8,{port},127.0.0.1",
            "a range of the other family": "2,{fd},8,8,{port},127.0.0.1,::/0",
            "a prefix too long": "2,{fd},8,8,{port},127.0.0.1,127.0.0.0/33",
            "nine ranges": "2,{fd},8,8,{port},127.0.0.1" + ",127.0.0.0/8" * 9,
            "more text": good + ",",
            "a second grant": good + ";" + good,
            "a sign": "2,+{fd},8,8,{port},127.0.0.1,127.0.0.0/8",
            "a blank": " " + good,
            "a standard stream": "2,1,8,8,{port},127.0.0.1,127.0.0.0/8",
            "no descriptor": "2,999,8,8,{port},127.0.0.1,127.0.0.0/8",
            "a number too large": "2,{fd},99999999999999999999,8,{port},127.0.0.1,127.0.0.0/8",
            "too long": good + " " * 512,
            "nothing": "",
        }
        for case, text in forged.items():
            with self.subTest(case=case), served("probe", text=text) as (child, port):
                self.assertEqual((said(child), child.returncode), ([HIDDEN, NO_GRANT], 3))
        with served("probe", text=good) as (child, port): self.assertEqual((said(child)[-1], child.returncode), ("open: 8", 0))

    def test_a_repeated_variable_grants_nothing(self):
        with socket.create_server((LOCAL, 0)) as made:
            good = f"2,{made.fileno()},8,8,{made.getsockname()[1]},127.0.0.1,127.0.0.0/8"
            for first, second in ((good, good), (good, ""), ("", good)):
                with self.subTest(first=bool(first), second=bool(second)):
                    done = subprocess.run([sys.executable, "-I", "-c", TWICE, BUILDS["probe"], first, second], stdin=subprocess.DEVNULL,
                                          capture_output=True, timeout=LONG, pass_fds=(made.fileno(),))
                    self.assertEqual(done.stdout.decode().splitlines(), [HIDDEN, NO_GRANT], done.stderr)

    def test_no_memory_for_the_table(self):
        """The error of the allocator comes out of open, and the clients at the door are refused, not left waiting."""
        with served("probe", "small", places=1000) as (child, port):
            self.assertEqual((said(child), child.returncode), ([HIDDEN, "open: allocation failed"], 0))
        # The memory limit of a build counts the table.
        BUILDS["tiny"] = compiled("lines", "-O2", memory_limit=300_000)
        with served("tiny", places=10000) as (child, port): self.assertEqual((said(child), child.returncode), (["open: allocation failed"], 3))

    @unittest.skipUnless(shutil.which("nm"), "requires nm")
    def test_a_built_program_cannot_open_a_socket(self):
        listed = subprocess.run(["nm", "-u", BUILDS["plain"]], capture_output=True, text=True, check=True).stdout
        wanted = {line.split()[-1].split("@")[0] for line in listed.splitlines() if line.strip()}
        self.assertIn("accept4", wanted)
        self.assertEqual(wanted & {"socket", "socketpair", "bind", "listen", "connect", "sendto", "sendmsg", "getaddrinfo"}, set())


class _Readiness:
    """Shared readiness, deadline, disconnect and peer-name checks."""

    def probed(self, question, clients, places, *, replacement=False):
        """What the probe says to this question, and what each client got."""
        peers = []

        def queued(port):
            for i in range(clients):
                peer = connect(port)
                peers.append(peer)
                if replacement and i == clients - 1:
                    # EOF keeps the replacement readable for a stale watch.
                    # Unread data can make Winsock reset before delivering its reply.
                    peer.shutdown(socket.SHUT_WR)
                else:
                    peer.sendall(b"here")

        try:
            with served("probe", question, places=places, before=queued) as (child, _):
                lines = said(child)
                self.assertEqual(child.returncode, 0, lines)
                self.assertEqual(lines[:2], [HIDDEN, f"open: {places}"])
                return lines[2:], [read_all(peer) for peer in peers]
        finally:
            for peer in peers: peer.close()

    def test_accepted_socket_policy_and_readback(self):
        # Compare with an actual accept on this host. Listener option
        # inheritance need not agree across Winsock, Linux and macOS.
        family, address, _ = _listen.local_endpoint(f"{LOCAL}:0")
        with _listen.bound_listener(family, address, 0, 2) as listener:
            listener.settimeout(LONG)
            with connect(listener.getsockname()[1]), listener.accept()[0] as peer:
                defaults = " ".join(str(bool(peer.getsockopt(level, option))).lower() for level, option in (
                    (socket.IPPROTO_TCP, socket.TCP_NODELAY), (socket.SOL_SOCKET, socket.SO_KEEPALIVE)))
        with ExitStack() as peers:
            def queued(port):
                for _ in range(5):
                    peers.enter_context(connect(port))

            with served("probe", "options", places=2, before=queued) as (child, _):
                lines = said(child)
                self.assertEqual(child.returncode, 0, lines)
                self.assertEqual(lines, [
                    HIDDEN, "open: 2", f"plain: {defaults}", f"default: {defaults}",
                    "enabled: true true", f"other: {defaults}", "delay: false true", "disabled: false false",
                    "reused: true", "fresh: true false", "stale reads: true true", "stale writes: true true",
                    "unchanged: true false", "opposite: false true", f"restored: {defaults}", "open: 0",
                ])

    def test_an_old_event_of_the_same_list_does_nothing(self):
        gone = "the name is not that of an open connection"
        lines, got = self.probed("stale", 3, 4, replacement=True)
        self.assertEqual(lines, ["same place: true open: 1", f"old read: {gone}", f"old write: {gone}", f"old finish: {gone}", f"old address: {gone}",
                                 f"nobody: {gone}", "events: 0", "third write: 2"])
        self.assertEqual(got[2], b"in")
        self.assertTrue(all(one in (b"", None) for one in got[:2]), got)

    def test_read_write_and_expiry_merge_before_reuse(self):
        lines, got = self.probed("combined", 2, 1, replacement=True)
        self.assertEqual(lines, ["replacement: 2"])
        self.assertEqual(got[1], b"ok")

    def test_both_directions_make_progress_with_one_entry(self):
        lines, _ = self.probed("fair", 3, 3)
        self.assertEqual(len(lines), 3, lines)
        for line in lines:
            label, reads, writes = line.split()
            self.assertEqual(label, "turns:")
            self.assertGreater(min(int(reads), int(writes)), 0, lines)

    def test_buffered_eof_preserves_the_reply(self):
        payload = b"x" * 32768 + b"\n"

        def queued(port):
            nonlocal first
            first = connect(port)
            self.addCleanup(first.close)
            first.settimeout(WAKE_TIMEOUT)
            first.sendall(payload)
            first.shutdown(socket.SHUT_WR)

        first = None
        with served("lines", places=1, before=queued) as (child, port):
            self.assertEqual(read_all(first), payload)
            with connect(port) as second:
                self.assertEqual(ask(second, b"next"), b"next")
            stopped(self, child, timeout=WAKE_TIMEOUT)

    def test_partial_writes_drain_before_eof_with_one_event_per_turn(self):
        # The runtime sends at most 64 KiB at a time. Even with unlimited
        # socket space the newline needs a third write. Leave the first
        # answer unread while another peer uses the only event slot.
        size = 2 * 65536
        with served("lines", 60000, 1, places=2) as (child, port), connect(port) as other:
            other.settimeout(WAKE_TIMEOUT)
            with connect(port) as slow:
                slow.settimeout(WAKE_TIMEOUT)
                before = turns(slow)
                slow.sendall(b"big %d\ntail\n" % size)
                slow.shutdown(socket.SHUT_WR)
                self.assertEqual(slow.recv(1), b"b")
                self.assertEqual(ask(other, b"still here"), b"still here")
                # A reset after the last byte must not count as orderly EOF.
                remaining = b"".join(iter(lambda: slow.recv(65536), b""))
                self.assertEqual(remaining, b"b" * (size - 1) + b"\ntail\n")
                # Three sends on the first peer, one echo and this query.
                self.assertGreaterEqual(turns(other) - before, 5)
            with connect(port) as next_peer:
                self.assertEqual(ask(next_peer, b"reused"), b"reused")
            other.close()
            stopped(self, child, timeout=WAKE_TIMEOUT)

    def test_deadlines_agree_with_a_plain_list(self):
        self.assertEqual(self.probed("deadlines", 64, 64)[0], ["reported: true open: 40", "all ended"])

    def test_a_list_of_one_and_an_empty_list(self):
        self.assertEqual(self.probed("short", 3, 8)[0], ["empty list: the system cannot wait for the connections", "all three reported"])

    def test_wait_wakes_for_connections_data_and_stop(self):
        with served("lines", 60000, 64, 0, places=2) as (child, port), connect(port) as first:
            first.settimeout(WAKE_TIMEOUT)
            self.assertEqual(ask(first, b"first"), b"first")
            with connect(port) as later:
                later.settimeout(WAKE_TIMEOUT)
                self.assertEqual(ask(later, b"later"), b"later")
                self.assertEqual(ask(first, b"again"), b"again")
                stopped(self, child, timeout=WAKE_TIMEOUT)
                self.assertEqual(read_all(first), b"")
                self.assertEqual(read_all(later), b"")

    def test_disconnect_releases_the_only_place(self):
        for disconnect in ("eof", "reset"):
            with self.subTest(disconnect=disconnect), served("lines", places=1) as (child, port), connect(port) as first:
                first.settimeout(WAKE_TIMEOUT)
                self.assertEqual(ask(first, b"first"), b"first")
                with connect(port) as later:
                    later.settimeout(WAKE_TIMEOUT)
                    later.sendall(b"later\n")
                    if disconnect == "eof":
                        first.shutdown(socket.SHUT_WR)
                        self.assertEqual(read_all(first), b"")
                    else:
                        reset(first)
                    self.assertEqual(answer(later), b"later")
                stopped(self, child, timeout=WAKE_TIMEOUT)


@unittest.skipUnless(SERVER_SUPPORTED and shutil.which("clang"), "needs a native core:server host and Clang")
class ServerContract(_Readiness, unittest.TestCase):
    """The shared checks plus POSIX limits and signals."""

    def test_largest_table_with_three_live_peers(self):
        """Check the maximum allocation and grant. Only the scale trial fills every slot."""
        places = 1_000_000 if LINUX else 10_000
        # The table and deadlines take 52 bytes per slot, the echo fixture 18.
        # Allow room for the event list, arguments and allocator bookkeeping.
        BUILDS["scale"] = compiled("scale", "-O2", memory_limit=80_000_000)
        with served("scale", 1_500_000, 256, 200, places=places) as (child, port):
            with connect(port) as first, connect(port) as second, connect(port) as third:
                payload = bytes(range(256)) * 4 + b"tail"
                first.sendall(payload)
                first.shutdown(socket.SHUT_WR)
                self.assertEqual(ask(second, b"s1000000-999999"), b"s1000000-999999")
                self.assertEqual(ask(third, b"independent"), b"independent")
                self.assertEqual(read_all(first), payload)
                self.assertEqual(ask(second, b"still here"), b"still here")
                stopped(self, child, timeout=WAKE_TIMEOUT)
                self.assertEqual(read_all(third), b"")

    def test_silent_clients_on_every_place_end_at_their_deadline(self):
        with served("lines", 2000, places=100) as (child, port):
            start = time.monotonic()
            with crowd(self, port, 100) as silent, crowd(self, port, 100) as later:
                for peer in silent + later: peer.settimeout(WAKE_TIMEOUT)
                for at, peer in enumerate(later): peer.sendall(b"%d\n" % at)
                self.assertEqual([read_all(peer) for peer in silent], [b""] * 100)
                self.assertGreater(time.monotonic() - start, 2)
                self.assertEqual([answer(peer) for peer in later], [b"%d" % at for at in range(100)])
            stopped(self, child)

    def test_a_full_table_does_not_make_the_loop_spin(self):
        with served("lines", places=2) as (child, port), connect(port) as first, connect(port) as second:
            ask(first, b"x")
            ask(second, b"x")
            with connect(port) as third:
                third.sendall(b"third\n")
                before = turns(first)
                for _ in range(300): ask(second, b"x")
                self.assertLessEqual(turns(first) - before, 700)
                second.close()
                self.assertEqual(answer(third), b"third")
            first.close()
            stopped(self, child)

    def test_two_signals_and_an_answer_on_its_way(self):
        """Nothing of the answer is lost, nobody new gets in, and the exit is clean long before the program is killed."""
        with launched(self, "--stop-timeout", str(LONG)) as (launcher, port), connect(port) as slow, connect(port) as half:
            slow.sendall(b"big 9000000\n")
            self.assertEqual(slow.recv(1), b"b")
            ask(half, b"x")
            half.sendall(b"a line that beg")
            launcher.send_signal(signal.SIGTERM)

            def shut():
                try: socket.create_connection((LOCAL, port), timeout=LONG).close()
                except ConnectionRefusedError: return True
                except ConnectionResetError: pass
                return False
            until(shut)
            launcher.send_signal(signal.SIGINT)
            launcher.send_signal(signal.SIGTERM)
            half.sendall(b"an\n")
            self.assertEqual(answer(half), b"a line that began")
            self.assertEqual(len(answer(slow)), 8999999)
            slow.close()
            half.close()
            self.assertEqual((launcher.wait(timeout=LONG), launcher.stderr.read()), (0, ""))


@unittest.skipUnless(WINDOWS and shutil.which("clang"), "needs Windows and Clang")
class WindowsContract(_Readiness, unittest.TestCase):
    """The experimental Winsock server with a real launcher socket and stop event."""

    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="crank-server-")
        cls.addClassCleanup(scratch.cleanup)
        for name, source in (("probe", FIXTURES / "probe.crk"), ("lines", FIXTURES / "lines.crk"),
                             ("http", ROOT / "applications/http_service/main.crk")):
            typed, _ = _listen.lowered(source)
            BUILDS[name] = _listen.built(typed, Path(scratch.name) / name)
            cls.addClassCleanup(BUILDS.pop, name)

    def test_largest_grant_and_bounded_allocation(self):
        with served("probe", places=512) as (child, _):
            self.assertEqual((said(child), child.returncode), ([HIDDEN, "open: 512"], 0))
        with served("probe", "small", places=512) as (child, _):
            self.assertEqual((said(child), child.returncode), ([HIDDEN, "open: allocation failed"], 0))

    def test_quota_releases_on_disconnect(self):
        with served("lines", 60000, 1, 0, places=2, each=1) as (child, port):
            with connect(port) as first:
                first.settimeout(WAKE_TIMEOUT)
                self.assertEqual(ask(first, b"who"), b"127.0.0.1")
                with connect(port) as excess:
                    excess.settimeout(WAKE_TIMEOUT)
                    self.assertIn(read_all(excess), (b"", None))
                self.assertEqual(ask(first, b"still here"), b"still here")
                first.shutdown(socket.SHUT_WR)
                self.assertEqual(first.recv(1), b"")
            with connect(port) as replacement:
                replacement.settimeout(WAKE_TIMEOUT)
                self.assertEqual(ask(replacement, b"new"), b"new")
            stopped(self, child, WAKE_TIMEOUT)

    def test_idle_deadline_releases_a_full_table(self):
        # A queued connection has to wait for the silent peer's deadline.
        with served("lines", 1000, 1, 0, places=1) as (child, port), connect(port) as first:
            first.settimeout(WAKE_TIMEOUT)
            self.assertEqual(ask(first, b"first"), b"first")
            with connect(port) as queued:
                queued.settimeout(WAKE_TIMEOUT)
                queued.sendall(b"queued\n")
                self.assertEqual(first.recv(1), b"")
                self.assertEqual(answer(queued), b"queued")
            stopped(self, child, WAKE_TIMEOUT)

    def test_launch_timeout_wakes_wait_and_releases_event(self):
        family, address, _ = _listen.local_endpoint("127.0.0.1:0")
        ranges = _listen.peer_ranges(["127.0.0.0/8"], address)
        start = _listen.start
        children = []

        def observe(*args, **kwargs):
            child = start(*args, **kwargs)
            children.append(child)
            return child

        with tempfile.TemporaryDirectory() as cwd, _listen.bound_listener(family, address, 0, 2) as listener:
            text = _listen.grant_text(listener.fileno(), 2, address, listener.getsockname()[1], ranges, 2)
            with mock.patch.object(_listen, "start", observe), self.assertRaises(subprocess.TimeoutExpired):
                _listen.launch(BUILDS["lines"], [], cwd, listener, text, 0.5,
                               _listen.SERVER_VARIABLE, WAKE_TIMEOUT)
        child, = children
        self.assertEqual(child.returncode, 0)
        self.assertIsNone(child._crank_server_event)

    def test_http_pipeline_and_restart(self):
        from applications.http_service.oracle import Service
        from tests.test_http_service import GET, MAGIC, put
        from tests.test_kv import record

        model = Service()
        get = GET % b"/items/a"
        with tempfile.TemporaryDirectory() as folder:
            for request in (put("a", b"[1]") + get, get):
                with served("http", "--clients", 1, directory=folder) as (child, port):
                    with connect(port) as peer:
                        peer.settimeout(WAKE_TIMEOUT)
                        peer.sendall(request)
                        peer.shutdown(socket.SHUT_WR)
                        self.assertEqual(read_all(peer), model.talk(request)[0])
                    self.assertEqual((said(child), child.returncode), ([], 0))
                self.assertEqual((Path(folder) / "items/items.kv").read_bytes(), MAGIC + record(b"a", b"[1]"))


@unittest.skipUnless(LINUX and shutil.which("clang"), "needs Linux loopback aliases and /proc")
class LinuxQuota(unittest.TestCase):
    def test_indexed_quota_collisions_and_failed_accepts(self):
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "indexed"
            subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-g", "-fsanitize=address,undefined",
                            "-fno-sanitize-recover=all", "-DUNI_SERVE_INDEXED_QUOTA", "-I", ROOT / "runtime/c",
                            ROOT / "tests/support/server-table.c", "-o", probe], check=True)
            done = subprocess.run([probe], capture_output=True, text=True, timeout=LONG)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_only_the_departing_address_can_refill_its_quota(self):
        BUILDS["indexed"] = compiled("lines", "-O1", "-g", "-DUNI_SERVE_INDEXED_QUOTA",
                                     "-fsanitize=address,undefined", "-fno-sanitize-recover=all")
        for program in ("lines", "indexed"):
            with self.subTest(program=program):
                self.check_quota(program)

    def check_quota(self, program):
        # Five live clients and a spare place. An excess connection must be
        # rejected by the address limit, never queued behind a full table.
        with served(program, 60000, places=6, each=2) as (child, port):
            def dial(address):
                return socket.create_connection((LOCAL, port), timeout=WAKE_TIMEOUT, source_address=(address, 0))

            def refused(address):
                with dial(address) as extra:
                    try:
                        extra.sendall(b"excess\n")
                        self.assertEqual(extra.recv(1), b"")
                    except ConnectionError:
                        pass

            with ExitStack() as stack:
                def admit(address):
                    peer = stack.enter_context(dial(address))
                    self.assertEqual(ask(peer, b"who"), address.encode())
                    return peer

                other = admit(LOCAL)
                addresses = ("127.0.0.2", "127.0.0.3")
                peers = {address: [admit(address), admit(address)] for address in addresses}
                for turn in range(8):
                    leaving, full = addresses if turn % 2 == 0 else addresses[::-1]
                    # Exercise both decrementing a count and removing its last entry.
                    released = 1 if turn % 4 < 2 else 2
                    for _ in range(released): peers[leaving].pop(0).close()
                    until(lambda: descriptors(child) == EMPTY + 5 - released)
                    refused(full)
                    for _ in range(released): peers[leaving].append(admit(leaving))
                    refused(leaving)
                    for number, peer in enumerate([other, *peers[full], *peers[leaving]]):
                        tag = b"%d-%d" % (turn, number)
                        self.assertEqual(ask(peer, tag), tag)
                    until(lambda: descriptors(child) == EMPTY + 5)
            until(lambda: descriptors(child) == EMPTY)
            stopped(self, child)


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("clang"), "needs macOS and Clang")
class MacOSQueue(unittest.TestCase):
    def test_filter_failures_stale_names_and_wakeup(self):
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "queue"
            subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-g", "-fsanitize=address,undefined",
                            "-fno-sanitize-recover=all", "-I", ROOT / "runtime/c",
                            ROOT / "tests/support/server-kqueue.c", "-o", probe], check=True)
            done = subprocess.run([probe], capture_output=True, text=True, timeout=LONG)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


@unittest.skipUnless(LINUX and shutil.which("clang"), "needs Linux and Clang")
class Names(unittest.TestCase):
    """Checks for the Linux C runtime below the public server API."""

    def test_second_option_failure_releases_the_only_place(self):
        BUILDS["rollback"] = compiled("probe", "-O1", "-g", "-fsanitize=address,undefined",
                                      "-fno-sanitize-recover=all", "-Wl,--wrap=setsockopt",
                                      ROOT / "tests/support/server-options.c")
        with ExitStack() as peers:
            def queued(port):
                for _ in range(3):
                    peers.enter_context(connect(port))

            with served("rollback", "rollback", places=1, before=queued) as (child, _):
                lines = said(child)
                self.assertEqual(child.returncode, 0, lines)
                self.assertEqual(lines, [HIDDEN, "open: 1", "failed: Error.UnsupportedOption open: 0",
                                         "failed: Error.OptionFailed open: 0", "retry: true true"])

    def test_the_runtime_checks_names_and_tables_itself(self):
        """What core:server never does: another turn, another table, a system that fails."""
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "table"
            subprocess.run(["clang", "-std=c11", "-Wall", "-Werror", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-I", ROOT / "runtime/c",
                            ROOT / "tests/support/server-table.c", "-o", probe], check=True)
            done = subprocess.run([probe], capture_output=True, text=True, timeout=LONG)
            self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, "all held"), done.stdout + done.stderr)


@unittest.skipUnless(LINUX and shutil.which("clang"), "needs Linux and Clang")
class Service(unittest.TestCase):
    """The attack cases of the design against a service of lines."""

    def test_a_byte_now_and_then_gives_no_more_time(self):
        with served("lines", 1000) as (child, port), connect(port) as peer, connect(port) as other:
            start = time.monotonic()
            with self.assertRaises(ConnectionError):
                while True:
                    peer.sendall(b"x")
                    # The other one starts a line of its own each time, and stays.
                    self.assertEqual(ask(other, b"here"), b"here")
                    time.sleep(0.02)
            self.assertGreater(time.monotonic() - start, 1)
            other.close()
            stopped(self, child)

    def test_a_client_that_reads_nothing_is_not_read(self):
        """Its answers stay under one block; its sending stops in TCP."""
        def peak(): return int(re.search(r"VmHWM:\s+(\d+)", Path(f"/proc/{child.pid}/status").read_text())[1])
        with served("plain") as (child, port), connect(port) as greedy, connect(port) as other:
            ask(other, b"x" * 60000)
            before = peak()
            greedy.settimeout(1)
            with self.assertRaises(TimeoutError):
                for _ in range(4000): greedy.sendall(b"y" * 49999 + b"\n")
            self.assertEqual(ask(other, b"still here"), b"still here")
            self.assertLess(peak() - before, 2000)
            for _ in range(100): turns(other)
            first = turns(other)
            for _ in range(100): turns(other)
            # The client that takes nothing gives the loop no turn of its own.
            self.assertLess(turns(other) - first, 300)
            greedy.close()
            other.close()
            stopped(self, child)

    def test_clients_that_reset_lose_no_place(self):
        """Resets are at the door before the program runs, come while it runs, and in the middle of a line."""
        def leave(port, size=300):
            for turn in range(size):
                peer = connect(port)
                if turn % 3: peer.sendall(b"gone\n" if turn % 3 == 1 else b"go")
                reset(peer)
        with served("lines", places=20, before=lambda port: leave(port, 60)) as (child, port):
            with connect(port) as peer: self.assertEqual(ask(peer, b"here"), b"here")
            until(lambda: descriptors(child) == EMPTY)
            storms = [threading.Thread(target=leave, args=(port,)) for _ in range(4)]
            for storm in storms: storm.start()
            for storm in storms: storm.join()
            with crowd(self, port, 20) as peers:
                for at, peer in enumerate(peers): peer.sendall(b"%d\n" % at)
                self.assertEqual([answer(peer) for peer in peers], [b"%d" % at for at in range(20)])
                self.assertEqual(descriptors(child), EMPTY + 20)
            until(lambda: descriptors(child) == EMPTY)
            stopped(self, child)

    def fair(self, size):
        """One client always has bytes ready; size others have one line each, all there before the next turn."""
        with served("lines", places=size + 2) as (child, port), connect(port) as busy, connect(port) as clock, crowd(self, port, size) as peers:
            for peer in peers: ask(peer, b"here")
            stop = threading.Event()

            def flood():
                try:
                    while not stop.is_set(): busy.sendall(b"more\n" * 2000)
                    busy.shutdown(socket.SHUT_WR)
                except OSError: pass
            sender, taker = threading.Thread(target=flood), threading.Thread(target=read_all, args=(busy,))
            sender.start()
            taker.start()
            try:
                before = turns(clock)
                child.send_signal(signal.SIGSTOP)
                for peer in peers: peer.sendall(b"turns\n")
                child.send_signal(signal.SIGCONT)
                last = max(int(answer(peer)) for peer in peers)
            finally:
                child.send_signal(signal.SIGCONT)
                stop.set()
                sender.join()
                taker.join()
            return last - before, turns(clock)

    def test_a_busy_client_holds_nobody_up(self):
        """The list of the loop has 64 entries, so 1,000 clients need 16 turns. Turns between the question and the stop come on top."""
        needed, _ = self.fair(1000)
        self.assertGreaterEqual(needed, 1000 // 64)
        self.assertLess(needed, 2000)

    def test_no_descriptor_left(self):
        """The door rests, the loop does not spin, and the clients at the door get in when others leave."""
        import resource
        with served("lines", places=1000) as (child, port), connect(port) as first:
            ask(first, b"x")
            resource.prlimit(child.pid, resource.RLIMIT_NOFILE, (descriptors(child) + 10, 1064))
            with crowd(self, port, 40) as peers:
                for at, peer in enumerate(peers): peer.sendall(b"%d\n" % at)
                self.assertEqual([answer(peer) for peer in peers[:10]], [b"%d" % at for at in range(10)])
                start, before = time.monotonic(), turns(first)
                for _ in range(300): ask(first, b"x")
                # It looks at the door again ten times a second, each time in two turns.
                self.assertLessEqual(turns(first) - before, 700 + 40 * (time.monotonic() - start))
                for at, peer in enumerate(peers):
                    if at >= 10: self.assertEqual(answer(peer), b"%d" % at)
                    peer.close()
            first.close()
            stopped(self, child)

    def test_descriptors_that_come_back_without_a_drop(self):
        import resource
        with served("lines", places=1000) as (child, port), connect(port) as first:
            ask(first, b"x")
            # Zero prevents new descriptors even if an inherited descriptor left a gap.
            # Existing sockets still work. Restore the original limit for the retry.
            limits = resource.prlimit(child.pid, resource.RLIMIT_NOFILE)
            resource.prlimit(child.pid, resource.RLIMIT_NOFILE, (0, limits[1]))
            with connect(port) as second:
                second.sendall(b"second\n")
                before = turns(first)
                until(lambda: turns(first) > before + 5)
                resource.prlimit(child.pid, resource.RLIMIT_NOFILE, limits)
                self.assertEqual(answer(second), b"second")

    def test_a_program_that_always_asks_at_the_door_hears_it_again(self):
        """It calls accept in every turn, which must not put off the time at which the door is looked at again."""
        import resource
        with served("polls", places=100) as (child, port), connect(port) as first:
            first.sendall(b"x")
            self.assertEqual(first.recv(1), b"x")
            # The open count can include transient files and is not the next free fd.
            limits = resource.prlimit(child.pid, resource.RLIMIT_NOFILE)
            resource.prlimit(child.pid, resource.RLIMIT_NOFILE, (0, limits[1]))
            with connect(port) as second:
                second.sendall(b"y")
                second.setblocking(False)

                def answered():
                    first.sendall(b"x")
                    first.recv(1)
                    try: return second.recv(1) == b"y"
                    except BlockingIOError: return False
                for _ in range(50): self.assertFalse(answered())
                resource.prlimit(child.pid, resource.RLIMIT_NOFILE, limits)
                until(answered)
            first.close()
            stopped(self, child)

    def test_a_peer_outside_the_range_gets_nothing(self):
        with served("lines", ranges=("10.0.0.0/8", "127.0.0.2/32"), places=2) as (child, port):
            for _ in range(40):
                with connect(port) as peer:
                    try: peer.sendall(b"let me in\n")
                    except ConnectionError: pass
                    self.assertIn(read_all(peer), (b"", None))
            with socket.create_connection((LOCAL, port), timeout=LONG, source_address=("127.0.0.2", 0)) as peer:
                self.assertEqual(ask(peer, b"who"), b"127.0.0.2")
            stopped(self, child)

    def test_one_address_cannot_take_every_place(self):
        """What is beyond its limit is closed before a byte is read; other addresses get in, and it gets in again when one of its own leaves."""
        with served("lines", places=20, each=5) as (child, port):
            def come(address): return socket.create_connection((LOCAL, port), timeout=LONG, source_address=(address, 0))
            with come("127.0.0.2") as other, crowd(self, port, 5) as peers:
                self.assertEqual(ask(other, b"who"), b"127.0.0.2")
                for peer in peers: self.assertEqual(ask(peer, b"who"), b"127.0.0.1")
                for _ in range(40):
                    with connect(port) as late:
                        try: late.sendall(b"let me in\n")
                        except ConnectionError: pass
                        self.assertIn(read_all(late), (b"", None))
                for number in range(3, 10):
                    with come(f"127.0.0.{number}") as one: self.assertEqual(ask(one, b"here"), b"here")
                self.assertEqual(ask(other, b"here"), b"here")
                peers[2].close()
                until(lambda: descriptors(child) == EMPTY + 5)
                with connect(port) as again: self.assertEqual(ask(again, b"here"), b"here")
            stopped(self, child)

    @unittest.skipUnless(has_ipv6(), "requires ::1")
    def test_ipv6(self):
        with served("lines", local="::1", ranges=("::1/128",)) as (child, port):
            with connect(port, "::1") as peer: self.assertEqual(ask(peer, b"who"), b"::1")
            stopped(self, child)

    def test_our_side_ends_first(self):
        with served("lines") as (child, port):
            with connect(port) as peer:
                self.assertEqual(ask(peer, b"bye"), b"bye")
                self.assertEqual(peer.recv(1), b"")
                # The connection is still open for the client, whose bytes meet no reset.
                for _ in range(20): peer.sendall(b"more" * 1000)
                other = connect(port)
                ask(other, b"x")
                self.assertGreaterEqual(descriptors(child), EMPTY + 1)
                other.close()
            stopped(self, child)

    def test_a_client_that_needs_too_much_memory_ends_alone(self):
        with served("bounded", places=100) as (child, port), connect(port) as other:
            ask(other, b"x")
            for _ in range(5):
                with connect(port) as peer:
                    peer.sendall(b"big 8000000\n")
                    self.assertIn(read_all(peer), (b"", None))
                self.assertEqual(ask(other, b"here"), b"here")
            other.close()
            stopped(self, child)

    def together(self, size):
        """size clients at once, every one served, silent, and served again."""
        with served("lines", places=size) as (child, port):
            with crowd(self, port, size) as peers:
                for turn in range(3):
                    for at, peer in enumerate(peers): peer.sendall(b"%d-%d\n" % (turn, at))
                    self.assertEqual([answer(peer) for peer in peers], [b"%d-%d" % (turn, at) for at in range(size)])
                self.assertEqual(descriptors(child), EMPTY + size)
                # Many leave at once, in no order of their places, and as many come.
                for peer in peers[::3]: reset(peer)
                peers[::3] = [connect(port) for _ in peers[::3]]
                for at, peer in enumerate(peers): peer.sendall(b"%d\n" % at)
                self.assertEqual([answer(peer) for peer in peers], [b"%d" % at for at in range(size)])
            until(lambda: descriptors(child) == EMPTY)
            stopped(self, child)

    def test_a_thousand_at_once(self):
        self.together(1000)

    @unittest.skipUnless(NIGHTLY, "the nightly run sets CRANK_NIGHTLY=1")
    def test_five_thousand_at_once(self):
        self.together(5000)
        needed, _ = self.fair(4998)
        self.assertLess(needed, 10000)


@unittest.skipUnless(LINUX and shutil.which("clang"), "needs Linux and Clang")
class ServerWork(unittest.TestCase):
    def test_ready_peer_gets_a_turn_beside_a_pipeline_and_idle_peers(self):
        # A one-event list makes the turn bound independent of elapsed time.
        with served("lines", 60000, 1, places=9) as (child, port), crowd(self, port, 9) as peers:
            busy, probe, clock, *idle = peers
            for peer in idle + [busy, probe]:
                self.assertEqual(ask(peer, b"here"), b"here")
            before = turns(clock)
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
            child.send_signal(signal.SIGSTOP)
            try:
                status = Path(f"/proc/{child.pid}/status")
                until(lambda: re.search(r"^State:\s+T", status.read_text(), re.MULTILINE))
                # Several reads even if every read takes the fixture's full 64 KiB.
                busy.sendall(b"more\n" * 46000)
                probe.sendall(b"turns\n")
            finally:
                child.send_signal(signal.SIGCONT)
            needed = int(answer(probe)) - before
            self.assertGreaterEqual(needed, 1)
            # Resuming can interrupt epoll_wait. Allow that empty turn and one
            # turn for the first reader, followed by the probe's own turn.
            self.assertLessEqual(needed, 3)
            for peer in peers:
                peer.close()
            stopped(self, child)


class Backends(unittest.TestCase):
    """Where no server exists the program learns it, the same way everywhere."""

    def said_on(self, backend, *flags):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "open.crk"
            source.write_text('import "core:server"\nfn main(system: Host) -> i32 {\n    mut heap = system_allocator()\n'
                              '    let door = server.open(move system, mut heap) catch |why| {\n        print(error_message(why))\n        return 3\n    }\n'
                              '    server.close(move door)\n    return 0\n}\n')
            done = subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", backend, *flags, source], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LONG)
        return done.returncode, done.stdout.splitlines()[:1]

    ABSENT = (3, ["this backend cannot hold a server"])

    def test_the_interpreter(self): self.assertEqual(self.said_on("interpreter"), self.ABSENT)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_direct_wasm(self): self.assertEqual(self.said_on("direct-wasm"), self.ABSENT)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "requires Clang and Node")
    def test_clang_wasm(self): self.assertEqual(self.said_on("wasm"), self.ABSENT)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_native_without_the_launcher(self):
        self.assertEqual(self.said_on("native"), (3, [NO_GRANT.removeprefix("open: ")]) if SERVER_SUPPORTED else self.ABSENT)

    def test_a_build_with_fixed_connections_has_no_server(self):
        from crank_lang.backends.c.backend import CBackend
        plain = CBackend(_listen.lowered(FIXTURES / "echo.crk")[0]).generate()[0]
        self.assertIn("uni_serve_start(void)", plain)
        emitter = CBackend(_listen.lowered(FIXTURES / "echo.crk")[0])
        emitter._network_grants = (100,)
        fixed = emitter.generate()[0]
        self.assertNotIn("uni_serve_start(void)", fixed)
        self.assertIn("reads -5 as NoBackend", fixed)

    def test_wasi_is_refused_at_the_import(self):
        from crank_lang.frontend.frontend import Fault
        from crank_lang.frontend.modules import compile_path
        from crank_lang.frontend.target_files import require_target
        checker = compile_path(FIXTURES / "echo.crk", target="wasm")[1]
        require_target(checker, "wasm")
        for options in ({"wasi": True}, {"wasi": True, "wasi_socket": "grants"}, {"component": True}, {"profile": "freestanding"}):
            with self.subTest(options=options), self.assertRaises(Fault) as refused: require_target(checker, "wasm", **options)
            self.assertEqual(refused.exception.diagnostic.code, "E209")
            self.assertIn("core:server", str(refused.exception))

    def test_the_permissions_of_the_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder).resolve() / "open.crk"
            source.write_text('import "core:server"\nfn main(system: Host) -> server.Error!void {\n    mut heap = system_allocator()\n'
                              '    let door = try server.open(move system, mut heap)\n    server.close(move door)\n}\n')
            self.assertEqual(_listen.lowered(source)[1], {"listen", "clock"})
        self.assertEqual(_listen.lowered(FIXTURES / "echo.crk")[1], {"listen", "clock", "network"})

    def test_effects_name_listen_and_network(self):
        done = subprocess.run([sys.executable, ROOT / "crank", "effects", FIXTURES / "echo.crk"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LONG)
        self.assertEqual(done.returncode, 0, done.stderr)
        for name in ("listen", "network"): self.assertRegex(done.stdout, rf'"{name}": \[\s*"main"')


if __name__ == "__main__":
    unittest.main()
