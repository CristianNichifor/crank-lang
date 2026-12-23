"""core:json_lines finds LF and copies fragments in bulk past a short byte loop.

An independent byte-at-a-time model checks every consumed offset, value, error
and scratch byte around the probe, word, vector and room boundaries.
"""
import json
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CRANK = [sys.executable, ROOT / 'crank']
SCRATCH = 96
PROGRAM = '''import "core:bytes"
import "core:io"
import "core:json_lines"

fn digest(data: []u8) -> u32 {
    mut sum: u32 = 7
    for byte in data { sum = (sum * 31 + byte as u32) % 65521 }
    return sum
}

fn report(data: []u8, width: usize, pause: bool, scratch: mut []u8) -> json_lines.Error!void {
    mut reader = json_lines.new(mut scratch)
    mut at: usize = 0
    while true {
        mut end = at + width
        if end > data.len { end = data.len }
        let done = end == data.len
        mut seen = false
        at += try json_lines.feed(mut reader, data[at..end], done, fn [copy pause, mut seen](value) {
                print("v", value.raw.len, digest(value.raw))
                seen = true
                return !pause
        })
        print("u", at)
        if done and at == end and !seen { return }
    }
}

fn main(host: Host) -> io.Error!void {
    mut heap = system_allocator()
    let input = try io.read_stream(host.stdin, mut heap)
    mut at: usize = 0
    while at < input.len {
        let count = bytes.read_le(u16, view(input), at) as usize
        let width = bytes.read_le(u16, view(input), at + 2) as usize
        let limit = bytes.read_le(u16, view(input), at + 4) as usize
        let pause = input[at + 6] == 1
        at += 7
        mut scratch = [96]u8 { repeat 255 }
        report(input[at..at + count], width, pause, mut scratch[0..limit]) catch |why| { print(error_name(why)) }
        print("s", digest(scratch))
        at += count
    }
}
'''


def digest(data):
    total = 7
    for byte in data:
        total = (total * 31 + byte) % 65521
    return total


def reject_constant(name):
    raise ValueError(name)


def expected(data, width, limit, pause):
    """The specified behavior, one byte at a time and without any search."""
    scratch, used, at, out = bytearray(b'\xff' * SCRATCH), 0, 0, []

    def close():
        out.append(f's {digest(scratch)}')
        return out

    while True:
        end = min(at + width, len(data))
        done, seen = end == len(data), False
        while at < end or (done and used):
            start = at
            while at < end and data[at] != 10:
                if used + at - start == limit:
                    out.append('Error.LineTooLong')
                    return close()
                at += 1
            line, terminated = data[start:at], at < end
            at += terminated
            if used or not (terminated or done):
                scratch[used:used + len(line)] = line
                used += len(line)
                line = bytes(scratch[:used])
            if not (terminated or done):
                continue
            used = 0
            if not line or (terminated and line == b'\r'):
                continue
            try:
                json.loads(line.decode('utf-8'), parse_constant=reject_constant)
            except UnicodeDecodeError:
                out.append('Error.InvalidUtf8')
                return close()
            except ValueError:
                out.append('Error.InvalidSyntax')
                return close()
            value = line.strip(b' \t\r')
            out.append(f'v {len(value)} {digest(value)}')
            seen = True
            if pause:
                break
        out.append(f'u {at}')
        if done and at == end and not seen:
            return close()


def text(size):
    """A valid JSON line of exactly this many bytes."""
    return b'7' * size if size < 2 else b'"' + b'x' * (size - 2) + b'"'


def cases():
    # LF at every offset around the 8-byte probe, whole words and 16-byte
    # vectors, with a room one short, exact and one spare.
    for size in [*range(0, 28), 31, 32, 33, 40, 63, 64, 65]:
        for limit in {max(size - 1, 0), size, size + 1}:
            yield text(size) + b'\n1', size + 2, limit, False
            yield text(size), max(size, 1), limit, False
    # The room is what remains after a buffered fragment.
    line = text(30) + b'\r\n' + text(9) + b'\n[1,2]'
    for width in range(1, len(line) + 1):
        for limit in (30, 31, 96):
            yield line, width, limit, width % 2 == 0
    # A short chunk continues a line, ends it at every offset and opens others,
    # with a room that is one short, exact and one spare for the whole chunk.
    for width in (1, 8, 22, 23, 24):
        for tail in range(width):
            data = text(width + tail) + b'\n2\r\n\n[3]\n' + text(width)
            for limit in {width + tail, 2 * width - 1, 2 * width, 2 * width + 1}:
                yield data, width, limit, tail % 2 == 0
    # An LF past the limit in the same chunk must not rescue the line.
    yield text(20) + b'\n' + text(40) + b'\n1\n', 96, 39, False
    # Bytes that a word search can confuse with LF: 0x0B directly after it and
    # 0x8A, which differs from it only in the high bit.
    for size in range(6, 20):
        yield text(size) + b'\n\x0b\n', 64, 64, False
        yield b'"' + b'x' * size + b'\xc2\x8a\xe2\x8a\x8a"\n2\n', 64, 64, True
        yield b'"' + b'x' * size + b'\xc2\n\x8a"\n', 64, 64, False
    chooser = random.Random(299)
    pieces = [b'null', b'', b'\r', b' 1 ', b'{"k":[1,2.5e3,"\xc3\xa9"]}', b'[1,]', text(17), text(48), b'\xff' * 12]
    for _ in range(120):
        rows = chooser.choices(pieces, weights=[4, 2, 1, 2, 6, 1, 4, 3, 1], k=chooser.randrange(1, 5))
        yield (b'\n'.join(rows) + chooser.choice([b'', b'\n', b'\r\n']), chooser.randrange(1, 100),
               chooser.choice([17, 25, 48, 96]), chooser.random() < .5)


class JsonLinesScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.program = Path(folder.name) / 'scan.crk'
        cls.program.write_text(PROGRAM)

    def check(self, backend):
        batch = list(cases())
        reached = {row.split()[0] for case in batch for row in expected(*case)}
        self.assertEqual(reached, {'v', 'u', 's', 'Error.LineTooLong', 'Error.InvalidUtf8', 'Error.InvalidSyntax'})
        # Stay within the interpreter's output budget.
        for first in range(0, len(batch), 150):
            part = batch[first:first + 150]
            frames = b''.join(struct.pack('<HHHB', len(data), width, limit, pause) + data
                              for data, width, limit, pause in part)
            run = subprocess.run([*CRANK, 'run', '--backend', backend, '--steps', '20000000', self.program],
                                 input=frames, capture_output=True, timeout=300, cwd=ROOT)
            self.assertEqual(run.returncode, 0, run.stderr.decode()[-3000:])
            lines = iter(run.stdout.decode().splitlines())
            for case in part:
                for row in expected(*case):
                    self.assertEqual(next(lines, None), row, case)
            self.assertIsNone(next(lines, None))

    def test_interpreter(self):
        self.check('interpreter')

    def test_native(self):
        self.check('native')

    def test_clang_wasm(self):
        self.check('wasm')

    def test_direct_wasm(self):
        self.check('direct-wasm')


if __name__ == '__main__':
    unittest.main()
