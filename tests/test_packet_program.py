"""Run the packet protocol's byte and exit-status vectors through each implementation."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build as build_clang
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / 'examples/packet-report.crk'
PORTS = ROOT / 'benchmarks/programs/packets'


def frame(tag, payload):
    body = bytes([tag]) + len(payload).to_bytes(2, 'little') + payload
    return body + bytes([sum(body) % 256])


def valid_case(label, records):
    wire = b''.join(frame(tag, payload) for tag, payload in records)
    digest = 1
    for byte in wire:
        digest = (257 * digest + byte) % 65521
    tags = [tag for tag, _ in records]
    size = sum(len(payload) for _, payload in records)
    counts = ' '.join(str(tags.count(tag)) for tag in (1, 2, 3))
    return label, wire, 0, f'frames {len(records)} bytes {size} tags {counts} digest {digest}\n'.encode()


def vectors():
    # Fixed wire and output anchor the generator to a hand-decodable example.
    sample = bytes.fromhex('01 00 00 01 03 02 00 00 ff 04')
    yield 'sample', sample, 0, b'frames 2 bytes 2 tags 1 0 1 digest 30396\n'
    yield valid_case('empty', [])
    yield valid_case('mixed', [(2, b''), (3, b'\x00\n\xff'), (1, bytes(range(256))), (3, b'')])
    yield valid_case('max payload', [(1, b'\xff' * 65535)])
    for label, bad, error in (
        ('partial header', b'\xff\x00', 'truncated frame'),
        ('unknown tag', b'\x04\xff\xff', 'invalid tag'),
        ('zero tag', b'\x00\x00\x00\x00', 'invalid tag'),
        ('partial payload', b'\x01\x00\x01\x00', 'truncated frame'),
        ('missing checksum', b'\x03\x02\x00\x00\xff', 'truncated frame'),
        ('empty checksum corrupt', b'\x03\x00\x00\x02', 'checksum mismatch'),
        ('payload corrupt', b'\x03\x02\x00\x01\xff\x04', 'checksum mismatch'),
    ):
        yield label, sample + bad, 1, (error + '\n').encode()


class PacketProgramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.ir = checked(PROGRAM)

    def compare(self, command, extra=()):
        for label, wire, status, output in (*vectors(), *extra):
            with self.subTest(case=label, program=command[0]):
                result = subprocess.run(command, input=wire, capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout), (status, output),
                                 result.stderr.decode(errors='replace'))

    def test_interpreter(self):
        self.compare([sys.executable, ROOT / 'crank', 'run', PROGRAM, '--steps', '4000000'])

    @unittest.skipUnless(shutil.which('clang'), 'Clang required for native Uni')
    def test_native(self):
        folder = self.folder / 'native'
        build_clang(self.ir, folder, target='native', optimize=True, native_artifact='exe')
        self.compare([folder / host_target().program_name])

    @unittest.skipUnless(shutil.which('clang'), 'Clang required for the native callback example')
    def test_synchronous_frame_visitor_stops_at_first_failure(self):
        example = ROOT / 'examples/native-c-packets'
        obj = self.folder / 'frames.o'
        pic = [] if sys.platform == 'win32' else ['-fPIC']
        subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', *pic,
                        '-c', example / 'frames.c', '-o', obj], check=True, timeout=30)
        ir = checked(example / 'main.crk')
        # A checksum rejection from Crank must stop C before it parses another
        # header. A later framing error must also suppress all partial output.
        bad = bytes.fromhex('01 00 00 02')
        extra = [
            ('rejected then invalid', bad + bytes.fromhex('04 00 00'), 1, b'checksum mismatch\n'),
            ('rejected then valid', bad + frame(2, b'x'), 1, b'checksum mismatch\n'),
            ('late truncation', frame(1, b'x') * 512 + b'\x02', 1, b'truncated frame\n'),
            valid_case('shared state', [(i % 3 + 1, bytes([i % 256])) for i in range(1025)]),
        ]
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                folder = self.folder / ('visitor-release' if optimize else 'visitor-debug')
                build_clang(ir, folder, target='native', optimize=optimize,
                            native_artifact='exe', foreign_objects=[obj])
                self.compare([folder / host_target().program_name], extra)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang and Node required')
    def test_clang_wasm(self):
        folder = self.folder / 'clang'
        build_clang(self.ir, folder, target='wasm', optimize=True)
        self.compare(['node', ROOT / 'runtime/js/wasm-call.mjs', folder])

    @unittest.skipUnless(shutil.which('node'), 'Node required for direct Wasm')
    def test_direct_wasm(self):
        folder = self.folder / 'direct'
        build_direct(self.ir, folder)
        self.compare(['node', ROOT / 'runtime/js/wasm-call.mjs', folder])

    def check_port(self, compiler, args):
        if not shutil.which(compiler):
            self.skipTest(f'{compiler} required for standalone port')
        subprocess.run([compiler, *args], check=True, timeout=90)
        self.compare([self.port_path(compiler)])

    def port_path(self, name):
        return self.folder / (name + ('.exe' if sys.platform == 'win32' else ''))

    def test_c(self):
        compiler = 'clang' if sys.platform == 'win32' else 'cc'
        self.check_port(compiler, ['-std=c11', '-O3', '-Wall', '-Wextra', '-Werror',
                                   *host_target().link_options(), PORTS / 'main.c', '-o', self.port_path(compiler)])

    def test_rust(self):
        self.check_port('rustc', ['-O', PORTS / 'main.rs', '-o', self.port_path('rustc')])

    def test_go(self):
        self.check_port('go', ['build', '-o', self.port_path('go'), PORTS / 'main.go'])

    def test_zig(self):
        self.check_port('zig', ['build-exe', PORTS / 'main.zig', '-O', 'ReleaseSafe',
                                f'-femit-bin={self.port_path("zig")}'])
