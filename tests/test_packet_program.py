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
    yield valid_case('only frame overhead', [(1, b''), (3, b''), (1, b''), (2, b'')] * 17)
    yield valid_case('mixed lengths and repeated tags', [(2, b''), (2, b'x' * 255), (3, b'y' * 256), (2, b'z')])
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

    def build_visitor(self, source, name, optimize):
        obj = self.folder / (name + '.o')
        pic = [] if sys.platform == 'win32' else ['-fPIC']
        subprocess.run(['clang', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', *pic,
                        '-c', source, '-o', obj], check=True, timeout=30)
        ir = checked(ROOT / 'examples/native-c-packets/main.crk')
        folder = self.folder / name
        build_clang(ir, folder, target='native', optimize=optimize, native_artifact='exe', foreign_objects=[obj])
        return folder / host_target().program_name

    @unittest.skipUnless(shutil.which('clang'), 'Clang required for the native callback example')
    def test_synchronous_frame_visitor_stops_at_first_failure(self):
        # A checksum rejection from Crank must stop C before it parses another
        # header. A later framing error must also suppress all partial output.
        bad = bytes.fromhex('01 00 00 02')
        extra = [
            ('rejected then invalid', bad + bytes.fromhex('04 00 00'), 1, b'checksum mismatch\n'),
            ('rejected then valid', bad + frame(2, b'x'), 1, b'checksum mismatch\n'),
            ('late truncation', frame(1, b'x') * 512 + b'\x02', 1, b'truncated frame\n'),
            valid_case('shared state', [(i % 3 + 1, bytes([i % 256])) for i in range(1025)]),
        ]
        # Each stream exceeds the 65539-byte window. On full reads the next
        # header, payload or checksum straddles the boundary. Shorter reads
        # are valid too and must still deliver each complete frame exactly once.
        largest = b'\xff' * 65535
        for split in (1, 2, 3, 4, 65535):
            extra.append(valid_case(f'frame split after {split}', [
                (2, largest[:-split]), (3, largest), (1, b'after'),
            ]))
        extra.append(valid_case('split before checksum', [(1, b''), (2, b'x' * 65532)]))
        full = frame(3, largest)
        extra.extend([
            ('two full windows', full * 2 + b'\x01', 1, b'truncated frame\n'),
            ('missing final checksum', full + full[:-1], 1, b'truncated frame\n'),
            ('late rejection', full + bad + b'\x04\0\0', 1, b'checksum mismatch\n'),
        ])
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                name = 'visitor-release' if optimize else 'visitor-debug'
                program = self.build_visitor(ROOT / 'examples/native-c-packets/frames.c', name, optimize)
                self.compare([program], extra)

    @unittest.skipUnless(shutil.which('clang'), 'Clang required for the native callback example')
    def test_frame_visitor_refuses_inconsistent_progress(self):
        stub = self.folder / 'stub.c'
        stub.write_text("""
#include <stdint.h>
#include <stddef.h>
struct Progress { size_t consumed; int32_t status; };
struct Progress visit_frames(const uint8_t *wire, size_t n, void *state,
                             int32_t (*visit)(void *, const uint8_t *, size_t)) {
    (void)state;
    (void)visit;
    switch (wire[0]) {
        case 1: return (struct Progress){0, 0};     /* success without consuming input */
        case 2: return (struct Progress){n, 1};     /* no partial frame left */
        case 3: return (struct Progress){n + 1, 1}; /* outside the window */
        case 4: return (struct Progress){0, 1};     /* full window without progress */
        default: return (struct Progress){0, 9};    /* unknown status */
    }
}
""")
        program = self.build_visitor(stub, 'visitor-stub', False)
        for tag in range(1, 6):
            with self.subTest(tag=tag):
                wire = bytes([tag]) * (65539 if tag == 4 else 1)
                result = subprocess.run([program], input=wire, capture_output=True, timeout=10)
                self.assertEqual((result.returncode, result.stdout),
                                 (1, b'unexpected frame visitor status\n'), result.stderr)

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
