"""libraries/tls (docs/reference/tls.md): a TLS client over the system's OpenSSL, against servers of Python's ssl module.

Everything stays on this computer: the two sides share a socket pair, and the certificates are made for the test."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import os
from pathlib import Path
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tests.elf_objects import HOST

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'tests/fixtures/tls'
CLANG = shutil.which('clang')
LINUX = sys.platform == 'linux' and HOST in ('x86_64-linux', 'aarch64-linux')
SECONDS = 60
# The numbers of the two sockets inside the program, which are built into it.
SLOTS = (200, 201)
NAME = 'echo.test'
CONFIG = f'''[package]
name = "app"
allow-c = ["tls"]
allow-unsafe = ["tls"]
[collections]
tls = '{ROOT / "libraries/tls"}'
'''


def link_file(name):
    """The file that a build would link, or None."""
    if not (LINUX and CLANG): return None
    path = subprocess.run([CLANG, f'-print-file-name=lib{name}.so'], capture_output=True, text=True, timeout=60).stdout.strip()
    return path if os.path.isabs(path) else None


LIBRARIES = [link_file('ssl'), link_file('crypto')]
NEEDS_OPENSSL = unittest.skipUnless(all(LIBRARIES) and shutil.which('openssl'),
                                    'needs Linux on x86-64 or ARM64, clang, openssl and libssl.so (the package libssl-dev)')


def pattern(size): return bytes((at * 7 + at // 251) % 256 for at in range(size))


class Authority:
    """Makes certificates with the command openssl."""

    def __init__(self, folder):
        self.folder, self.count = folder, 0
        (folder / 'openssl.cnf').write_text('[req]\ndistinguished_name = none\n[none]\n')

    def run(self, *words, given=None):
        done = subprocess.run(['openssl', *map(str, words)], cwd=self.folder, input=given, capture_output=True, timeout=SECONDS,
                              env={**os.environ, 'OPENSSL_CONF': str(self.folder / 'openssl.cnf')})
        if done.returncode: raise AssertionError(done.stderr.decode())
        return done.stdout

    def make(self, name, issuer=None, *, common='', names=None, authority=False, start='20200101000000Z', end='20991231235959Z',
             key=('EC', 'ec_paramgen_curve:P-256'), digest='sha256', more=()):
        """name.key and name.pem, signed by issuer or by itself."""
        self.count += 1
        kind, option = key
        self.run('genpkey', '-algorithm', kind, '-pkeyopt', option, '-out', f'{name}.key')
        self.run('req', '-new', '-key', f'{name}.key', '-subj', f'/CN={common or name}', '-out', f'{name}.csr')
        fields = ['basicConstraints = critical, CA:' + ('TRUE' if authority else 'FALSE'), *more]
        if names: fields.append('subjectAltName = ' + names)
        (self.folder / f'{name}.db').write_text('')
        (self.folder / f'{name}.cnf').write_text(
            f'[ca]\ndefault_ca = me\n[me]\ndatabase = {name}.db\nnew_certs_dir = .\nrand_serial = yes\npolicy = any\nunique_subject = no\n'
            f'default_md = {digest}\nx509_extensions = fields\n[any]\ncommonName = supplied\n[fields]\n' + '\n'.join(fields) + '\n')
        signer = ['-selfsign', '-keyfile', f'{name}.key'] if issuer is None else ['-cert', f'{issuer}.pem', '-keyfile', f'{issuer}.key']
        self.run('ca', '-batch', '-notext', '-config', f'{name}.cnf', '-startdate', start, '-enddate', end, '-in', f'{name}.csr', '-out', f'{name}.pem', *signer)
        return self.folder / f'{name}.pem'

    def text(self, *names): return b''.join((self.folder / f'{name}.pem').read_bytes() for name in names)

    def server(self, name='server', chain=(), version=None, protocols=None, ciphers=None):
        """The settings of a server with this certificate."""
        import ssl
        settings = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if ciphers: settings.set_ciphers(ciphers)
        whole = self.folder / '-'.join((name, *chain, 'chain.pem'))
        whole.write_bytes(self.text(name, *chain))
        settings.load_cert_chain(whole, self.folder / f'{name}.key')
        if version: settings.minimum_version = settings.maximum_version = version
        if protocols: settings.set_alpn_protocols(protocols)
        return settings


class Server(threading.Thread):
    """One side of a socket pair that speaks TLS. `talk` gets this object after the handshake; `shape` may change what goes out."""

    def __init__(self, settings, talk=None, shape=None):
        super().__init__(daemon=True)
        import ssl
        self.ssl, self.talk, self.shape = ssl, talk or (lambda server: server.answer()), shape or (lambda data, sent: data)
        self.input, self.output = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = settings.wrap_bio(self.input, self.output, server_side=True)
        self.here, self.there = socket.socketpair()
        self.here.settimeout(SECONDS)
        self.sent, self.received, self.problem, self.closed = 0, 0, None, False

    def flush(self):
        data = self.output.read()
        if not data: return
        out = self.shape(data, self.sent)
        self.sent += len(data)
        self.here.sendall(out)
        if len(out) < len(data): raise ConnectionError('cut')

    def until(self, call):
        while True:
            try: result = call()
            except self.ssl.SSLWantReadError:
                self.flush()
                data = self.here.recv(65536)
                if data: self.input.write(data)
                else: self.input.write_eof()
                self.received += len(data)
                continue
            except self.ssl.SSLError:
                self.flush()
                raise
            self.flush()
            return result

    def read(self, size): return self.until(lambda: self.tls.read(size))
    def exactly(self, size):
        out = b''
        while len(out) < size: out += self.read(size - len(out))
        return out

    def write(self, data): self.until(lambda: self.tls.write(data))
    def goodbye(self):
        try: self.tls.unwrap()
        except self.ssl.SSLWantReadError: pass
        self.flush()

    def answer(self, size=4):
        """Send back what the client wrote, and end well."""
        self.write(self.exactly(size))
        self.goodbye()

    def run(self):
        try:
            self.until(self.tls.do_handshake)
            self.talk(self)
        except (self.ssl.SSLError, OSError) as why: self.problem = why
        finally:
            # With bytes that nobody has read the system would send a reset and not an end.
            try:
                self.here.shutdown(socket.SHUT_WR)
                while self.here.recv(65536): pass
            except OSError: pass
            self.here.close()


ECHO = ((1, 4), (2, 64), (3, 0))
ECHOED = ['connected', 'wrote 4', 'end 4 true', 'finished']


class Folder:
    """A project that uses the library."""

    def __init__(self, test):
        folder = tempfile.TemporaryDirectory()
        test.addClassCleanup(folder.cleanup) if isinstance(test, type) else test.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve()
        self.write('crank.toml', CONFIG)
        self.crank('lock')

    def crank(self, *words, code=0):
        done = subprocess.run([sys.executable, ROOT / 'crank.py', *map(str, words)], cwd=self.path, capture_output=True, text=True, timeout=600)
        if done.returncode != code: raise AssertionError(f'{words}: exit {done.returncode}\n{done.stdout}{done.stderr}')
        return done.stdout + done.stderr

    def write(self, name, text): (self.path / name).write_text(text, encoding='utf-8')

    def compile(self, name, *words):
        """What Clang makes of these C files and options, with OpenSSL."""
        out = self.path / name
        done = subprocess.run([CLANG, '-g', *map(str, words), *LIBRARIES, '-lm', '-o', out], capture_output=True, text=True, timeout=600)
        if done.returncode: raise AssertionError(done.stderr)
        return out

    def build(self, name, text):
        """The program with the two sockets, as crank-stream builds it."""
        from crank_lang.backends.c.backend import build
        from crank_lang.backends.c.native_build import host_target
        from tools.connected_stream.run import program
        self.write(f'{name}.crk', text)
        out = self.path / name
        out.mkdir()
        build(program(self.path / f'{name}.crk', 'native', network=True, clock=True, allow_c=('tls',)), out, target='native', _network_grants=SLOTS)
        return out / host_target().program_name


class RefusalTests(unittest.TestCase):
    def test_other_engines_refuse_at_the_import(self):
        folder = Folder(self)
        folder.write('main.crk', 'import "tls:client"\nfn main() { }\n')
        for words in (('run', 'main.crk'), ('build', 'main.crk', '--target', 'wasm', '-o', 'out'),
                      ('build', 'main.crk', '--target', 'wasm', '--wasm-backend', 'direct', '-o', 'out')):
            with self.subTest(words=words):
                said = folder.crank(*words, code=1)
                self.assertIn('E212', said)
                self.assertIn('main.crk:1:', said)
                self.assertIn('tls brings C inputs', said)

    @unittest.skipUnless(LINUX, 'the library is for Linux on x86-64 and ARM64')
    def test_misuse_does_not_compile(self):
        folder = Folder(self)
        head = ('import "core:net"\nimport "tls:client"\n'
                'fn send(stream: mut client.Stream, stop: ref net.CancelSignal, clock: time.Clock, limit: time.Instant) -> client.Error!void {\n%s\n}\n'
                'fn open(tls: ref client.Client, socket: net.GrantedConnection, stop: ref net.CancelSignal, clock: time.Clock, limit: time.Instant) -> client.Error!void {\n%s\n}\n'
                'fn main() { }\n')
        good = '    mut stream = try client.connect(ref tls, "a.test", move socket, ref stop, clock, limit)\n'
        for sending, opening, code in (
                ('    client.write_all(mut stream, "x", ref stop, clock, limit)', good + '    client.discard(move stream)', 'E151'),  # a forgotten result
                ('', good + '    try send(mut stream, ref stop, clock, limit)', 'E331'),  # a stream that nobody ends
                ('', good + '    let other = stream\n    client.discard(move stream)\n    client.discard(move other)', 'E160'),  # two owners
                ('', '    mut stream = try client.connect(ref tls, move socket, ref stop, clock, limit)\n    client.discard(move stream)', 'E108'),  # no name
                ('', good + '    stream.broken = false\n    client.discard(move stream)', 'E206')):
            with self.subTest(code=code, opening=opening):
                folder.write('misuse.crk', head % (sending, opening))
                self.assertIn(f'error[{code}]', folder.crank('check', 'misuse.crk', '--target', 'native', code=1))

    @unittest.skipUnless(LINUX, 'the library is for Linux on x86-64 and ARM64')
    def test_the_code_of_the_page_compiles(self):
        page = (ROOT / 'docs/reference/tls.md').read_text(encoding='utf-8')
        [code] = [block.split('```')[0] for block in page.split('```crk\n')[1:]]
        folder = Folder(self)
        folder.write('page.crk', code + '\nfn main() { }\n')
        folder.crank('check', 'page.crk', '--target', 'native')


@NEEDS_OPENSSL
class ClientTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.folder = Folder(cls)
        cls.program = cls.folder.build('cases', (DATA / 'cases.crk').read_text(encoding='utf-8'))
        (cls.folder.path / 'ca').mkdir()
        make = cls.authority = Authority(cls.folder.path / 'ca')
        make.make('root', authority=True)
        make.make('server', 'root', names='DNS:echo.test, DNS:*.wild.test')
        cls.roots = make.text('root')
        cls.lock = threading.Lock()

    def ask(self, server, steps=ECHO, *, name=NAME, roots=None, http=False, millis=20000, program=None, env=None, loaded=None):
        """What the program says about one connection to this server."""
        here, there = socket.socketpair()
        roots = self.roots if roots is None else roots
        case = b''.join(number.to_bytes(4, 'little') for number in (int(http), millis))
        for text in (name.encode(), roots): case += len(text).to_bytes(4, 'little') + text
        for what, size in (*steps, (0, 0)): case += what.to_bytes(4, 'little') + size.to_bytes(4, 'little')
        with here:
            with self.lock:
                try:
                    os.dup2(server.there.fileno(), SLOTS[0])
                    os.dup2(there.fileno(), SLOTS[1])
                    child = subprocess.Popen([program or self.program], pass_fds=SLOTS, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True, env={**os.environ, **(env or {})})
                finally:
                    for slot in SLOTS:
                        try: os.close(slot)
                        except OSError: pass
            there.close()
            server.there.close()
            server.start()
            try:
                try: here.sendall(case)
                except OSError: pass
                out, err = child.communicate(timeout=SECONDS)
            finally:
                if child.poll() is None: child.kill()
                child.communicate()
                server.join(SECONDS)
        self.assertFalse(server.is_alive())
        if loaded is None: self.assertEqual((child.returncode, err), (0, ''), out)
        else: loaded += [child.returncode, err]
        return out.splitlines()

    def many(self, one, cases):
        with ThreadPoolExecutor(8) as pool: self.assertEqual([bad for bad in pool.map(one, cases) if bad], [])

    def versions(self):
        import ssl
        return ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3

    def test_the_tests_inside_the_client_pass(self):
        # A project of its own with a copy of the library: only the C of a project that accepts it is linked.
        inside = Folder(self)
        shutil.copytree(ROOT / 'libraries/tls', inside.path / 'tls')
        inside.write('crank.toml', '[package]\nname = "app"\nallow-c = ["tls"]\nallow-unsafe = ["tls"]\n\n[collections]\ntls = "tls"\n')
        inside.crank('lock')
        self.assertIn('1/1 tests passed', inside.crank('test', 'tls/client.crk', '--backend', 'native'))

    def test_bytes_go_both_ways_in_both_versions(self):
        for version in self.versions():
            for http in (False, True):
                with self.subTest(version=version, http=http):
                    seen = []
                    settings = self.authority.server(version=version, protocols=['h2', 'http/1.1'] if http else None)
                    server = Server(settings, lambda it: (seen.append((it.tls.version(), it.tls.cipher()[0], it.tls.selected_alpn_protocol())), it.answer()))
                    self.assertEqual(self.ask(server, http=http), ECHOED)
                    self.assertIsNone(server.problem)
                    [(spoken, cipher, protocol)] = seen
                    self.assertEqual((spoken, protocol), (version.name.replace('_', '.'), 'http/1.1' if http else None))
                    self.assertRegex(cipher, 'GCM|CHACHA20')

    def test_only_a_right_certificate_is_accepted(self):
        make = self.authority
        make.make('middle', 'root', authority=True)
        make.make('leaf', 'middle', names='DNS:echo.test')
        make.make('stranger', authority=True)
        make.make('foreign', 'stranger', names='DNS:echo.test')
        make.make('itself', names='DNS:echo.test')
        make.make('expired', 'root', names='DNS:echo.test', end='20210101000000Z')
        make.make('future', 'root', names='DNS:echo.test', start='20900101000000Z')
        make.make('nameless', 'root', common='echo.test')
        make.make('address', 'root', names='IP:127.0.0.1')
        make.make('partial', 'root', names='DNS:ec*.test')
        make.make('star', 'root', names='DNS:*.test')
        make.make('all', 'root', names='DNS:*')
        make.make('zero', 'root', names='DNS:echo.test.evil.test')
        make.make('false', 'server', names='DNS:echo.test')  # signed by a certificate that may not sign
        make.make('mail', 'root', names='DNS:echo.test', more=['extendedKeyUsage = emailProtection'])
        make.make('short', 'root', names='DNS:echo.test', key=('RSA', 'rsa_keygen_bits:1024'))
        make.make('rsa', 'root', names='DNS:echo.test', key=('RSA', 'rsa_keygen_bits:2048'))
        make.make('old', 'middle', names='DNS:echo.test', digest='sha1')
        wild = 'a.wild.test'
        wrong = ['Error.WrongName']
        for certificate, chain, name, expected in (
                ('server', (), NAME, ECHOED), ('server', (), 'ECHO.Test', ECHOED), ('rsa', (), NAME, ECHOED),
                ('leaf', ('middle',), NAME, ECHOED), ('leaf', ('middle', 'root'), NAME, ECHOED),
                ('server', (), wild, ECHOED),
                ('server', (), 'other.test', wrong), ('server', (), 'wild.test', wrong), ('server', (), 'b.a.wild.test', wrong),
                ('server', (), 'xecho.test', wrong), ('server', (), 'a.echo.test', wrong), ('server', (), 'test', wrong),
                ('nameless', (), NAME, wrong), ('address', (), NAME, wrong), ('partial', (), NAME, wrong), ('star', (), NAME, wrong), ('all', (), NAME, wrong), ('zero', (), NAME, wrong),
                ('leaf', (), NAME, 20), ('foreign', (), NAME, 20), ('foreign', ('stranger',), NAME, 19), ('itself', (), NAME, 18),
                ('expired', (), NAME, 10), ('future', (), NAME, 9), ('false', ('server',), NAME, 79), ('mail', (), NAME, 26),
                ('short', (), NAME, 66), ('old', ('middle',), NAME, 68)):
            # A server that itself refuses such a certificate would prove nothing.
            settings = make.server(certificate, chain, ciphers='DEFAULT:@SECLEVEL=0')
            for version in self.versions():
                with self.subTest(certificate=certificate, chain=chain, name=name, version=version):
                    settings.minimum_version = settings.maximum_version = version
                    server = Server(settings)
                    said = self.ask(server, name=name)
                    if isinstance(expected, int): self.assertRegex(said[0], f'^Untrusted {expected} ..')
                    else: self.assertEqual(said, expected)
                    if expected == ECHOED: continue
                    self.assertEqual(len(said), 1)
                    # The server learns of it, and never gets a byte of the program.
                    self.assertIn('alert', str(server.problem).lower())

    def test_the_roots_are_those_of_the_program_and_no_others(self):
        make = self.authority
        make.make('ours', authority=True)
        root, ours, server = make.text('root'), make.text('ours'), make.text('server')
        encrypted = root.replace(b'-----BEGIN CERTIFICATE-----\n', b'-----BEGIN CERTIFICATE-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,00112233445566778899AABBCCDDEEFF\n\n')
        for roots, expected in ((root, ECHOED), (ours + root, ECHOED), (b'words\n' + root + b'more words\n' + ours + b'\n', ECHOED), (root + root, ECHOED),
                                (root.replace(b'\n', b'\r\n'), ECHOED), (ours, 20),
                                # The certificate of the server itself is none that may sign, and its issuer is missing.
                                (server, 20),
                                (b'', 0), (b'words', 0), (b'\0' * 100, 0), (root[:-40], 0), (root + ours[:200], 0), (ours[:200] + root, 0),
                                (root[:100] + b'*' + root[101:], 0), (encrypted, 0), (root + encrypted, 0), ((make.folder / 'root.key').read_bytes(), 0)):
            with self.subTest(roots=roots[:300]):
                said = self.ask(Server(make.server()), roots=roots)
                if expected == 20: self.assertRegex(said[0], '^Untrusted (20|21) ')
                else: self.assertEqual(said, expected or ['Error.BadRoots'])
        # What the environment and the configuration of the system name is not asked.
        (make.folder / 'weak.cnf').write_text('openssl_conf = a\n[a]\nssl_conf = b\n[b]\nsystem_default = c\n[c]\nMinProtocol = TLSv1\nMaxProtocol = TLSv1.2\n'
                                              'CipherString = ALL:@SECLEVEL=0\nVerifyMode = Once\n')
        env = {'SSL_CERT_FILE': str(make.folder / 'root.pem'), 'SSL_CERT_DIR': str(make.folder), 'OPENSSL_CONF': str(make.folder / 'weak.cnf')}
        self.assertRegex(self.ask(Server(make.server()), roots=ours, env=env)[0], '^Untrusted 20 ')
        seen = []
        self.assertEqual(self.ask(Server(make.server(), lambda it: (seen.append(it.tls.version()), it.answer())), env=env), ECHOED)
        self.assertEqual(seen, ['TLSv1.3'])

    def test_a_name_that_is_no_name_never_connects(self):
        for name in ('', '.', '.test', '.echo.test', 'echo.test.', 'echo..test', '127.0.0.1', '1', '::1', '[::1]', 'echo.test\0.evil', 'echo.test ', '*.test',
                     'a' * 64 + '.test', 'a.' * 130 + 'test', 'echo.test/x', '\u00e9cho.test'):
            with self.subTest(name=name):
                server = Server(self.authority.server())
                self.assertEqual(self.ask(server, name=name), ['Error.BadName'])
                self.assertEqual(server.received, 0)

    def test_a_server_that_offers_less_is_refused(self):
        import ssl
        import warnings
        make = self.authority
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)
            old = make.server(version=ssl.TLSVersion.TLSv1_1, ciphers='ALL:@SECLEVEL=0')
        weak = dict(version=ssl.TLSVersion.TLSv1_2)
        make.make('plain-rsa', 'root', names='DNS:echo.test', key=('RSA', 'rsa_keygen_bits:2048'))
        for settings, expected in ((old, 'Refused 70'), (make.server(ciphers='ECDHE+AES+SHA256', **weak), 'Refused 40'), (make.server(ciphers='ECDHE+AES+SHA1:@SECLEVEL=0', **weak), 'Refused 40'),
                                   (make.server('plain-rsa', ciphers='AES128-GCM-SHA256', **weak), 'Refused 40'), (make.server('plain-rsa', ciphers='DHE+AESGCM', **weak), 'Refused 40')):
            with self.subTest(expected=expected): self.assertEqual(self.ask(Server(settings)), [expected])
        for protocols in (None, ['h2'], ['http/1.0'], ['http/1.1x']):
            for version in self.versions():
                with self.subTest(protocols=protocols, version=version):
                    self.assertEqual(self.ask(Server(make.server(version=version, protocols=protocols)), http=True), ['Error.NoCommonProtocol'])

    def test_a_new_handshake_is_refused(self):
        """TLS 1.2: openssl s_server asks for another one, and a relay notes the kinds of the records that the client sends."""
        import ssl
        make = self.authority
        make.server()
        with socket.create_server(('127.0.0.1', 0)) as free: port = free.getsockname()[1]
        far = subprocess.Popen(['openssl', 's_server', '-tls1_2', '-accept', f'127.0.0.1:{port}', '-cert', 'server.pem', '-key', 'server.key'], cwd=make.folder,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        kinds = []

        class Relay(Server):
            def run(relay):
                there = None
                try:
                    until = time.monotonic() + SECONDS
                    while there is None:
                        try: there = socket.create_connection(('127.0.0.1', port), SECONDS)
                        except ConnectionRefusedError:
                            if time.monotonic() > until: raise
                            time.sleep(0.02)

                    def back():
                        try:
                            while data := there.recv(65536): relay.here.sendall(data)
                        except OSError: pass
                    behind = threading.Thread(target=back, daemon=True)
                    behind.start()
                    waiting = b''
                    while data := relay.here.recv(65536):
                        there.sendall(data)
                        waiting += data
                        while len(waiting) >= 5 and len(waiting) >= (size := 5 + int.from_bytes(waiting[3:5])):
                            kinds.append(waiting[0])
                            waiting = waiting[size:]
                            if kinds[-1] == 23:
                                far.stdin.write(b'r\n')
                                far.stdin.flush()
                    there.shutdown(socket.SHUT_WR)
                    behind.join(SECONDS)
                except OSError as why: relay.problem = why
                finally:
                    relay.here.close()
                    if there: there.close()
        try: said = self.ask(Relay(make.server(version=ssl.TLSVersion.TLSv1_2)), ((1, 4), (2, 64)))
        finally:
            far.kill()
            far.communicate()
        # One handshake, the data, and then alerts and nothing else.
        self.assertEqual(said[:2], ['connected', 'wrote 4'])
        after = kinds[kinds.index(23) + 1:]
        self.assertTrue(after)
        self.assertEqual(set(after), {21}, (kinds, said))

    def test_a_cut_at_every_byte_is_an_error(self):
        """The server's bytes end somewhere: in the handshake, in the data, or just before the goodbye."""
        for version in self.versions():
            settings = self.authority.server(version=version)

            def cut(at):
                return Server(settings, shape=lambda data, sent: data[:max(0, at - sent)])
            whole = Server(settings)
            self.assertEqual(self.ask(whole), ECHOED)
            seen = set()

            def one(at):
                said = self.ask(cut(at))
                seen.add(tuple(said[:-1]))
                # Signatures differ in length, so a few of the last places may lie behind the end.
                if said == ECHOED and at > whole.sent - 6: return None
                return None if said[-1] == 'Error.Truncated' and not set(said) & {'end 4 true', 'finished'} else (version, at, said)
            self.many(one, range(whole.sent + 1))
            # All of these places were met: before the end of the handshake, before the data and before the goodbye.
            self.assertEqual(seen - {tuple(ECHOED[:-1])}, {(), ('connected', 'wrote 4', 'read 0 true'), ('connected', 'wrote 4', 'read 4 true')})

    def test_single_bytes_and_changed_bytes(self):
        rng = random.Random(1)

        class Drops(Server):
            def flush(self):
                data = self.output.read()
                self.sent += len(data)
                for at in range(len(data)): self.here.sendall(data[at:at + 1])
        for version in self.versions(): self.assertEqual(self.ask(Drops(self.authority.server(version=version))), ECHOED)
        settings = {version: self.authority.server(version=version) for version in self.versions()}
        cases = []
        for version in self.versions():
            whole = Server(settings[version])
            self.ask(whole)
            cases += [(version, rng.randrange(whole.sent), rng.randrange(1, 256)) for _ in range(400)]
        met = []

        def one(case):
            version, at, change = case

            def shape(data, sent):
                if not sent <= at < sent + len(data): return data
                data = bytearray(data)
                data[at - sent] ^= change
                met.append(case)
                return bytes(data)
            said = self.ask(Server(settings[version], shape=shape), millis=3000)
            good = {'Error.BadProtocol', 'Error.Truncated', 'Error.DeadlineExceeded', 'Error.ConnectionReadFailed', 'Error.ConnectionWriteFailed', 'Error.WrongName'}
            if case not in met: return None if said == ECHOED else (case, said)
            # The version of the first record means nothing (RFC 8446, 5.1).
            return None if said[-1] in good or said[-1].startswith(('Untrusted ', 'Refused ')) or at in (1, 2) and said == ECHOED else (case, said)
        self.many(one, cases)
        self.assertGreater(len(met), 780)

    def test_what_is_no_tls_is_an_error(self):
        rng, settings = random.Random(2), self.authority.server()

        class Raw(Server):
            def __init__(self, data):
                super().__init__(settings)
                self.data = data

            def run(self):
                try:
                    self.here.recv(65536)
                    self.here.sendall(self.data)
                    self.here.shutdown(socket.SHUT_WR)
                    while self.here.recv(65536): pass
                except OSError: pass
                finally: self.here.close()
        record = lambda kind, size, data=None: bytes([kind, 3, 3]) + size.to_bytes(2, 'big') + (rng.randbytes(size) if data is None else data)
        cases = [b'', b'HTTP/1.1 400 Bad Request\r\n\r\n', b'\0' * 100, record(22, 0) * 50, record(22, 16385), record(22, 65535), record(23, 100), record(20, 1, b'\1') * 40,
                 record(21, 2, b'\1\0'), record(21, 2, b'\2\50'), record(21, 2, b'\1\132') * 20, record(22, 4, b'\2\xff\xff\xff') + record(22, 16384) * 8]
        cases += [rng.randbytes(rng.randrange(1, 3000)) for _ in range(60)] + [record(22, rng.randrange(1, 400)) for _ in range(60)]
        cases += [record(22, size + 4, b'\2' + size.to_bytes(3, 'big') + b'\3\3' + rng.randbytes(size - 2)) for size in (rng.randrange(40, 300) for _ in range(60))]

        def one(data):
            said = self.ask(Raw(data), millis=5000)
            return None if len(said) == 1 and re.match(r'Error\.(BadProtocol|Truncated|ConnectionReadFailed|ConnectionWriteFailed)$|Refused \d+$', said[0]) else (data[:80], said)
        self.many(one, cases)

    def test_the_time_limit_holds_against_every_kind_of_waiting(self):
        settings = self.authority.server()
        rest = threading.Event()
        self.addCleanup(rest.set)

        class Silent(Server):
            def run(self):
                rest.wait(2)
                self.here.close()

        class Slow(Server):
            """A byte now and then does not make the time longer."""
            def flush(self):
                for byte in self.output.read():
                    self.here.sendall(bytes([byte]))
                    if rest.wait(0.02): return
        never = lambda it: rest.wait(2)
        full = 8 << 20
        for server, steps, first in ((Silent(settings), ECHO, []), (Slow(settings), ECHO, []), (Server(settings, never), ((1, 4), (2, 64)), ['connected', 'wrote 4', 'read 0 true']),
                                     (Server(settings, never), ((1, full),), ['connected'])):
            with self.subTest(first=first):
                start = time.monotonic()
                self.assertEqual(self.ask(server, steps, millis=600), [*first, 'Error.DeadlineExceeded'])
                self.assertGreater(time.monotonic() - start, 0.55)

    def test_much_data_in_every_size(self):
        size = 3_000_000
        for version in self.versions():
            settings = self.authority.server(version=version)
            for block in (1000, 16384, 16385, 70000):
                got = []

                def talk(it):
                    got.append(it.exactly(size))
                    it.write(pattern(size))
                    it.goodbye()
                with self.subTest(version=version, block=block):
                    self.assertEqual(self.ask(Server(settings, talk), ((1, size), (2, block), (3, 0))), ['connected', f'wrote {size}', f'end {size} true', 'finished'])
                    self.assertTrue(got == [pattern(size)])
            for size_ in (0, 1, 16383, 16384, 16385):
                with self.subTest(version=version, size=size_):
                    self.assertEqual(self.ask(Server(settings, lambda it: it.answer(size_) if size_ else it.goodbye()), ((1, size_), (2, 7), (3, 0))),
                                     ['connected', f'wrote {size_}', f'end {size_} true', 'finished'])

    def test_after_an_end_and_after_an_error(self):
        settings = self.authority.server()
        # The client ends first, and still hears the answer. A second goodbye is nothing new.
        def late(it):
            data = it.exactly(4)
            try: more = it.read(10)
            except it.ssl.SSLZeroReturnError: more = b''
            assert more == b''
            it.write(data)
            it.goodbye()
        self.assertEqual(self.ask(Server(settings, late), ((1, 4), (3, 0), (3, 0), (2, 9))), ['connected', 'wrote 4', 'finished', 'finished', 'end 4 true'])
        self.assertEqual(self.ask(Server(settings, late), ((1, 4), (3, 0), (1, 4))), ['connected', 'wrote 4', 'finished', 'Error.Finished'])
        # The end stays the end, also for data that the server sends behind its goodbye.
        self.assertEqual(self.ask(Server(settings, lambda it: (it.answer(), it.here.sendall(b'\x17\3\3\0\5hello'))), ((1, 4), (2, 64), (2, 64), (4, 1))),
                         ['connected', 'wrote 4', 'end 4 true', 'end 0 true', 'got 0'])
        self.assertEqual(self.ask(Server(settings), ((4, 0), (1, 4), (2, 1))), ['connected', 'got 0', 'wrote 4', 'end 4 true'])
        # A stop that was asked for.
        self.assertEqual(self.ask(Server(settings), ((1, 4), (5, 0), (2, 64))), ['connected', 'wrote 4', 'read 0 true', 'Error.Cancelled'])

    def preload(self, name, source):
        self.folder.write(f'{name}.c', source)
        return self.folder.compile(f'{name}.so', '-shared', '-fPIC', self.folder.path / f'{name}.c')

    def test_each_allocation_that_fails_gives_an_error(self):
        memory = self.folder.compile('memory.so', '-shared', '-fPIC', ROOT / 'tests/fixtures/crypto/memory.c')
        settings = self.authority.server()

        def run(fail_at):
            loaded = []
            said = self.ask(Server(settings), http=False, env={'LD_PRELOAD': str(memory), 'FAIL_AT': str(fail_at)}, loaded=loaded)
            code, err = loaded
            found = re.fullmatch(r'requests (\d+), failed (\d), .*\n', err)
            if code or not found: raise AssertionError((fail_at, code, err, said))
            return said, int(found[1]), int(found[2])
        said, requests, _ = run(0)
        self.assertEqual(said, ECHOED)
        # Starting OpenSSL is the first part, then the client, the handshake and the data; a sample of all with every one of the last.
        some = [*range(1, 100), *range(100, requests, 17), *range(requests - 150, requests + 1)]

        def one(number):
            said, _, failed = run(number)
            if said == ECHOED: return None
            # OpenSSL often says something else than "no memory"; what counts is that nothing goes on as if it were right.
            fine = said[-1] in ('Error.OutOfMemory', 'Error.LibraryFailed', 'Error.BadProtocol', 'Error.BadRoots', 'Error.Truncated') or said[-1].startswith(('Untrusted ', 'Refused '))
            return None if failed and fine else (number, said)
        self.many(one, some)

    def test_a_function_of_openssl_that_fails_gives_an_error(self):
        settings = self.authority.server()
        self.assertEqual(self.ask(Server(settings), env={'LD_PRELOAD': str(self.preload('newer', 'unsigned OPENSSL_version_major(void) { return 4; }\n'))}), ['Error.WrongVersion'])
        # Each of these is a check that would be missing if its failure were not noticed.
        for name, gives in (('OPENSSL_init_ssl', 0), ('SSL_CTX_new', 0), ('SSL_CTX_ctrl', 0), ('SSL_CTX_set_cipher_list', 0), ('SSL_CTX_set_alpn_protos', 1),
                            ('SSL_CTX_get_cert_store', 0), ('X509_STORE_add_cert', 0), ('BIO_new_mem_buf', 0), ('SSL_new', 0), ('SSL_set1_host', 0), ('SSL_ctrl', 0),
                            ('SSL_CTX_set_options', 0)):
            with self.subTest(name=name):
                library = self.preload(name, 'long %s(void) { return %d; }\n' % (name, gives))
                server = Server(self.authority.server(protocols=['http/1.1']))
                said = self.ask(server, http=True, env={'LD_PRELOAD': str(library)})
                self.assertEqual((len(said), server.received), (1, 0), said)
                self.assertRegex(said[0], r'^Error\.(LibraryFailed|OutOfMemory)$')
        # The second look at the verdict, behind an OpenSSL that has let the certificate pass.
        library = self.preload('verdict', 'long SSL_get_verify_result(const void *s) { return 20; }\n')
        self.assertRegex(self.ask(Server(settings), env={'LD_PRELOAD': str(library)})[0], '^Untrusted 20 ')

    def test_address_and_undefined_behaviour_sanitizers(self):
        checked = self.folder.compile('checked', '-std=c11', '-O1', '-w', '-fsanitize=address,undefined', '-fno-sanitize-recover=all', f'-DUNI_NET_GRANTS={SLOTS[0]},{SLOTS[1]}',
                                      self.folder.path / 'cases/module.c')
        settings = self.authority.server()
        size = 100_000
        def talk(it):
            it.exactly(size)
            it.write(pattern(size))
            it.goodbye()
        for server, options, last in (
                (Server(settings), {}, 'finished'), (Server(settings, talk), dict(steps=((1, size), (2, 999), (3, 0))), 'finished'), (Server(settings), dict(name='other.test'), 'Error.WrongName'),
                (Server(settings), dict(roots=b'words'), 'Error.BadRoots'), (Server(settings), dict(name=''), 'Error.BadName'), (Server(settings), dict(http=True), 'Error.NoCommonProtocol'),
                (Server(settings, shape=lambda data, sent: data[:max(0, 900 - sent)]), {}, 'Error.Truncated'), (Server(settings), dict(steps=((1, 4), (5, 0), (2, 1))), 'Error.Cancelled')):
            with self.subTest(last=last, options=options): self.assertEqual(self.ask(server, program=checked, **options)[-1], last)

    def test_the_example_fetches_a_page(self):
        """applications/https_get under crank-stream --direct, from a server on this computer."""
        page = pattern(40_000)
        head = b'HTTP/1.1 200 OK\r\n'
        measured = head + b'Content-Length: %d\r\n\r\n' % len(page) + page
        cut = b''.join(b'%x;x=y\r\n%s\r\n' % (len(part), part) for part in (page[:1], page[1:30_000], page[30_000:]))
        chunk_head = head + b'Transfer-Encoding: chunked\r\n\r\n'
        chunked = chunk_head + cut + b'0\r\nX: y\r\n\r\n'
        partial = b'HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 0-1/9\r\nContent-Length: 2\r\n\r\nno'
        missing = b'HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\n\r\nno'
        stalled = measured[:len(measured) - len(page)] + page[:64]
        make, folder = self.authority, self.folder.path / 'ca'
        cases = {
            'measured': (measured, 'goodbye', 0, page, ''),
            'chunked': (chunked, 'goodbye', 0, page, ''),
            'byte-chunks': (chunk_head + b'3;x=y\r\nab\n\r\n0\r\nX: y\r\n\r\n', 'goodbye', 0, b'ab\n', ''),
            'nothing': (b'HTTP/1.1 204 No Content\r\n\r\n', 'goodbye', 0, b'', ''),
            'early': (b'HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n' + measured, 'goodbye', 0, page, ''),
            'part': (partial, 'goodbye', 4, b'no', ''),
            'missing': (missing, 'goodbye', 3, b'no', ''),
            'short': (measured[:-1], 'goodbye', 1, page[:-1], 'body'),
            'short-chunks': (chunked[:-2], 'goodbye', 1, page, 'body'),
            'cut': (measured[:-1], 'cut', 1, page[:-1], 'cut'),
            'no-length': (head + b'\r\n' + page, 'goodbye', 1, b'', 'HTTP'),
            'no-http': (b'hello\r\n\r\n', 'goodbye', 1, b'', 'HTTP'),
            'output-failed': (chunked, 'goodbye', 1, b'', 'output write failed'),
            'stranger': (measured, 'goodbye', 1, b'', 'not trusted'),
            'usage': (measured, 'goodbye', 1, b'', 'HOST TARGET ROOTS'),
            'deadline': (stalled, 'stall', 1, page[:64], 'deadline exceeded'),
            'stopped': (stalled, 'stall', 1, page[:64], 'stopped after --timeout'),
        }
        make.make('elsewhere', authority=True)
        settings = make.server(protocols=['http/1.1'])
        original = b'previous download'
        request = b'GET /a?b HTTP/1.1\r\nHost: echo.test\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'

        def one(job):
            name, mode = job
            reply, ending, status, body, said = cases[name]
            working = self.folder.path / f'https-{name}-{mode}'
            working.mkdir()
            output = working / 'response'
            if mode == 'existing': output.write_bytes(original)

            def talk(it):
                asked = b''
                while not asked.endswith(b'\r\n\r\n'):
                    chunk = it.read(4096)
                    if not chunk: return
                    asked += chunk
                heard.append(asked)
                if name in ('byte-chunks', 'output-failed'):
                    it.write(chunk_head)
                    body = reply[len(chunk_head):]
                    if name == 'byte-chunks':
                        for byte in body: it.write(bytes([byte]))
                    else:
                        it.write(body)
                else:
                    it.write(reply)
                if ending == 'goodbye': it.goodbye()
                if ending == 'stall':
                    while it.here.recv(65536): pass

            heard = []
            with socket.create_server(('127.0.0.1', 0)) as listener:
                listener.settimeout(SECONDS)
                options = ['--output', output.name] if mode != 'stream' else []
                if name == 'stopped': options += ['--timeout', '2']
                args = [NAME, '/a?b', 'elsewhere.pem' if name == 'stranger' else 'root.pem'] if name != 'usage' else []
                with (open('/dev/full', 'wb') if name == 'output-failed' else nullcontext(subprocess.PIPE)) as stdout:
                    child = subprocess.Popen([sys.executable, ROOT / 'crank-stream', '--direct', '--connect', '127.0.0.1:%d' % listener.getsockname()[1], '--clock', '--files', folder,
                                              '--allow-c', 'tls', *options, ROOT / 'applications/https_get/main.crk', '--', *args],
                                             cwd=working, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE)
                try:
                    server = Server(settings, talk)
                    server.here.close()
                    server.there.close()
                    server.here = listener.accept()[0]
                    server.here.settimeout(SECONDS)
                    server.start()
                    out, err = child.communicate(timeout=SECONDS)
                finally:
                    if child.poll() is None: child.kill()
                    child.communicate()
                server.join(SECONDS)
            self.assertFalse(server.is_alive(), job)
            self.assertEqual(heard, [] if name in ('stranger', 'usage') else [request], job)
            self.assertEqual(child.returncode, status, (job, err))
            self.assertEqual(out or b'', body if mode == 'stream' else b'', job)
            if said:
                self.assertIn(said, err.decode(), job)
                self.assertEqual(err.count(b'\n'), 1, job)
            else:
                self.assertEqual(err, b'', job)
            published = mode != 'stream' and status == 0
            kept = [output] if published or mode == 'existing' else []
            self.assertEqual(list(working.iterdir()), kept, job)
            if published:
                self.assertEqual(output.read_bytes(), body, job)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600, job)
            elif mode == 'existing':
                self.assertEqual(output.read_bytes(), original, job)

        jobs = [(name, 'stream') for name in cases if name != 'stopped']
        jobs += [(name, 'existing') for name in ('measured', 'part', 'missing', 'short', 'stopped')]
        jobs += [(name, 'new') for name in ('chunked', 'short-chunks')]
        with ThreadPoolExecutor(4) as pool:
            for _ in pool.map(one, jobs): pass

    def test_the_example_resolves_a_granted_name(self):
        # Use the supervisor's real answer encoding and a controlled OS resolver.
        launcher = """
import socket
from unittest.mock import patch
from tools.connected_stream import _resolved, _resolver, run

def records(name, port, family, kind):
    assert (name, port, family, kind) == ('echo.test.', None, socket.AF_INET, socket.SOCK_STREAM)
    return [(family, kind, 0, '', (host, 0)) for host in ('192.0.2.1', '127.0.0.1')]

def supervised_lookup(name, family, *, timeout):
    assert 0 < timeout <= 30
    return _resolver.lookup(name, family)

with patch.object(socket, 'getaddrinfo', records), patch.object(_resolved, 'system_lookup', supervised_lookup):
    raise SystemExit(run.main())
"""
        names, requests = [], []
        settings = self.authority.server(protocols=['http/1.1'])
        settings.set_servername_callback(lambda _, name, __: names.append(name))
        page = b'granted page'
        request = b'GET /a?b HTTP/1.1\r\nHost: Echo.test\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'

        def talk(it):
            requests.append(it.exactly(len(request)))
            it.write(b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % len(page) + page)
            it.goodbye()

        with socket.create_server(('127.0.0.1', 0)) as listener:
            listener.settimeout(SECONDS)
            argv = [sys.executable, '-c', launcher, '--direct', '--resolve', f'Echo.test:{listener.getsockname()[1]}',
                    '--allow-address', '127.0.0.1', '--resolve-attempts', '1', '--clock',
                    '--files', self.folder.path / 'ca', '--allow-c', 'tls',
                    ROOT / 'applications/https_get/main.crk', '--', '/a?b', 'root.pem']
            with subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    server = Server(settings, talk)
                    server.here.close()
                    server.there.close()
                    server.here = listener.accept()[0]
                    server.here.settimeout(SECONDS)
                    server.start()
                    out, err = child.communicate(timeout=SECONDS)
                finally:
                    if child.poll() is None: child.kill()
                    child.communicate()
                server.join(SECONDS)
            self.assertEqual((child.returncode, out, err), (0, page, b''))
            self.assertEqual(names, ['Echo.test'])
            self.assertEqual(requests, [request])

            argv[3:3] = ['--timeout', '0.5']
            with subprocess.Popen(argv, cwd=ROOT, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    with listener.accept()[0]:
                        out, err = child.communicate(timeout=SECONDS)
                finally:
                    if child.poll() is None: child.kill()
                    child.communicate()
            self.assertEqual((child.returncode, out), (1, b''))
            self.assertIn(b'resolved stream exceeded --timeout', err)

    def test_the_declarations_match_the_headers(self):
        self.folder.write('all.h', ''.join(f'#include <{name}.h>\n' for name in ('openssl/ssl', 'openssl/err', 'openssl/pem', 'openssl/x509v3', 'string')))
        if subprocess.run([CLANG, '-fsyntax-only', '-w', self.folder.path / 'all.h'], capture_output=True, timeout=60).returncode:
            self.skipTest('needs the headers of OpenSSL (the package libssl-dev)')
        self.folder.write('declared.crk', (DATA / 'cases.crk').read_text(encoding='utf-8'))
        self.folder.crank('build', 'declared.crk', '--target', 'native', '-o', 'declared', '--foreign-header', 'all.h')


if __name__ == '__main__':
    unittest.main()
