"""crank-stream --direct (tools/connected_stream/_direct.py): the program gets the sockets that the launcher connected."""
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
SECONDS = 120
PROGRAM = '''import "core:dir"
import "core:host"
import "core:net"
import "core:path"

error Error { include net.TransferError }

fn line(connection: mut net.GrantedConnection, clock: time.Clock) -> Error!void {
    mut into = [4]u8 { repeat 0 }
    mut have: usize = 0
    let stop = net.cancel_signal()
    try net.read_exact_grant_suspending(mut connection, mut into, mut have, ref stop, clock, time.now(clock) + time.from_seconds(20))
    print(view(into))
}

fn main(system: host.Host) -> i32 {
    mut heap = system_allocator()
    let clock = time.monotonic(system)
    let words = os.args(system, mut heap) catch return 9
    print(words.len)
    let name = path.parse(mut heap, "note.txt") catch return 9
    let note = dir.read_file(system.files, mut heap, name) catch return 8
    print(view(note))
    mut grants = net.take_grants(move system)
    mut first = net.claim_grant(mut grants, 0) catch return 7
    defer net.discard_grant(move first)
    mut second = net.claim_grant(mut grants, 1) catch return 6
    defer net.discard_grant(move second)
    if (net.try_write_grant(mut first, "one") catch 0) != 3 { return 5 }
    if (net.try_write_grant(mut second, "two") catch 0) != 3 { return 5 }
    line(mut second, clock) catch return 4
    line(mut first, clock) catch return 4
    return 42
}
'''


@unittest.skipUnless(sys.platform in ('linux', 'darwin') and shutil.which('clang'), 'needs Linux or macOS and clang')
class DirectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve()

    def write(self, name, text):
        (self.path / name).write_text(text, encoding='utf-8')
        return self.path / name

    def launch(self, *words):
        done = subprocess.run([sys.executable, ROOT / 'crank-stream', '--direct', *map(str, words)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=SECONDS)
        return done.returncode, done.stdout, done.stderr

    def server(self, answer):
        """The address of a listener that takes one client; got has what the client wrote first."""
        listener = socket.create_server(('127.0.0.1', 0))
        listener.settimeout(20)
        got = []

        def serve():
            try:
                with listener, listener.accept()[0] as peer:
                    peer.settimeout(SECONDS)
                    got.append(peer.recv(100))
                    peer.sendall(answer)
                    while peer.recv(100): pass
            except OSError: pass
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, SECONDS)
        self.addCleanup(listener.close)
        return '127.0.0.1:%d' % listener.getsockname()[1], got

    def test_the_slots_the_files_the_arguments_and_the_status(self):
        source = self.write('main.crk', PROGRAM)
        self.write('note.txt', 'a note')
        (one, first), (two, second) = self.server(b'1st!'), self.server(b'2nd!')
        self.assertEqual(self.launch('--connect', one, '--connect', two, '--clock', '--files', self.path, source, '--', 'a', '--direct', 'c'),
                         (42, ''.join(f'{text}\n' for text in (13, list(b'a note'), list(b'2nd!'), list(b'1st!'))), ''))
        self.assertEqual((first, second), ([b'one'], [b'two']))

    def test_what_was_not_granted_is_refused_before_a_connection(self):
        source = self.write('main.crk', PROGRAM)
        plain = self.write('plain.crk', 'fn main() { print(1) }\n')
        for words, source, said in ((('--clock',), source, 'forbidden effects: files'), (('--files', self.path), source, 'forbidden effects: clock'),
                                    ((), plain, 'requires a program using core:net')):
            with self.subTest(words=words):
                with socket.create_server(('127.0.0.1', 0)) as listener:
                    listener.settimeout(0.05)
                    code, out, err = self.launch('--connect', '127.0.0.1:%d' % listener.getsockname()[1], *words, source)
                    self.assertEqual((code, out), (1, ''))
                    self.assertIn(said, err)
                    with self.assertRaises(TimeoutError): listener.accept()

    def test_wrong_words(self):
        source = self.write('main.crk', PROGRAM)
        for words, status, said in (((), 2, '--connect'), (('--connect', 'localhost:80'), 1, 'connected stream: '), (('--connect', '127.0.0.1:1', '--backend', 'wasm'), 2, 'requires --backend native'),
                                    (('--connect', '127.0.0.1:1') * 9, 2, 'at most 8'), (('--connect', '127.0.0.1:1', '--timeout', '0'), 2, 'timeout'),
                                    (('--connect', '127.0.0.1:1', '--files', self.path / 'none'), 2, 'not an existing folder'), (('--connect', '127.0.0.1:1', '--peer', '127.0.0.1:1'), 2, '--peer')):
            with self.subTest(words=words):
                code, out, err = self.launch(*words, source)
                self.assertEqual((code, out), (status, ''))
                self.assertIn(said, err)

    def test_a_program_that_waits_too_long_is_stopped(self):
        source = self.waiting()
        with socket.create_server(('127.0.0.1', 0)) as listener:
            code, out, err = self.launch('--connect', '127.0.0.1:%d' % listener.getsockname()[1], '--timeout', '1', source)
        self.assertEqual((code, out), (1, ''))
        self.assertIn('stopped after --timeout', err)

    def test_a_signal_ends_the_program_too(self):
        source = self.waiting()
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(number=number), socket.create_server(('127.0.0.1', 0)) as listener:
                listener.settimeout(SECONDS)
                child = subprocess.Popen([sys.executable, ROOT / 'crank-stream', '--direct', '--connect', '127.0.0.1:%d' % listener.getsockname()[1], source],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    with listener.accept()[0] as peer:
                        peer.settimeout(SECONDS)
                        # The program writes this, so it runs.
                        self.assertEqual(peer.recv(9), b'here')
                        child.send_signal(number)
                        peer.settimeout(30)
                        # Nobody has the connection any more.
                        self.assertEqual(peer.recv(9), b'')
                    self.assertEqual(child.wait(SECONDS), 128 + number)
                finally:
                    if child.poll() is None: child.kill()
                    child.wait()

    def waiting(self):
        return self.write('main.crk', 'import "core:host"\nimport "core:net"\nfn main(system: host.Host) -> i32 {\n    mut grants = net.take_grants(move system)\n'
                                        '    mut one = net.claim_grant(mut grants, 0) catch return 1\n    defer net.discard_grant(move one)\n'
                                        '    if (net.try_write_grant(mut one, "here") catch 0) != 4 { return 3 }\n    while true { let ready = net.wait_grants(mut grants, net.GrantReady { readable: 1, writable: 0 }, 1000) catch return 2 }\n    return 0\n}\n')


if __name__ == '__main__':
    unittest.main()
