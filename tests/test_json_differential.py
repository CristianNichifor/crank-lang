"""JSON grammar, borrowed spellings, traversal and UTF-8 decoding, checked on all backends."""
import io
import itertools
import json
from pathlib import Path
import random
import struct
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/json-differential.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')


class Number(str):
    """Keep number grammar independent of Python's integer and float ranges."""


class Object(list):
    """Retain duplicate member names and their values for nesting checks."""


def reject_constant(spelling):
    raise ValueError(spelling)


def depth(value):
    if isinstance(value, Object):
        return 1 + max((depth(member) for _, member in value), default=0)
    if isinstance(value, list):
        return 1 + max((depth(element) for element in value), default=0)
    return 0


def oracle(data):
    """A strict UTF-8 document, with a syntax-only number and depth contract."""
    try:
        # Passing bytes to json.loads would also accept UTF-16/32 and a BOM.
        value = json.loads(data.decode('utf-8'), strict=True, parse_int=Number,
                           parse_float=Number, parse_constant=reject_constant,
                           object_pairs_hook=Object)
    except ValueError:
        return None
    if depth(value) > 64:
        return None
    kind = {type(None): 'Null', bool: 'Boolean', Number: 'Number', str: 'String',
            list: 'Array', Object: 'Object'}[type(value)]
    return kind, data.strip(b' \t\r\n')


def decoded_record(raw):
    try:
        text = json.loads(raw.decode()).encode('utf-8')
    except UnicodeEncodeError:
        return b'Error.InvalidUtf8\n'
    if len(text) > 64:
        return b'Error.NoRoom\n'
    return f'{len(text)}\n'.encode() + text + b'\n'


def integer_records(raw):
    if any(c in raw for c in b'.eE'):
        return b'Error.InvalidSyntax\n' * 2
    # Valid JSON has no redundant leading zeros. Bound the conversion before
    # Python's own decimal digit limit can reject a valid long integer.
    if len(raw.lstrip(b'-')) > 20:
        return b'Error.JsonNumberOutOfRange\n' * 2
    value = int(raw)
    decimal = f'{value}\n'.encode()
    return b''.join(decimal if low <= value < high else b'Error.JsonNumberOutOfRange\n'
                    for low, high in ((-(1 << 63), 1 << 63), (0, 1 << 64)))


def child_records(raw):
    # raw_decode returns character offsets. Slice before encoding so multibyte
    # characters and escaped spellings both retain their exact source bytes.
    decoder = json.JSONDecoder(parse_int=Number, parse_float=Number)
    text = raw.decode()
    obj = text.startswith('{')
    at = 1
    while True:
        while text[at] in ' \r\n\t,':
            at += 1
        if at == len(text) - 1:
            yield b'end\n'
            return
        key = b''
        if obj:
            _, end = decoder.raw_decode(text, at)
            key = text[at:end].encode()
            at = text.index(':', end) + 1
            while text[at] in ' \r\n\t':
                at += 1
        _, end = decoder.raw_decode(text, at)
        child = text[at:end].encode()
        kind, _ = oracle(child)
        yield f'Kind.{kind} {len(key)} {len(child)}\n'.encode()
        yield key + child
        at = end


def cases():
    seeds = [
        b'', b' ', b'\x00', b'\xef\xbb\xbfnull', b'\xff\xfe0\x00',
        b'true', b'false', b'null', b'True', b'NaN', b'Infinity', b'-Infinity',
        b'1' * 5000, b'1e' + b'9' * 5000, b'-0.0e+99999',
        b'[]', b'{}', b'[ ]', b'{ }',
        b'{"a":1,"a":2}', b'{"":0,"\\u0000":[], "a":{}}',
        b'[1, {"a":[true,null,-4.5e+2]}, 3, ""]',
        b'[{}, [], [[], {}]]', b'{"a":[{},{"b":[]},{}],"c":{}}',
        b'[1,]', b'{"a":1,}', b'[1 2]', b'{1:2}', b'{"a":}', b'{"a" 1}',
        b'[{]}', b'{[}]', b'[null:true]', b'null null',
        b'"\\u0000\\uFFFF"', b'"\\uD800"', b'"\\uDC00"', b'"\\uD83D\\uDE00"',
        b'"\\u000"', b'"\\u123X"', b'"\\u12345"', b'"\\u+001"',
        b'"\\uD800\\u0000"', b'"\\u0000\\uD800"',
        b'"\\u1234\\u"', b'"\\\\u0000"', b'"\\/"',
        '"é🙂\u2028"'.encode(), '{"é🙂":null}'.encode(),
        b'"\xc2\x80\xe0\xa0\x80\xed\x9f\xbf\xf4\x8f\xbf\xbf"',
        b'"\xc0\x80"', b'"\xe0\x80\x80"', b'"\xed\xa0\x80"',
        b'"\xf0\x80\x80\x80"', b'"\xf4\x90\x80\x80"', b'"\xf5\x80\x80\x80"',
    ]
    yield from seeds
    for limit in (-(1 << 63), 0, 1 << 63, 1 << 64):
        for delta in range(-2, 3):
            whole = str(limit + delta).encode()
            for suffix in (b'', b'.0', b'e+00'):
                yield whole + suffix
    for digits in (19, 20, 21, 64):
        whole = b'9' * digits
        for sign, suffix in itertools.product((b'', b'-'), (b'', b'.5', b'E-10', b'.', b'e+')):
            yield sign + whole + suffix
    yield b'-0'
    yield b'{"a":1,"\\u0061":2,"a":3, "a:b\\\"":-1.30e-02}'
    yield '{"é":[1,2], "🙂": "é🙂"}'.encode()
    for code in (0, 0x7f, 0x80, 0x7ff, 0x800, 0xd7ff, 0xd800, 0xdbff,
                 0xdc00, 0xdfff, 0xe000, 0xffff, 0x10000, 0x10ffff):
        yield json.dumps(chr(code)).encode()
    for count in (63, 64, 65):
        yield b'"' + b'\\u007f' * count + b'"'
    yield b'"' + b'x' * 65 + b'\\udfff"'
    yield json.dumps(''.join(map(chr, range(32)))).encode()

    # Every byte, both literal and after a backslash in a string.
    for byte in range(256):
        yield b'"' + bytes([byte]) + b'"'
        yield b'"\\' + bytes([byte]) + b'"'

    # Sweep multibyte sequences across the UTF-8 validator's word boundaries.
    # Bad continuations, truncated sequences and out-of-range scalars never
    # qualify as JSON syntax errors, even when the JSON prefix is invalid.
    for offset in range(16):
        for sequence in (b'\xc2\x80', b'\xe0\xa0\x80', b'\xf4\x8f\xbf\xbf',
                         b'\xc2A', b'\xe0\xa0', b'\xed\xa0\x80', b'\xf4\x90\x80\x80'):
            yield b'"' + b'x' * offset + sequence + b'"'
            yield b'?' + b' ' * offset + sequence

    # Products expose interactions among sign, leading zero, decimal point,
    # and incomplete or repeated exponent signs.
    for parts in itertools.product(
        (b'', b'-', b'+', b'--'),
        (b'', b'0', b'1', b'12', b'01', b'00'),
        (b'', b'.', b'.0', b'.1', b'..1'),
        (b'', b'e', b'E+', b'e0', b'e-2', b'e+2', b'e--1'),
    ):
        yield b''.join(parts)

    # JSON's whitespace is deliberately smaller than Unicode's.
    for space in (b' ', b'\t', b'\r', b'\n', b'\v', b'\f', b'\0',
                  '\u00a0'.encode(), '\u2028'.encode(), '\ufeff'.encode()):
        yield space + b'true' + space
        yield b'[' + space + b'0,' + space + b'1' + space + b']'
        yield b'{"a"' + space + b':' + space + b'1}'

    for count in (63, 64, 65, 66):
        yield b'[' * count + b'0' + b']' * count
        yield b'[' * count + b']' * count
        yield b'{"a":' * count + b'0' + b'}' * count
        opening = [b'[' if i % 2 else b'{"k":' for i in range(count)]
        closing = [b']' if i % 2 else b'}' for i in reversed(range(count))]
        yield b''.join(opening) + b'[]' + b''.join(closing)
        # A duplicate key must not hide an excessive depth.
        yield b'{"a":' + b'[' * count + b'0' + b']' * count + b',"a":0}'

    # Truncate representative nested structures and strings at every position.
    for data in seeds[12:]:
        if len(data) < 100:
            for end in range(len(data)):
                yield data[:end]

    rng = random.Random(20261218)
    values = (None, True, False, 0, -19, 1.25, '', 'é🙂', '\x00\n"\\', '\ud800')

    def generated(level):
        if level == 0:
            return rng.choice(values)
        mode = rng.randrange(3)
        if mode == 0:
            return rng.choice(values)
        if mode == 1:
            return [generated(level - 1) for _ in range(rng.randrange(4))]
        return {rng.choice(('', 'a', 'é', '\n')) + str(i): generated(level - 1)
                for i in range(rng.randrange(4))}

    alphabet = b'[]{}:,012eE+-."\\ntfrux \t\r\n\x00\xff'
    for _ in range(120):
        data = json.dumps(generated(4), ensure_ascii=True).encode()
        yield data
        yield b'\t ' + data + b' \r\n'
        # Insert, delete and replace at arbitrary syntax boundaries.
        at = rng.randrange(len(data))
        replacement = bytes([rng.choice(alphabet)])
        yield data[:at] + replacement + data[at:]
        yield data[:at] + data[at + 1:]
        yield data[:at] + replacement + data[at + 1:]


class JsonDifferentialTests(unittest.TestCase):
    def test_syntax_import_avoids_numeric_tables(self):
        from crank_lang.frontend.modules import BUNDLED_CORE, ModuleLoader
        loader = ModuleLoader()
        entry = ROOT / 'json-syntax-only.crk'
        loader.inline_sources[entry] = ('import "core:json"\n'
                                        'fn main() -> json.Error!void { let value = try json.parse("1") }')
        _, _, diagnostics, sources = loader.load(entry)
        self.assertEqual(diagnostics, [])
        paths = {Path(path) for path in sources}
        self.assertIn(BUNDLED_CORE / 'json.crk', paths)
        for name in ('parse.crk', 'pow5.crk', 'json_number.crk'):
            self.assertNotIn(BUNDLED_CORE / name, paths)

    def test_bounded_json_lines(self):
        # Split the raw bytes before decoding. A scalar, escape or CRLF may
        # straddle a chunk. Only a terminated line may be empty CRLF.
        def records(data, limit):
            lines = data.split(b'\n')
            for index, line in enumerate(lines):
                if len(line) > limit:
                    yield b'Error.LineTooLong'
                    return
                if not line or (index < len(lines) - 1 and line == b'\r'):
                    continue
                try:
                    value = json.loads(line.decode('utf-8'), parse_int=Number,
                                       parse_float=Number, parse_constant=reject_constant,
                                       object_pairs_hook=Object)
                except UnicodeDecodeError:
                    yield b'Error.InvalidUtf8'
                    return
                except ValueError:
                    yield b'Error.InvalidSyntax'
                    return
                if depth(value) > 64:
                    yield b'Error.NestingLimit'
                    return
                yield line.strip(b' \t\r')

        streams = [
            (0, b'\n\n'), (0, b'0\n'), (1, b'1\r\n'), (2, b'1\r\n'),
            (4, b'null\ntrue\nnull'), (4, b'null\nfalse\n0'),
            (8, b'\r\n\n\r'), (8, b'1\n \n2'), (8, b'1\n[0,]\n2'),
            (8, b'true\n1e+'), (8, b'false\n"\xf0\x9f\x99'), (8, b'?\xff\n'),
            (8, b'"\xed\xa0\x80"\n'), (8, b'NaN\n'), (8, b'1 2\n'),
            (128, ' \t{"é":1,"é":2,"🙂":"\\uD83D\\uDE00"}\r\n\n-0.123E+5\n[true,null]'.encode()),
            (256, b'[' * 64 + b']' * 64 + b'\n' + b'[' * 65 + b']' * 65),
            (256, b'1' * 256 + b'\n' + b'1' * 257),
        ]
        frames = bytearray()
        expected = []
        for limit, data in streams:
            for width in sorted({1, 2, 3, 5, 8, 13, len(data), len(data) + 1}):
                frames.extend(struct.pack('<HHH', len(data), width, limit))
                frames.extend(data)
                expected.append((data, limit, width, [*records(data, limit), b'end']))
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend',
                                      backend, '--steps', '10000000', FIXTURE.with_name('json-lines.crk')],
                                     input=frames, capture_output=True, timeout=300, cwd=ROOT)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                output = io.BytesIO(run.stdout)
                for data, limit, width, lines in expected:
                    for line in lines:
                        self.assertEqual(output.readline(), line + b'\n', (data, limit, width))
                self.assertEqual(output.read(), b'')

    def test_strict_grammar_and_raw_spelling(self):
        inputs = list(dict.fromkeys(cases()))
        expected = [oracle(data) for data in inputs]
        self.assertGreater(sum(result is not None for result in expected), 100)
        self.assertGreater(sum(result is None for result in expected), 100)
        # Keep each response within the interpreter's 64 KiB output budget.
        for start in range(0, len(inputs), 1100):
            self.check_batch(inputs[start:start + 1100], expected[start:start + 1100])

    def check_batch(self, inputs, expected):
        framed = b''.join(struct.pack('<I', len(data)) + data for data in inputs)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend',
                                      backend, '--steps', '10000000', FIXTURE],
                                     input=framed, capture_output=True,
                                     timeout=300, cwd=ROOT)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                output = io.BytesIO(run.stdout)
                for index, (data, result) in enumerate(zip(inputs, expected)):
                    message = f'case {index}: {data[:200]!r}'
                    line = output.readline()
                    if result is None:
                        try:
                            data.decode('utf-8')
                        except UnicodeDecodeError:
                            self.assertEqual(line, b'Error.InvalidUtf8\n', message)
                        else:
                            self.assertEqual(line, b'invalid\n', message)
                    else:
                        kind, raw = result
                        self.assertEqual(line, f'Kind.{kind} {len(raw)}\n'.encode(), message)
                        self.assertEqual(output.read(len(raw) + 1), raw + b'\n', message)
                        if kind == 'Number':
                            record = integer_records(raw)
                            self.assertEqual(output.read(len(record)), record, message)
                        elif kind == 'String':
                            record = decoded_record(raw)
                            self.assertEqual(output.read(len(record)), record, message)
                        elif kind in ('Array', 'Object'):
                            for record in child_records(raw):
                                self.assertEqual(output.read(len(record)), record, message)
                self.assertEqual(output.read(), b'')


if __name__ == '__main__':
    unittest.main()
