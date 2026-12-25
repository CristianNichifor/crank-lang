"""libraries/crypto (docs/reference/crypto.md): hashes, HMAC, HKDF and comparison over the system's OpenSSL."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.elf_objects import HOST

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'tests/fixtures/crypto'
CLANG = shutil.which('clang')
LINUX = sys.platform == 'linux' and HOST in ('x86_64-linux', 'aarch64-linux')


def link_file():
    """The libcrypto.so that a build would link, or None."""
    if not (LINUX and CLANG): return None
    path = subprocess.run([CLANG, '-print-file-name=libcrypto.so'], capture_output=True, text=True, timeout=60).stdout.strip()
    return path if os.path.isabs(path) else None


LIBCRYPTO = link_file()
NEEDS_LIBCRYPTO = unittest.skipUnless(LIBCRYPTO, 'needs Linux on x86-64 or ARM64, clang and libcrypto.so (the package libssl-dev)')
CONFIG = f'''[package]
name = "app"
allow-c = ["crypto"]
allow-unsafe = ["crypto"]
[collections]
crypto = '{ROOT / "libraries/crypto"}'
'''
KEY = b'0123456789abcdef'


def documented():
    """The programs of the reference page, by the title above each."""
    page = (ROOT / 'docs/reference/crypto.md').read_text(encoding='utf-8')
    return {title: program for title, program in re.findall(r'^## ([^\n]*)\n(?:(?!^## ).)*?^```crk\n(.*?)^```', page, re.S | re.M)}


def hexadecimal(data): return data.hex() or '-'


def hkdf(key, salt, label, size):
    """RFC 5869 with Python's HMAC."""
    seed, block, out = hmac.digest(salt or bytes(32), key, 'sha256'), b'', b''
    for number in range(1, -(-size // 32) + 1):
        block = hmac.digest(seed, block + label + bytes([number]), 'sha256')
        out += block
    return out[:size]


class Folder:
    """A project that uses the library."""

    def __init__(self, test):
        folder = tempfile.TemporaryDirectory()
        test.addClassCleanup(folder.cleanup) if isinstance(test, type) else test.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve()
        (self.path / 'crank.toml').write_text(CONFIG, encoding='utf-8')
        self.crank('lock')

    def crank(self, *words, code=0, env=None):
        done = subprocess.run([sys.executable, ROOT / 'crank.py', *map(str, words)], cwd=self.path, capture_output=True, text=True,
                              timeout=600, env={**os.environ, **(env or {})})
        if done.returncode != code: raise AssertionError(f'{words}: exit {done.returncode}\n{done.stdout}{done.stderr}')
        return done.stdout + done.stderr

    def write(self, name, text): (self.path / name).write_text(text, encoding='utf-8')

    def build(self, name, text, *options, env=None):
        self.write(f'{name}.crk', text)
        self.crank('build', f'{name}.crk', '--target', 'native', '-o', name, *options, env=env)
        return self.path / name / 'program'

    def compile(self, name, *words):
        """What Clang makes of these C files and options, with libcrypto."""
        out = self.path / name
        done = subprocess.run([CLANG, '-g', *map(str, words), LIBCRYPTO, '-lm', '-o', out], capture_output=True, text=True, timeout=600)
        if done.returncode: raise AssertionError(done.stderr)
        return out


class RefusalTests(unittest.TestCase):
    def test_other_engines_refuse_at_the_import(self):
        folder = Folder(self)
        folder.write('main.crk', 'import "crypto:sha256"\nfn main() { }\n')
        for words in (('run', 'main.crk'), ('build', 'main.crk', '--target', 'wasm', '-o', 'out'),
                      ('build', 'main.crk', '--target', 'wasm', '--wasm-backend', 'direct', '-o', 'out')):
            with self.subTest(words=words):
                said = folder.crank(*words, code=1)
                self.assertIn('E212', said)
                self.assertIn('main.crk:1:', said)
                self.assertIn('crypto brings C inputs', said)

    @unittest.skipUnless(LINUX, 'the library is for Linux on x86-64 and ARM64')
    def test_the_programs_of_the_page_pass_strict_checks(self):
        folder = Folder(self)
        programs = documented()
        self.assertEqual(len(programs), 3)
        for number, program in enumerate(programs.values()):
            folder.write(f'page{number}.crk', program)
            self.assertNotIn('warning', folder.crank('check', f'page{number}.crk', '--target', 'native', '--strict-unsafe'))

    @unittest.skipUnless(LINUX, 'the library is for Linux on x86-64 and ARM64')
    def test_misuse_does_not_compile(self):
        folder = Folder(self)
        head = ('import "crypto:hmac"\nimport "crypto:secret"\nimport "crypto:sha256"\n'
                'error Error { include hmac.Error, include secret.Error, include sha256.Error, include task.Error }\n'
                'fn tag(key: ref secret.Key) -> i32 { return 1 }\n'
                'fn main() -> Error!void {\n    let key = try secret.from_bytes("key")\n%s\n}\n')
        for body, code in (('    let other = key\n    print(tag(ref key), tag(ref other))', 'E160'),  # a second owner of one block
                           ('    print(key.size)', 'E206'),
                           ('    let made = secret.Key { size: 1 }', 'E206'),
                           ('    hmac.check(ref key, "data", "tag")', 'E151'),  # a forgotten result
                           ('    let hash = try sha256.start()\n    let sum = try sha256.finish(move hash)\n'
                            '    let again = try sha256.finish(move hash)', 'E160'),
                           ('    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n'
                            '        let a = try spawn tasks, tag(ref key)\n    }', 'E304')):
            with self.subTest(body=body):
                folder.write('misuse.crk', head % body)
                self.assertIn(f'error[{code}]', folder.crank('check', 'misuse.crk', '--target', 'native', code=1))


@NEEDS_LIBCRYPTO
class RunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Folder(cls)
        cls.program = cls.folder.build('cases', (DATA / 'cases.crk').read_text(encoding='utf-8'), '--release')

    def ask(self, lines, program=None, code=0, **environment):
        """The answers to these lines, and what the program wrote to standard error."""
        done = subprocess.run([program or self.program], input=''.join(line + '\n' for line in lines), capture_output=True, text=True,
                              timeout=600, env={**os.environ, **environment})
        self.assertEqual(done.returncode, code, done.stderr[-2000:])
        return done.stdout.splitlines(), done.stderr

    def compare(self, cases):
        """cases: (line, expected answer)."""
        answers, _ = self.ask([line for line, _ in cases])
        self.assertEqual(len(answers), len(cases))
        for (line, expected), answer in zip(cases, answers):
            if answer != expected: self.fail(f'{line[:300]}\n  gives   {answer[:300]}\n  expected {expected[:300]}')

    def rows(self, name):
        lines = (DATA / name).read_text(encoding='ascii').splitlines()
        return [line.split(' ') for line in lines if not line.startswith('#')]

    def test_vectors_of_nist(self):
        rows = self.rows('acvp-sha2.txt')
        self.assertEqual({row[0] for row in rows}, {'sha256', 'sha512'})
        self.compare([(f'{name} {message}', sum_) for name, message, sum_ in rows])

    def test_hmac_vectors_of_rfc_4231(self):
        large = 'aa' * 131
        self.compare([(f'hmac {key} {hexadecimal(data)}', tag) for key, data, tag in (
            ('0b' * 20, b'Hi There', 'b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7'),
            (b'Jefe'.hex(), b'what do ya want for nothing?', '5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843'),
            ('aa' * 20, b'\xdd' * 50, '773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe'),
            (bytes(range(1, 26)).hex(), b'\xcd' * 50, '82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b'),
            (large, b'Test Using Larger Than Block-Size Key - Hash Key First', '60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54'),
            (large, b'This is a test using a larger than block-size key and a larger than block-size data. The key needs to be hashed '
                    b'before being used by the HMAC algorithm.', '9b09ffa71b942fcb27635fbcd5b0e944bfdc63644f0713938a7f51535c3a35e2'))])
        # Case 5 truncates the tag, which this library refuses.
        self.compare([(f'check {"0c" * 20} {b"Test With Truncation".hex()} a3b6167473100ee06e0c796c2955552b', 'Error.WrongTag')])

    def test_hkdf_vectors_of_rfc_5869(self):
        run = lambda first, last: bytes(range(first, last + 1)).hex()
        self.compare([
            (f'hkdf {"0b" * 22} {run(0, 12)} {run(0xf0, 0xf9)} 42',
             '3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865'),
            (f'hkdf {run(0, 0x4f)} {run(0x60, 0xaf)} {run(0xb0, 0xff)} 82',
             'b11e398dc80327a1c8e7f78c596a49344f012eda2d4efad8a050cc4c19afa97c59045a99cac7827271cb41c65e590e09'
             'da3275600c2f09b8367793a9aca3db71cc30c58179ec3e87c14c01d5c1f3434f1d87'),
            (f'hkdf {"0b" * 22} - - 42', 'Error.NoLabel')])  # case 3 has no label, which this library wants

    def test_vectors_of_wycheproof(self):
        cases = []
        for result, key, message, tag in self.rows('wycheproof-hmac-sha256.txt'):
            whole = result == 'valid' and len(tag) == 64  # half of the file is about tags of 16 bytes
            cases.append((f'check {key} {message} {tag}', 'ok' if whole else 'Error.WrongTag'))
            if whole: cases.append((f'hmac {key} {message}', tag))
        self.assertGreater(sum(answer == 'ok' for _, answer in cases), 30)
        for result, key, salt, label, size, out in self.rows('wycheproof-hkdf-sha256.txt'):
            expected = 'Error.NoLabel' if label == '-' else out if result == 'valid' else 'Error.BadLength'
            cases.append((f'hkdf {key} {salt} {label} {size}', expected))
        self.compare(cases)

    def test_random_input_against_python(self):
        rng, cases = random.Random(302), []
        for _ in range(500):
            key, data, salt, label = (rng.randbytes(rng.randint(low, high)) for low, high in ((1, 200), (0, 400), (0, 100), (1, 100)))
            size = rng.choice((1, 31, 32, 33, rng.randint(1, 600)))
            k, d, s, l = map(hexadecimal, (key, data, salt, label))
            first, second = sorted(rng.randint(0, len(data)) for _ in range(2))
            tag, derived = hmac.digest(key, data, 'sha256'), hkdf(key, salt, label, size)
            cases += [(f'sha256 {d}', hashlib.sha256(data).hexdigest()), (f'sha512 {d}', hashlib.sha512(data).hexdigest()),
                      (f'pieces256 {d} {first} {second}', hashlib.sha256(data).hexdigest()),
                      (f'pieces512 {d} {first} {second}', hashlib.sha512(data).hexdigest()),
                      (f'hmac {k} {d}', tag.hex()), (f'check {k} {d} {tag.hex()}', 'ok'),
                      (f'hkdf {k} {s} {l} {size}', derived.hex()),
                      (f'hkdf-hmac {k} {s} {l} {size}', hmac.digest(derived, salt, 'sha256').hex())]
        self.compare(cases)

    def test_pieces_cut_at_every_position(self):
        cases = []
        for name, length in (('256', 150), ('512', 280)):  # over two blocks each
            data = random.Random(7).randbytes(length)
            right = hashlib.new('sha' + name, data).hexdigest()
            places = [(first, second) for first in range(length + 1) for second in ({first, length, min(first + 1, length), (first + length) // 2})]
            cases += [(f'pieces{name} {data.hex()} {first} {second}', right) for first, second in places]
        self.compare(cases)

    def test_lengths_at_and_over_the_limits(self):
        def bytes_(count): return 'a5' * count or '-'
        def hkdf_line(salt=1, label=1, size=32, name='hkdf'): return f'{name} 01 {bytes_(salt)} {bytes_(label)} {size}'
        def hkdf_bytes(salt=1, label=1, size=32): return hkdf(b'\1', b'\xa5' * salt, b'\xa5' * label, size).hex()
        self.compare([
            ('hmac - 00', 'Error.Empty'), (f'hmac {bytes_(65537)} 00', 'Error.TooLong'),
            (f'hmac {bytes_(65536)} 00', hmac.digest(b'\xa5' * 65536, b'\0', 'sha256').hex()),
            ('sha256 -', hashlib.sha256().hexdigest()), ('pieces512 - 0 0', hashlib.sha512().hexdigest()), ('hmac 01 -', hmac.digest(b'\1', b'', 'sha256').hex()),
            ('same - -', 'Error.Empty'), ('same 01 -', 'Error.Empty'), ('same - 01', 'Error.Empty'), ('same 0102 0102', 'ok'),
            ('same 0102 0103', 'Error.Different'), ('same 0102 010200', 'Error.Different'), ('same 0102 01', 'Error.Different'),
            (hkdf_line(label=0), 'Error.NoLabel'), (hkdf_line(label=1024), hkdf_bytes(label=1024)), (hkdf_line(label=1025), 'Error.LabelTooLong'),
            (hkdf_line(salt=0), hkdf_bytes(salt=0)), (hkdf_line(salt=65536), hkdf_bytes(salt=65536)), (hkdf_line(salt=65537), 'Error.SaltTooLong'),
            (hkdf_line(size=0), 'Error.BadLength'), (hkdf_line(size=8160), hkdf_bytes(size=8160)), (hkdf_line(size=8161), 'Error.BadLength'),
            (hkdf_line(size=0, name='hkdf-hmac'), 'Error.BadLength'), (hkdf_line(size=8161, name='hkdf-hmac'), 'Error.BadLength'),
            (hkdf_line(size=8160, name='hkdf-hmac'), hmac.digest(bytes.fromhex(hkdf_bytes(size=8160)), b'\xa5', 'sha256').hex())])

    def test_every_changed_bit_and_length_of_a_tag_is_refused(self):
        tag = hmac.digest(b'key', b'data', 'sha256')
        wrong = [tag[:at] + bytes([tag[at] ^ 1 << bit]) + tag[at + 1:] for at in range(32) for bit in range(8)]
        wrong += [tag[:size] for size in range(32)] + [tag + b'\0', tag + tag, tag[1:] + tag[:1]]
        self.compare([(f'check {b"key".hex()} {b"data".hex()} {hexadecimal(item)}', 'Error.WrongTag') for item in wrong]
                     + [(f'check {b"key".hex()} {b"data".hex()} {tag.hex()}', 'ok')])

    # One line for each way into C, with the key that memory.c looks for.
    LINES = (f'sha256 {b"abc".hex()}', f'hmac {KEY.hex()} 00', f'pieces512 {b"abc".hex()} 1 2', f'hkdf {KEY.hex()} 00 01 40',
             f'hkdf-hmac {KEY.hex()} 00 01 40', f'check {KEY.hex()} 00 {hmac.digest(KEY, bytes(1), "sha256").hex()}', 'same 01 01')

    def watched(self, lines, program=None, fail_at=0):
        """The answers, the number of requests for memory, and the blocks that still held the key."""
        answers, said = self.ask(lines, program, LD_PRELOAD=str(self.memory()), FAIL_AT=str(fail_at), KEY=KEY.decode())
        found = re.fullmatch(r'requests (\d+), failed (\d), key left in (\d+) freed and (\d+) live blocks\n', said)
        self.assertTrue(found, said)
        requests, failed, freed, live = map(int, found.groups())
        self.assertEqual(failed, 0 < fail_at <= requests)
        return answers, requests, (freed, live)

    def memory(self):
        path = self.folder.path / 'memory.so'
        return path if path.exists() else self.folder.compile('memory.so', '-shared', '-fPIC', DATA / 'memory.c')

    def test_each_allocation_that_fails_gives_an_error(self):
        right, requests, left = self.watched(self.LINES)
        self.assertEqual((left, len(right)), ((0, 0), len(self.LINES)))
        self.assertNotIn('Error', ''.join(right))
        self.memory()
        # Starting OpenSSL is the first hundred requests, where 3.0 follows a null pointer unless `ready`
        # asks for the global context. Later ones are mostly tables that OpenSSL fills once: a sample, with
        # each request of the last call, which makes nothing for the first time.
        some = [*range(1, 100), *range(100, requests, 23), *range(requests - 60, requests + 1)]

        def one(number):
            answers, _, left = self.watched(self.LINES, fail_at=number)
            wrong = [answer for answer, good in zip(answers, right) if answer not in (good, 'Error.OutOfMemory', 'Error.LibraryFailed')]
            return (number, wrong, left, len(answers)) if wrong or left != (0, 0) or len(answers) != len(right) else None
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual([bad for bad in pool.map(one, some) if bad], [])

    def test_a_key_is_wiped_however_it_ends(self):
        program = self.folder.build('keys', (DATA / 'keys.crk').read_text(encoding='utf-8'))
        tag = hmac.digest(KEY, b'data', 'sha256')[0]
        expected = [str(tag), f'7 {tag}', str(tag), str(tag), 'Error.WrongTag', 'Error.BadLength', 'Error.Stop']
        answers, _, left = self.watched((), program)
        self.assertEqual((answers, left), (expected, (0, 0)))
        # The same watch finds a key that is freed without a wipe, and one that is not freed.
        self.folder.write('careless.c', 'void *CRYPTO_malloc(unsigned long, const char *, int); void CRYPTO_free(void *, const char *, int);\n'
                                        '#include <string.h>\nint main(void) { for (int i = 0; i < 3; i++) { char *a = CRYPTO_malloc(16, 0, 0);\n'
                                        f'memcpy(a, "{KEY.decode()}", 16); if (i) CRYPTO_free(a, 0, 0); }} }}\n')
        self.assertEqual(self.watched((), self.folder.compile('careless', self.folder.path / 'careless.c'))[2], (2, 1))

    def test_address_and_undefined_behaviour_sanitizers(self):
        self.folder.build('keys', (DATA / 'keys.crk').read_text(encoding='utf-8'))
        options = ('-std=c11', '-O1', '-w', '-fsanitize=address,undefined', '-fno-sanitize-recover=all')
        lines = [*self.LINES, 'hmac - 00', 'sha256 -', 'sha512 -', 'pieces256 - 0 0', 'hmac 01 -', 'hkdf 01 - 01 8160', 'hkdf 01 - 01 0', 'same - -', 'check 01 - -']
        right, _ = self.ask(lines)
        checked = self.folder.compile('checked-cases', *options, self.folder.path / 'cases/module.c')
        self.assertEqual(self.ask(lines, checked), (right, ''))
        checked = self.folder.compile('checked-keys', *options, self.folder.path / 'keys/module.c')
        answers, said = self.ask((), checked)
        self.assertEqual((len(answers), said), (7, ''))

    def test_the_comparison_and_the_version_are_those_of_the_library(self):
        def with_function(name, source):
            self.folder.write(f'{name}.c', source)
            return self.ask(self.LINES, LD_PRELOAD=str(self.folder.compile(f'{name}.so', '-shared', '-fPIC', self.folder.path / f'{name}.c')))[0]
        right, _ = self.ask(self.LINES)
        self.assertEqual(with_function('different', 'int CRYPTO_memcmp(const void *a, const void *b, unsigned long n) { return 1; }\n'),
                         [*right[:5], 'Error.WrongTag', 'Error.Different'])
        self.assertEqual(with_function('newer', 'unsigned OPENSSL_version_major(void) { return 4; }\n'), ['Error.WrongVersion'] * 6 + ['ok'])

    def test_a_function_of_openssl_that_fails_gives_an_error(self):
        right, _ = self.ask(self.LINES)
        hashes, derivations = (2,), (3, 4)  # the lines that use them
        for name, lines in {'EVP_DigestInit_ex': hashes, 'EVP_DigestUpdate': hashes, 'EVP_DigestFinal_ex': hashes,
                            'EVP_PKEY_derive_init': derivations, 'EVP_PKEY_CTX_set_hkdf_md': derivations, 'EVP_PKEY_CTX_set1_hkdf_salt': derivations,
                            'EVP_PKEY_CTX_set1_hkdf_key': derivations, 'EVP_PKEY_CTX_add1_hkdf_info': derivations, 'EVP_PKEY_derive': derivations}.items():
            self.folder.write(f'{name}.c', '#include <stdlib.h>\nint %s(void) { return atoi(getenv("GIVES")); }\n' % name)
            library = self.folder.compile(f'{name}.so', '-shared', '-fPIC', self.folder.path / f'{name}.c')
            for gives in ('0', '-2'):
                with self.subTest(name=name, gives=gives):
                    self.assertEqual(self.ask(self.LINES, LD_PRELOAD=str(library), GIVES=gives)[0],
                                     ['Error.LibraryFailed' if at in lines else answer for at, answer in enumerate(right)])

    def test_a_failure_is_remembered_and_leaves_no_part_of_a_key(self):
        program = self.folder.build('failures', '''import "crypto:hkdf"
import "crypto:secret"
import "crypto:sha256"
error Error { include hkdf.Error, include sha256.Error }
fn main() -> Error!void {
    let key = try secret.from_bytes("key")
    mut out = [96]u8 { repeat 7 }
    hkdf.derive_bytes(ref key, "salt", "label", mut out) catch |why| { print(error_name(why)) }
    mut sum = 0
    for byte in view(out) { sum += byte as i32 }
    print(sum)
    mut hash = try sha256.start()
    sha256.add(mut hash, "lost") catch |why| { print(error_name(why)) }
    sha256.add(mut hash, "kept") catch |why| { print(error_name(why)) }
    let digest = sha256.finish(move hash) catch |why| { print(error_name(why)); return }
    print(digest[0])
}
''')
        self.folder.write('part.c', '#define _GNU_SOURCE\n#include <dlfcn.h>\n#include <string.h>\n'
                                    'int EVP_PKEY_derive(void *c, unsigned char *out, unsigned long *size) { memset(out, 9, 64); return 0; }\n'
                                    'int EVP_DigestUpdate(void *c, const void *data, unsigned long size) { static int calls; if (!calls++) return 0;\n'
                                    'return ((int (*)(void *, const void *, unsigned long))dlsym(RTLD_NEXT, "EVP_DigestUpdate"))(c, data, size); }\n')
        library = self.folder.compile('part.so', '-shared', '-fPIC', self.folder.path / 'part.c')
        self.assertEqual(self.ask((), program, LD_PRELOAD=str(library))[0], ['Error.LibraryFailed', '0', *['Error.LibraryFailed'] * 3])

    def test_no_configuration_file_is_read(self):
        # This file leaves OpenSSL without a hash. A C program that does not switch it off obeys.
        self.folder.write('none.cnf', 'openssl_conf = start\n[start]\nproviders = all\n[all]\nbase = one\n[one]\nactivate = 1\n')
        self.folder.write('plain.c', 'unsigned char *SHA256(const unsigned char *, unsigned long, unsigned char *);\n'
                                     'int main(void) { unsigned char sum[32]; return SHA256(sum, 0, sum) ? 0 : 3; }\n')
        plain, config = self.folder.compile('plain', self.folder.path / 'plain.c'), str(self.folder.path / 'none.cnf')
        self.ask((), plain)
        self.ask((), plain, code=3, OPENSSL_CONF=config)
        self.assertEqual(self.ask(self.LINES, OPENSSL_CONF=config), self.ask(self.LINES))

    def test_the_declarations_match_the_headers(self):
        names = ('crypto', 'err', 'evp', 'hmac', 'kdf', 'sha')
        self.folder.write('all.h', ''.join(f'#include <openssl/{name}.h>\n' for name in names))
        if subprocess.run([CLANG, '-fsyntax-only', '-w', self.folder.path / 'all.h'], capture_output=True, timeout=60).returncode:
            self.skipTest('needs the headers of OpenSSL (the package libssl-dev)')
        self.folder.build('declared', (DATA / 'cases.crk').read_text(encoding='utf-8'), '--foreign-header', 'all.h')

    def test_the_programs_of_the_page(self):
        checksum, cookie, webhook = documented().values()
        self.folder.write('report.txt', 'a report\n' * 2000)
        expected = hashlib.sha256((self.folder.path / 'report.txt').read_bytes()).hexdigest() + '\n'
        for name, program, said in (('checksum', checksum, expected), ('cookie', cookie, 'refused: Error.WrongTag\n'),
                                    ('webhook', webhook, 'accepted\nrefused: Error.WrongTag\n')):
            with self.subTest(name):
                done = subprocess.run([self.folder.build(name, program)], cwd=self.folder.path, capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, said, ''))


if __name__ == '__main__':
    unittest.main()
