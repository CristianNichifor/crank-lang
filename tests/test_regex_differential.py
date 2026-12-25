"""Bounded byte-pattern differential cases against Python's regex engine."""
import itertools
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def cases():
    """Generate valid shared syntax; adapt only Crank's strict end anchor."""
    bodies = (b'', b'a', b'.', b'a*a', b'a?a', b'a+b?c*', b'.*a', b'[^a]+',
              b'[\\-]', b'[a-c0-9]', b'[\\]\\-]+',
              b'\\n?', b'\\$+', b'\\\\', b'\x00', b'\xff', b'[\x00-\xff]*',
              b'[^\x00-\x7f]', b'[a-z]*[a-z]?', b'[\x3f-\x40\x7f-\x80\xbf-\xc0]')
    patterns = [(body, start, end) for body in bodies[:8] for start, end in
                itertools.product((False, True), repeat=2)]
    patterns.extend((body, False, False) for body in bodies[8:])
    rng = random.Random(20261218)
    atoms = (b'a', b'b', b'.', b'[ab]', b'[^a]', b'[a-c]', b'\\n', b'\\$', b'\xff')
    quantifiers = (b'', b'?', b'*', b'+')
    for _ in range(12):
        body = b''.join(rng.choice(atoms) + rng.choice(quantifiers)
                        for _ in range(rng.randrange(1, 5)))
        patterns.append((body, bool(rng.randrange(2)), bool(rng.randrange(2))))
    inputs = [bytes(chars) for length in range(4)
              for chars in itertools.product(b'ab', repeat=length)]
    inputs.extend((b'a\n', b'\na', b'\n', b'\x00', b'\xff', b'\x00\xff',
                   b'$\\', b']--]', b'c9', b'?', b'@', b'\x7f', b'\x80', b'\xbf', b'\xc0',
                   'éa🙂ba'.encode(), b'b' * 16 + b'aa\n'))
    for raw in (b'a|b', b'^a|b$', b'^a$|^b$', b'a*|b+c?', b'a|b|ab',
                b'a|a*b', b'a?|a*b', b'a|a*b?$', b'a?|b', b'b|a+b+', b'a?|^b*a$', b'ba*|a?b?|^a+b$',
                b'^a?|b?$', b'^a*|^b?|b*$', b'a+$|b?', b'\xff*|.$', b'[|]|a', b'a\\|b|c'):
        yield raw, re.compile(raw.replace(b'$', b'\\Z')), inputs
    for body, start, end in patterns:
        raw = (b'^' if start else b'') + body + (b'$' if end else b'')
        # Python's $ can also match before a final LF; Crank always requires
        # the true end of the input. All other generated syntax agrees.
        oracle = re.compile((b'\\A' if start else b'') + body + (b'\\Z' if end else b''))
        yield raw, oracle, inputs


def literal(data, ty='u8'):
    # Arrays permit bytes that a Crank UTF-8 string literal cannot contain.
    return f'[{len(data)}]{ty} {{ ' + ', '.join(map(str, data)) + ' }'


def leftmost_longest(oracle, data, offset=0):
    # Force each candidate end with a lookahead on the original input. Slicing
    # would move strict anchors and Python's search prefers earlier branches.
    candidates = []
    for end in range(len(data) + 1):
        suffix = rb'(?=[\s\S]{%d}\Z)' % (len(data) - end)
        hit = re.compile(b'(?:' + oracle.pattern + b')' + suffix).search(data, offset)
        if hit:
            candidates.append((hit.start(), -hit.end()))
    if candidates:
        start, negative_end = min(candidates)
        return start, -negative_end


def match_offsets(oracle, data):
    offset = 0
    while offset <= len(data):
        hit = leftmost_longest(oracle, data, offset)
        if hit is None:
            return
        start, end = hit
        yield hit
        offset = end + (start == end)


def split_fields(oracle, data, limit=None):
    # Python sub prefers the first alternative. Use the same independently
    # enumerated leftmost-longest spans as the search oracle instead.
    if limit == 0:
        return []
    parts = []
    previous = 0
    for start, end in match_offsets(oracle, data):
        if limit is not None and len(parts) + 1 == limit:
            break
        parts.append(data[previous:start])
        previous = end
    parts.append(data[previous:])
    return parts


def literal_cases():
    # re.escape additionally quotes whitespace, #, & and ~. Crank accepts
    # those bytes verbatim and rejects backslashes before them.
    for start in range(0, 256, 16):
        data = bytes(range(start, start + 16))
        expected = b''.join(bytes([b]) if b in b' \t\n\r\v\f#&~' else re.escape(bytes([b]))
                            for b in data)
        yield data, expected


def fixture():
    corpus = list(cases())
    inputs = corpus[0][2]
    count = len(inputs)
    width = max(map(len, inputs))
    exhausted = 65535
    assert width < 255
    samples = ', '.join(literal(data.ljust(width, b'\0')) for data in inputs)
    lengths = ', '.join(str(len(data)) for data in inputs)
    lines = ['import "core:regex"', 'import "core:option"',
             'fn verify(pattern: ref regex.Pattern, expected: []u8, offsets: []u16, first: usize) {',
             f'    let samples = [{count}][{width}]u8 {{ {samples} }}',
             f'    let lengths = [{count}]usize {{ {lengths} }}',
             '    mut hit_index: usize = 0',
             '    for sample_index in 0..expected.len {',
             '        let i = first + sample_index',
             '        let sample = samples[i]',
             '        let input = sample[0..lengths[i]]',
             '        match regex.find(ref pattern, input) {',
             f'            option.Option.None {{ assert_equal(offsets[hit_index], {exhausted}) }}',
             '            option.Option.Some(hit) { assert_equal(hit.start * 256 + hit.end, offsets[hit_index] as usize) }',
             '        }',
             '        mut position = regex.cursor()',
             '        for expected_hit in offsets[hit_index..offsets.len] {',
             '            hit_index += 1',
             '            match regex.next_match(ref pattern, input, mut position) {',
             f'                option.Option.None {{ assert_equal(expected_hit, {exhausted}) break }}',
             '                option.Option.Some(hit) { assert_equal(hit.start * 256 + hit.end, expected_hit as usize) }',
             '            }',
             '        }',
             '        let next = regex.next_match(ref pattern, input, mut position)',
             '        assert(!option.is_some(ref next))',
             '        let search = regex.is_match(ref pattern, input)',
             '        let full = regex.full_match(ref pattern, input)',
             '        if search != (expected[sample_index] & 1 != 0) or full != (expected[sample_index] & 2 != 0) {',
             '            print("input index", i, "search", search, "full", full, "expected bits", expected[sample_index])',
             '            assert(false)',
             '        }', '    }', '    assert_equal(hit_index, offsets.len)', '}']
    for index, (raw, oracle, inputs) in enumerate(corpus):
        expected = bytes((oracle.search(data) is not None) + 2 * (oracle.fullmatch(data) is not None)
                         for data in inputs)
        # Bound each interpreter test's steps while walking cursors to exhaustion.
        middle = len(inputs) // 2
        for first, last in ((0, middle), (middle, len(inputs))):
            # A u16 holds both offsets. A sentinel terminates each input's matches.
            offsets = []
            for data in inputs[first:last]:
                offsets.extend(start * 256 + end for start, end in match_offsets(oracle, data))
                offsets.append(exhausted)
            lines.extend([
                f'test "pattern {index}: {raw.hex()} inputs {first} to {last - 1}" {{',
                f'    let pattern = try regex.compile({literal(raw)})',
                f'    verify(ref pattern, {literal(expected[first:last])}, {literal(offsets, "u16")}, {first})',
                '}',
            ])
        for sample, data in enumerate((b'abab\xff\n', 'éa🙂ba'.encode())):
            lines.append(f'test "pattern {index}: {raw.hex()} split and replace {sample}" {{')
            lines.append(f'    let pattern = try regex.compile({literal(raw)})')
            replacement = b'$1\x00'
            fields = split_fields(oracle, data)
            limit = 2 + index % 3
            limited = split_fields(oracle, data, limit)
            result = replacement.join(fields)
            lengths = bytes(map(len, fields))
            lines.extend([
                f'    let expected = {literal(result)}',
                f'    mut out = [{len(result) + 1}]u8 {{ repeat 42 }}',
                f'    let count = try regex.replace_all(ref pattern, {literal(data)}, {literal(replacement)}, mut out)',
                '    assert_equal(count, expected.len)',
                '    for i in 0..count { assert_equal(out[i], expected[i]) }',
                '    assert_equal(out[count], 42)',
                # Splitting into at most N fields replaces at most N - 1 separators.
                f'    let edited = {literal(replacement.join(limited))}',
                f'    mut scratch = [{limit - 1}]regex.Match {{ repeat regex.Match {{ start: 0, end: 0 }} }}',
                f'    mut dest = [{len(replacement.join(limited)) + 1}]u8 {{ repeat 42 }}',
                f'    let n = try regex.replace_limit(ref pattern, {literal(data)}, {literal(replacement)}, mut scratch, mut dest)',
                '    assert_equal(n, edited.len)',
                '    assert(dest[0..n] == edited)',
                '    assert_equal(dest[n], 42)',
                f'    let lengths = {literal(lengths)}',
                f'    let input = {literal(data)}',
                '    let fields = regex.split(ref pattern, input)',
                '    mut field_index: usize = 0',
                '    mut offset: usize = 0',
                '    for field in fields {',
                '        assert_equal(field.len, lengths[field_index] as usize)',
                '        assert(field == expected[offset..offset + field.len])',
                f'        offset += field.len + {len(replacement)}',
                '        field_index += 1',
                '    }',
                '    assert_equal(field_index, lengths.len)',
                f'    let limited = regex.split_limit(ref pattern, input, {limit})',
                f'    let sizes = {literal(bytes(map(len, limited)))}',
                f'    let contents = {literal(b"".join(limited))}',
                '    field_index = 0',
                '    offset = 0',
                '    for field in limited {',
                '        assert_equal(field.len, sizes[field_index] as usize)',
                '        assert(field == contents[offset..offset + field.len])',
                '        offset += field.len',
                '        field_index += 1',
                '    }',
                '    assert_equal(field_index, sizes.len)',
                '}',
            ])
    for data, expected in literal_cases():
        lines.extend([
            f'test "literal bytes starting at {data[0]}" {{',
            f'    let data = {literal(data)}',
            f'    let expected = {literal(expected)}',
            '    mut out = [32]u8 { repeat 0 }',
            '    let count = try regex.escape_literal(data, mut out)',
            '    assert_equal(count, expected.len)',
            '    for i in 0..count { assert_equal(out[i], expected[i]) }',
            '    let pattern = try regex.compile(out[0..count])',
            '    assert(regex.full_match(ref pattern, data))',
            '}',
        ])
    return '\n'.join(lines) + '\n'


class RegexDifferentialTests(unittest.TestCase):
    def run_backend(self, backend):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'regex-differential.crk'
            path.write_text(fixture(), encoding='utf-8')
            result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'test', str(path),
                                     '--backend', backend], cwd=ROOT, capture_output=True,
                                    text=True, timeout=600)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        count = 4 * len(list(cases())) + len(list(literal_cases()))
        self.assertIn(f'{count}/{count} tests passed', result.stdout)

    @unittest.skipUnless(shutil.which('clang'), 'Clang required')
    def test_native(self):
        from native_fixture import run_passing_tests
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'regex-differential.crk'
            path.write_text(fixture(), encoding='utf-8')
            run_passing_tests(path, 4 * len(list(cases())) + len(list(literal_cases())))

    def test_interpreter(self):
        self.run_backend('interpreter')

    @unittest.skipUnless(shutil.which('node'), 'Node required')
    def test_direct_wasm(self):
        self.run_backend('direct-wasm')

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node'), 'Clang and Node required')
    def test_clang_wasm(self):
        self.run_backend('wasm')


if __name__ == '__main__':
    unittest.main()
