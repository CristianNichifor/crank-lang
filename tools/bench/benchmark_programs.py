"""Validate the command-line workloads, then benchmark their frozen binaries."""
import argparse
import base64
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from applications.config_check import oracle as config_oracle
from applications.kv import oracle as kv_oracle
from applications.log_summary import oracle as log_oracle
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, build as build_direct
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path


ROOT = Path(__file__).resolve().parents[2]
SOURCES = {'expressions': 'expression-evaluator', 'packets': 'packet-report'}
# Standard competitor workloads; kept apart from SOURCES, which frozen-baseline
# experiments (scalar locals, error results) iterate.
STANDARD = {'nbody': 'nbody', 'binary-trees': 'binary-trees', 'word-count': 'word-count',
            'json': 'json', 'sort': 'sort', 'group-by': 'group-by'}
# Library examples used by bench_changed.py. Split-once also has competitor ports.
LIBRARY = {'identifier-intern': 'identifier-intern', 'split-once': 'split-once'}
APPLICATIONS = {'log-summary': 'log_summary', 'config-check': 'config_check', 'kv': 'kv'}
WORKLOADS = {**SOURCES, **STANDARD, **APPLICATIONS}
# Keep the default local suite unchanged. CI selects explicit groups from the full set.
ALL_WORKLOADS = {**WORKLOADS, 'hash-mix': 'hash-mix', 'split-once': 'split-once'}
EXTRA_COMPILERS = ('blood', 'goose')
BLOOD_ENV = {'BLOOD_TOOLCHAIN': 'local', 'BLOOD_TOOLCHAIN_AUTO': '0', 'BLOOD_CALLS': 'off'}
# Workloads that reject empty stdin live beside their ports, outside the
# examples corpus, which runs every example without input.
PORT_SOURCES = {'nbody', 'binary-trees', 'hash-mix', 'read-input', 'json', 'sort', 'group-by', 'fmt-ints', 'fmt-mixed', 'typed-errors', 'random', 'split-once', 'random-fill', 'reading-queue'}


def source_path(workload: str) -> Path:
    if workload == 'task-read-group':
        return ROOT / 'tests' / 'fixtures' / 'task-file-read-group.crk'
    if workload in APPLICATIONS:
        return ROOT / 'applications' / APPLICATIONS[workload] / 'main.crk'
    if workload in PORT_SOURCES:
        return ROOT / 'benchmarks' / 'programs' / workload / 'main.crk'
    return ROOT / 'examples' / ({**WORKLOADS, **LIBRARY}[workload] + '.crk')
WASM = ('clang-wasm', 'direct-wasm')
NATIVE = ('unified-release', 'c', 'rust', 'go')
SIZES = ('small', 'medium', 'large')
# Rounds of the native runs per size; Wasm, with a Node process each, takes --samples.
NATIVE_ROUNDS = {'small': 41, 'medium': 41, 'large': 21}
SEED = 173205
BOOTSTRAP = 2000
NODE_FLAGS = ['--no-wasm-lazy-compilation']


@dataclass(frozen=True)
class Case:
    name: str
    data: bytes
    stdout: bytes
    status: int = 0
    # Arguments after the program, and (name, bytes) of the files in its working
    # directory. A case with either runs in a new folder of its own.
    args: tuple = ()
    files: tuple = ()
    # None leaves platform-dependent diagnostics outside the case contract.
    stderr: bytes | None = None

    # None skips filesystem validation. An empty tuple requires an empty directory.
    final_files: tuple | None = None

    def stdout_record(self, data):
        # The largest KV batch prints about 16 MiB per engine. Store a fingerprint
        # only after check_outcome has compared the actual bytes with the oracle.
        if self.final_files is not None:
            return {'bytes': len(data), 'sha256': digest(data)}
        return data.decode('ascii')

    def metadata(self):
        found = {'bytes': len(self.data), 'sha256': digest(self.data),
                 'expected_stdout': self.stdout_record(self.stdout), 'expected_status': self.status}
        if self.stderr is not None: found['expected_stderr'] = self.stderr.decode('ascii')
        if self.args: found['args'] = list(self.args)
        if self.files: found['files'] = {name: digest(content) for name, content in self.files}
        if self.final_files is not None:
            found['expected_final_files'] = {name: digest(content) for name, content in self.final_files}
        return found


def digest(data):
    return hashlib.sha256(data).hexdigest()


def expressions():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (32, 2048, 32768))):
        rng = random.Random(SEED + i)
        lines, total = [], 0
        for line in range(count):
            a, b, c, d = (rng.randrange(1, 100) for _ in range(4))
            # The expected value comes from the chosen tree; no port or eval
            # parses the rendered expression to establish its expected output.
            forms = [(f'{a}-{b}*{c}+{d}', a - b*c + d),
                     (f'-({a}+{b}) * ({c}-{d})', -(a+b)*(c-d)),
                     (f'({a}*{b}-{c})- -{d}', a*b-c+d),
                     (f'--{a}\t+ {b} * -({c}+{d})', a-b*(c+d))]
            expr, value = forms[line % len(forms)]
            lines.append(expr)
            total += value
            assert -(2**31) <= total < 2**31
        wire = '\r\n'.join(lines).encode('ascii')
        cases.append(Case(name, wire, f'{count} {total}\n'.encode()))
    cases.extend([Case('empty', b'\r\n\t   \n', b'0 0\n'),
                  Case('minimum', b'-2147483647-1', b'1 -2147483648\n')])
    for name, wire in {
        'missing-close': b'1+2\n(4*5', 'missing-operand': b'4+',
        'non-ascii': b'1\n\xff', 'literal-overflow': b'-2147483648',
        'add-overflow': b'2147483647+1-1', 'mul-overflow': b'46341*46341',
        'unary-overflow': b'-(-2147483647-1)', 'sum-overflow': b'2147483647\n1',
        'depth': b'(' * 33 + b'1' + b')' * 33, 'input-limit': b' ' * (2**20 + 1),
    }.items():
        cases.append(Case(name, wire, b'error\n', 1))
    return cases


def packet_case(name, frames):
    wire = bytearray()
    counts = Counter()
    payload_bytes = 0
    for tag, payload in frames:
        counts[tag] += 1
        payload_bytes += len(payload)
        header = bytes([tag]) + len(payload).to_bytes(2, 'little')
        wire.extend(header + payload + bytes([(sum(header) + sum(payload)) % 256]))
    checksum = 1
    for byte in wire:
        checksum = (checksum * 257 + byte) % 65521
    output = (f'frames {sum(counts.values())} bytes {payload_bytes} tags '
              f'{counts[1]} {counts[2]} {counts[3]} digest {checksum}\n').encode()
    return Case(name, bytes(wire), output)


def packets():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (12, 512, 8192))):
        rng = random.Random(SEED + i)
        frames = [(rng.randint(1, 3), rng.randbytes(rng.randrange(257))) for _ in range(count)]
        cases.append(packet_case(name, frames))
    cases.extend([packet_case('empty', []), packet_case('zero-length', [(3, b'')]),
                  packet_case('max-length', [(2, bytes(range(255)) * 257)])])
    prefix = cases[0].data
    for name, suffix, message in [
        ('short-header', b'\x00\x00', 'truncated frame'),
        ('unknown-tag', b'\x00\xff\xff', 'invalid tag'),
        ('partial-payload', b'\x01\x02\x00x', 'truncated frame'),
        ('missing-checksum', b'\x02\x00\x00', 'truncated frame'),
        ('bad-checksum', b'\x03\x01\x00\xff\x00', 'checksum mismatch'),
    ]:
        cases.append(Case(name, prefix + suffix, (message + '\n').encode(), 1))
    return cases


NBODY_PLANETS = (
    (4.84143144246472090e+00, -1.16032004402742839e+00, -1.03622044471123109e-01,
     1.66007664274403694e-03, 7.69901118419740425e-03, -6.90460016972063023e-05, 9.54791938424326609e-04),
    (8.34336671824457987e+00, 4.12479856412430479e+00, -4.03523417114321381e-01,
     -2.76742510726862411e-03, 4.99852801234917238e-03, 2.30417297573763929e-05, 2.85885980666130812e-04),
    (1.28943695621391310e+01, -1.51111514016986312e+01, -2.23307578892655734e-01,
     2.96460137564761618e-03, 2.37847173959480950e-03, -2.96589568540237556e-05, 4.36624404335156298e-05),
    (1.53796971148509165e+01, -2.59193146099879641e+01, 1.79258772950371181e-01,
     2.68067772490389322e-03, 1.62824170038242295e-03, -9.51592254519715870e-05, 5.15138902046611451e-05),
)


def nbody_energies(steps):
    """Python float is IEEE binary64; the operation order matches every port."""
    pi = 3.141592653589793
    bodies = [[0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.0 * pi * pi]]
    bodies += [[x, y, z, vx * 365.24, vy * 365.24, vz * 365.24, m * (4.0 * pi * pi)]
               for x, y, z, vx, vy, vz, m in NBODY_PLANETS]
    px = py = pz = 0.0
    for b in bodies:
        px += b[3] * b[6]
        py += b[4] * b[6]
        pz += b[5] * b[6]
    sun = bodies[0]
    sun[3], sun[4], sun[5] = -px / sun[6], -py / sun[6], -pz / sun[6]

    def energy():
        e = 0.0
        for i, a in enumerate(bodies):
            e += 0.5 * a[6] * (a[3] * a[3] + a[4] * a[4] + a[5] * a[5])
            for b in bodies[i + 1:]:
                dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
                e -= a[6] * b[6] / math.sqrt(dx * dx + dy * dy + dz * dz)
        return int(e * 1000000000.0)

    before = energy()
    pairs = [(a, b) for i, a in enumerate(bodies) for b in bodies[i + 1:]]
    for _ in range(steps):
        for a, b in pairs:
            dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
            d2 = dx * dx + dy * dy + dz * dz
            mag = 0.01 / (d2 * math.sqrt(d2))
            mi, mj = a[6] * mag, b[6] * mag
            a[3] -= dx * mj
            a[4] -= dy * mj
            a[5] -= dz * mj
            b[3] += dx * mi
            b[4] += dy * mi
            b[5] += dz * mi
        for b in bodies:
            b[0] += 0.01 * b[3]
            b[1] += 0.01 * b[4]
            b[2] += 0.01 * b[5]
    return before, energy()


def count_failures(limit_digits, too_large):
    return [Case(name, wire, b'error\n', 1) for name, wire in {
        'empty-input': b'', 'only-newline': b'\n', 'sign': b'+5', 'space': b'5 ',
        'two-newlines': b'5\n\n', 'too-many-digits': b'0' * (limit_digits + 1), 'too-large': too_large,
    }.items()]


def nbody():
    cases = []
    for name, steps in [*zip(SIZES, (1000, 20000, 200000)), ('tiny', 10), ('zero', 0)]:
        before, after = nbody_energies(steps)
        cases.append(Case(name, f'{steps}\n'.encode(), f'{before} {after}\n'.encode()))
    cases.append(Case('no-newline', b'000000003', ('%d %d\n' % nbody_energies(3)).encode()))
    return cases + count_failures(9, b'100000001')


def binary_trees_output(n):
    nodes = lambda depth: 2 ** (depth + 1) - 1  # a perfect tree of this depth
    lines = [f'stretch tree of depth {n + 1} check {nodes(n + 1)}']
    for depth in range(4, n + 1, 2):
        iterations = 2 ** (n - depth + 4)
        lines.append(f'{iterations} trees of depth {depth} check {iterations * nodes(depth)}')
    lines.append(f'long lived tree of depth {n} check {nodes(n)}')
    return ('\n'.join(lines) + '\n').encode()


def binary_trees():
    cases = [Case(name, f'{n}\n'.encode(), binary_trees_output(n))
             for name, n in [*zip(SIZES, (8, 14, 17)), ('tiny', 4), ('odd', 5)]]
    cases.append(Case('no-newline', b'04', binary_trees_output(4)))
    return cases + count_failures(2, b'21') + [Case('too-small', b'3', b'error\n', 1)]


def word_count_case(name, wire):
    words = wire.split()
    counts = Counter(words)
    output = (f'words {len(words)} distinct {len(counts)} max {max(counts.values(), default=0)} '
              f'squares {sum(c * c for c in counts.values())}\n').encode()
    return Case(name, wire, output)


def word_count():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (1000, 100000, 1000000))):
        rng = random.Random(SEED + i)
        letters = bytes(range(33, 127))
        vocabulary = [bytes(rng.choices(letters, k=rng.randint(1, 12))) for _ in range(20000)]
        # Log-uniform ranks give a few frequent words and a long tail.
        picks = [vocabulary[int(len(vocabulary) ** rng.random()) - 1] for _ in range(count)]
        separators = [b' ', b' ', b'\n', b'\t', b'\r\n', b'  ']
        cases.append(word_count_case(name, b''.join(w + rng.choice(separators) for w in picks)))
    cases += [word_count_case('empty', b''), word_count_case('blank', b' \r\n\t '),
              word_count_case('tiny', b'a bb a\nccc bb a'), word_count_case('edges', b'!~ ~! !~'),
              word_count_case('word-boundaries', b'\t1234567 12345678\r\n123456789 12345678 1234567890!~abcd')]
    for name, wire in {'non-ascii': b'ok \xc3\xa9', 'control': b'a\x00b', 'delete': b'a \x7f',
                       'vertical-tab': b'a\x0bb', 'form-feed': b'a\x0cb',
                       'invalid-lane': b'1234567\xffvalidword',
                       'invalid-tail': b'12345678\x7f'}.items():
        cases.append(Case(name, wire, b'error\n', 1))
    return cases


def typed_errors_output(rounds):
    seed, total, failures = 1, 0, 0
    for index in range(rounds):
        seed = (seed * 75 + 74) % 65537
        rest, value, failed = seed, 0, seed == 0
        for k in range(5):
            failed = failed or (index % 8 == 7 and k == 3)
            value = value * 10 + rest % 10
            rest //= 10
        if failed or value == 100000: failures += 1
        else: total = (total + value) % 1000003
    return f'{total}\n{failures}\n'.encode()


def typed_errors():
    """A parser that fails on one input in eight; the input is the number of rounds."""
    cases = [Case(name, f'{rounds}\n'.encode(), typed_errors_output(rounds))
             for name, rounds in [*zip(SIZES, (2000, 20000, 200000)), ('tiny', 9)]]
    cases.append(Case('no-newline', b'0000016', typed_errors_output(16)))
    return cases + [Case(name, wire, b'error\n', 1) for name, wire in {
        'empty-input': b'', 'zero': b'0', 'sign': b'+5', 'too-many-digits': b'10000000'}.items()]


def hash_mix_output(n):
    """The B1 oracle: FNV-1a and an xxhash-style round at u32 and u64 over bytes 0, 1, 2, ..."""
    m64, m32 = (1 << 64) - 1, (1 << 32) - 1
    fnv64, fnv32, h64, h32 = 14695981039346656037, 2166136261, 0, 0
    for i in range(n):
        byte = i & 255
        fnv64 = ((fnv64 ^ byte) * 1099511628211) & m64
        fnv32 = ((fnv32 ^ byte) * 16777619) & m32
        x = (h64 + i * 14029467366897019727) & m64
        h64 = ((((x << 31) | (x >> 33)) & m64) * 11400714785074694791) & m64
        y = (h32 + (i & m32) * 2246822519) & m32
        h32 = ((((y << 13) | (y >> 19)) & m32) * 2654435761) & m32
    return f'{fnv64} {fnv32} {h64} {h32}\n'.encode()


def hash_mix():
    cases = [Case(name, f'{n}\n'.encode(), hash_mix_output(n))
             for name, n in [*zip(SIZES, (10000, 200000, 2000000)), ('tiny', 3), ('zero', 0)]]
    return cases + count_failures(9, b'100000001')


def identifier_intern_case(name, wire):
    ids, checksum, total = {}, 0, 0
    pos = 0
    while pos < len(wire):
        byte = wire[pos]
        if chr(byte).isascii() and (chr(byte).isalpha() or byte == 95):
            start = pos
            pos += 1
            while pos < len(wire) and chr(wire[pos]).isascii() and (chr(wire[pos]).isalnum() or wire[pos] == 95):
                pos += 1
            checksum += ids.setdefault(wire[start:pos], len(ids))
            total += 1
        elif 32 <= byte <= 126 or byte in (9, 10, 13):
            pos += 1
        else:
            return Case(name, wire, b'error\n', 1)
    output = (f'identifiers {total} distinct {len(ids)} bytes {sum(map(len, ids))} '
              f'checksum {checksum}\n').encode()
    return Case(name, wire, output)


def identifier_intern():
    """Source-like text: frequent keywords, a log-uniform tail of identifiers,
    numbers and punctuation, so most lookups hit and a few insert."""
    keywords = [b'fn', b'let', b'mut', b'return', b'if', b'else', b'while', b'try', b'import', b'export']
    head = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_'
    tail = head + '0123456789'
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (200, 20000, 200000))):
        rng = random.Random(SEED + i)
        vocabulary = [(rng.choice(head) + ''.join(rng.choices(tail, k=rng.randint(0, 15)))).encode()
                      for _ in range(5000)]
        parts = []
        for _ in range(count):
            roll = rng.random()
            if roll < 0.3:
                parts.append(rng.choice(keywords) + b' ')
            elif roll < 0.9:
                parts.append(vocabulary[int(len(vocabulary) ** rng.random()) - 1])
                parts.append(rng.choice([b'(', b')', b', ', b'.', b' = ', b';\n', b' ', b' + ']))
            else:
                parts.append(str(rng.randrange(100000)).encode() + b' ')
        cases.append(identifier_intern_case(name, b''.join(parts)))
    cases += [identifier_intern_case('empty', b''),
              identifier_intern_case('tiny', b'fn foo(a1, _b) { foo + a1 * 12x9; }'),
              identifier_intern_case('digits', b'123 4a5 a_1_ _'),
              identifier_intern_case('non-ascii', b'ok \xc3\xa9'), identifier_intern_case('control', b'a\x00b')]
    return cases


def random_output(n):
    """The core:random oracle: xoshiro256** seeded 2024 through splitmix64."""
    m64 = (1 << 64) - 1
    seed, state = 2024, []
    for _ in range(4):
        seed = (seed + 0x9E3779B97F4A7C15) & m64
        z = ((seed ^ (seed >> 30)) * 0xBF58476D1CE4E5B9) & m64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & m64
        state.append(z ^ (z >> 31))

    def rotl(x, k):
        return ((x << k) | (x >> (64 - k))) & m64

    def next_u64():
        s = state
        result = (rotl((s[1] * 5) & m64, 7) * 9) & m64
        t = (s[1] << 17) & m64
        s[2] ^= s[0]; s[3] ^= s[1]; s[1] ^= s[2]; s[0] ^= s[3]; s[2] ^= t; s[3] = rotl(s[3], 45)
        return result

    def below(bound):
        product = next_u64() * bound
        if product & m64 < bound:
            threshold = (-bound & m64) % bound
            while product & m64 < threshold:
                product = next_u64() * bound
        return product >> 64

    deck = list(range(64))
    bits = bounded = fractions = cards = 0
    for i in range(n):
        bits ^= next_u64()
        bounded = (bounded + below(1000003)) & m64
        fractions = (fractions + int((next_u64() >> 11) * 2.0 ** -53 * 1048576.0)) & m64
        if i % 1024 == 1023:
            for k in range(64, 1, -1):
                j = below(k)
                deck[k - 1], deck[j] = deck[j], deck[k - 1]
            cards = (cards * 31 + deck[0]) & m64
    return f'{bits} {bounded} {fractions} {cards}\n'.encode()


def random_workload():
    cases = [Case(name, f'{n}\n'.encode(), random_output(n))
             for name, n in [*zip(SIZES, (10000, 200000, 2000000)), ('tiny', 3), ('zero', 0)]]
    return cases + count_failures(9, b'100000001')


def reading_queue():
    """JSON decimal readings. The last maximum wins, bad fields add their one-based offset."""
    cases = []
    for name, groups in zip(SIZES, (4, 128, 1024)):
        # Fractions fail at '.', and 65536 overflows on the fifth digit.
        wire = b'42\n0.5\n65536\n42\n7\n' * groups
        cases.append(Case(name, wire[:-1], f'{5 * groups} 42 {5 * groups - 1} {7 * groups}\n'.encode()))
    return cases


def task_read_group():
    """The offset read leaves the second file's cursor at its first byte."""
    cases = []
    for name, start in zip(SIZES, (48, 65, 97)):
        files = tuple((path, bytes(range(start + i, start + i + 2)))
                      for i, path in enumerate(('left', 'right', 'middle', 'last')))
        output = ''.join(' '.join(str(data[j if path != 'right' else 1 - j])
                                  for path, data in files) + '\n' for j in (0, 1))
        cases.append(Case(name, b'', output.encode(), files=files))
    return cases


def random_fill_workload():
    """Host entropy into a reused 4 KiB slice, counted by successful bytes."""
    cases = [Case(name, f'{n}\n'.encode(), f'{4096 * n}\n'.encode())
             for name, n in [*zip(SIZES, (16, 256, 2048)), ('tiny', 3), ('zero', 0)]]
    return cases + count_failures(4, b'2049')


def read_input():
    """Raw stdin of 64 KiB, 1 MiB and 8 MiB; count-gated only, so it has no ports."""
    cases = []
    for name, size in zip(SIZES, (64 * 1024, 1024 * 1024, 8 * 1024 * 1024)):
        wire = bytes((index * 31 + 7) & 255 for index in range(4096)) * (size // 4096)
        cases.append(Case(name, wire, f'{size} {wire[0]} {wire[-1]}\n'.encode()))
    return cases


def json_case(name, wire):
    def walk(value, depth):
        stats['depth'] = max(stats['depth'], depth)
        if isinstance(value, dict):
            stats['objects'] += 1
            for key, item in value.items():
                stats['strings'] += 1
                stats['chars'] += len(key)
                walk(item, depth + 1)
        elif isinstance(value, list):
            stats['arrays'] += 1
            for item in value:
                walk(item, depth + 1)
        elif isinstance(value, str):
            stats['strings'] += 1
            stats['chars'] += len(value)
        elif isinstance(value, bool) or value is None:
            stats['literals'] += 1
        else:
            stats['numbers'] += 1
            stats['sum'] += value
    # Only subset-conforming documents reach this oracle. A container's
    # contents sit one level deeper; a top-level scalar has depth 0.
    stats = Counter(depth=0)
    walk(json.loads(wire), 0)
    if stats['objects'] + stats['arrays']:
        stats['depth'] = container_depth(json.loads(wire))
    output = ' '.join(f'{k} {stats[k]}' for k in
                      ('objects', 'arrays', 'strings', 'chars', 'numbers', 'sum', 'literals', 'depth'))
    return Case(name, wire, (output + '\n').encode())


def container_depth(value):
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else None
    if children is None:
        return 0
    return 1 + max(map(container_depth, children), default=0)


def json_document(rng, records):
    alphabet = 'abcdefghijklmnopqrstuvwxyz ABCDEFGHIJ0123456789-_./"\\\n\t'
    text = lambda: ''.join(rng.choices(alphabet, k=rng.randint(0, 24)))
    def record(i):
        return {'id': i, 'name': text(), 'score': rng.randint(-10**6, 10**6),
                'active': rng.random() < 0.5, 'tags': [text() for _ in range(rng.randint(0, 4))],
                'point': {'x': rng.randint(-999, 999), 'y': rng.randint(-999, 999)},
                'parent': None if rng.random() < 0.3 else [rng.randint(0, 10**12), [True, False, None]]}
    return {'version': 1, 'records': [record(i) for i in range(records)]}


def json_workload():
    cases = []
    for i, (name, records) in enumerate(zip(SIZES, (8, 1000, 40000))):
        rng = random.Random(SEED + i)
        wire = json.dumps(json_document(rng, records), indent=1 if i == 1 else None).encode()
        cases.append(json_case(name, wire))
    cases += [json_case('scalar', b' -42 '), json_case('empty-containers', b'[{}, [], {"": []}]'),
              json_case('escapes', rb'["\"\\\/\b\f\n\r\t", "a"]'),
              json_case('literals', b'\t[true,false,null]\r\n'),
              json_case('depth-64', b'[' * 64 + b']' * 64),
              json_case('max-digits', b'[999999999999999999, -999999999999999999, 0, -0]')]
    for name, wire in {'empty': b'', 'blank': b' \n', 'trailing': b'[] []', 'trailing-comma': b'[1,]',
                       'leading-zero': b'01', 'minus': b'[-]', 'fraction': b'1.5', 'exponent': b'1e3',
                       'too-many-digits': b'1' * 19, 'unicode-escape': rb'"\u0041"', 'bad-escape': rb'"\x"',
                       'control': b'"a\tb"', 'non-ascii': b'"\xc3\xa9"', 'unterminated': b'"abc',
                       'missing-colon': b'{"a" 1}', 'non-string-key': b'{1: 2}', 'bad-literal': b'nul',
                       'depth-65': b'[' * 65 + b']' * 65, 'unclosed': b'[1, 2'}.items():
        cases.append(Case(name, wire, b'error\n', 1))
    return cases


def sort_case(name, values):
    wire = b''.join(b'%d\n' % v for v in values)
    distinct = sorted(set(values))
    h = 0
    for v in distinct:
        h = (h * 31 + v) % 1000000007
    output = (f'count {len(values)} distinct {len(distinct)} min {min(values, default=0)} '
              f'max {max(values, default=0)} digest {h}\n').encode()
    return Case(name, wire, output)


def sort_workload():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (1000, 100000, 1000000))):
        rng = random.Random(SEED + i)
        # Half spread over u32, half from a narrow range, so dedup matters.
        cases.append(sort_case(name, [rng.getrandbits(32) if rng.random() < 0.5 else rng.randrange(count // 2)
                                      for _ in range(count)]))
    # Exercise full and empty buckets, including a common low byte,
    # duplicate extremes, and values separated only by the highest byte.
    cases += [sort_case('empty', []), sort_case('one', [7]), sort_case('bounds', [4294967295, 0, 4294967295, 0]),
              sort_case('one-bucket', [4294967295] * 16),
              sort_case('shared-low-byte', [0xffffffff, 0xff, 0x10000ff, 0x100ff, 0x1ff, 0xff, 0x800000ff]),
              Case('no-final-newline', b'3\n1\n2', sort_case('', [3, 1, 2]).stdout),
              Case('leading-zeros', b'0000000010\n', sort_case('', [10]).stdout)]
    for name, wire in {'blank-line': b'1\n\n2\n', 'only-newline': b'\n', 'carriage-return': b'1\r\n',
                       'sign': b'+1\n', 'space': b'1 \n', 'too-large': b'4294967296\n',
                       'too-many-digits': b'00000000001\n', 'letter': b'12a\n',
                       'digit-before': b'429496729/\n', 'digit-after': b'123:0\n', 'high-bit': b'12\xb03\n',
                       'ten-nines': b'9999999999'}.items():
        cases.append(Case(name, wire, b'error\n', 1))
    return cases


def group_by_case(name, rows):
    counts, sums = Counter(), Counter()
    for key, value in rows:
        counts[key] += 1
        sums[key] += value
    wire = b''.join(b'%s,%d\n' % (key, value) for key, value in rows)
    output = (f'rows {len(rows)} groups {len(counts)} total {sum(sums.values())} '
              f'top {max(sums.values(), default=0)} squares {sum(c * c for c in counts.values())}\n').encode()
    return Case(name, wire, output)


def group_by():
    cases = []
    letters = b'abcdefghijklmnopqrstuvwxyz0123456789_'
    for i, (name, count) in enumerate(zip(SIZES, (1000, 100000, 1000000))):
        rng = random.Random(SEED + i)
        keys = [bytes(rng.choices(letters, k=rng.randint(1, 16))) for _ in range(20000)]
        # Log-uniform ranks: a few hot groups and a long tail, as in word-count.
        cases.append(group_by_case(name, [(keys[int(len(keys) ** rng.random()) - 1], rng.randrange(1000000))
                                          for _ in range(count)]))
    cases += [group_by_case('empty', []), group_by_case('tiny', [(b'a', 1), (b'b', 2), (b'a', 3)]),
              group_by_case('bounds', [(b'k' * 16, 4294967295), (b'k' * 16, 4294967295), (b'_', 0)]),
              Case('no-final-newline', b'a,1\nb,2', group_by_case('', [(b'a', 1), (b'b', 2)]).stdout)]
    for name, wire in {'blank-line': b'a,1\n\nb,2\n', 'missing-comma': b'a1\n', 'extra-comma': b'a,1,2\n',
                       'empty-key': b',1\n', 'empty-value': b'a,\n', 'long-key': b'k' * 17 + b',1\n',
                       'upper-key': b'A,1\n', 'carriage-return': b'a,1\r\n', 'too-large': b'a,4294967296\n',
                       'too-many-digits': b'a,00000000001\n'}.items():
        cases.append(Case(name, wire, b'error\n', 1))
    return cases


def fmt_ints_checksum(rounds):
    """Reference for benchmarks/programs/fmt-ints: decimal u64s folded in 4 KiB windows."""
    mask = (1 << 64) - 1
    state, checksum, scratch = 88172645463325252, 0, bytearray()

    def fold(sum_):
        for index, byte in enumerate(scratch):
            sum_ = (sum_ + byte * (index % 7 + 1)) & mask
        return sum_
    for round_ in range(rounds):
        state ^= (state << 13) & mask
        state ^= state >> 7
        state ^= (state << 17) & mask
        if 4096 - len(scratch) < 21:
            checksum = fold(checksum)
            scratch.clear()
        scratch += b'%d\n' % (state >> (round_ % 64))
    return fold(checksum)


def fmt_ints():
    # Not in WORKLOADS: it has only a C twin, no Rust, Go or Zig port.
    cases = [Case(name, f'{n}\n'.encode(), f'{fmt_ints_checksum(n)}\n'.encode())
             for name, n in [*zip(SIZES, (1000, 100000, 1000000)), ('tiny', 3), ('zero', 0)]]
    cases.append(Case('no-newline', b'000000005', f'{fmt_ints_checksum(5)}\n'.encode()))
    return cases + count_failures(9, b'100000001')


def fmt_mixed_checksum(rounds):
    """Reference for benchmarks/programs/fmt-mixed: mixed values folded in 4 KiB windows."""
    mask = (1 << 64) - 1
    state, checksum, scratch = 88172645463325252, 0, bytearray()

    def fold(sum_):
        for index, byte in enumerate(scratch):
            sum_ = (sum_ + byte * (index % 7 + 1)) & mask
        return sum_
    for round_ in range(rounds):
        state ^= (state << 13) & mask
        state ^= state >> 7
        state ^= (state << 17) & mask
        if 4096 - len(scratch) < 80:
            checksum = fold(checksum)
            scratch.clear()
        value = state >> (round_ % 64)
        flag = b'true' if state & 1 else b'false'
        scratch += b'%d %d %s items %8d\n' % (value, (state >> 1) - (1 << 62), flag, value % 100000)
    return fold(checksum)


def fmt_mixed():
    # Not in WORKLOADS: it has only a C twin, no Rust, Go or Zig port.
    cases = [Case(name, f'{n}\n'.encode(), f'{fmt_mixed_checksum(n)}\n'.encode())
             for name, n in [*zip(SIZES, (1000, 100000, 1000000)), ('tiny', 3), ('zero', 0)]]
    return cases + count_failures(9, b'100000001')


LOG_SERVICES = (b'gateway', b'billing', b'search', b'auth', b'catalogue', b'notifications', b'inventory', b'media',
                b'profile', b'reports', b'scheduler', b'payments-eu')
LOG_MESSAGES = (b'request served', b'payment timed out', b'cache miss for key 81f3', b'login ok',
                b'retrying upstream after connection reset', b'GET /v1/items?page=2 200')
LOG_MALFORMED = (b'2026-12-12T13:37:00Z INFO billing 12ms ok', b'    at Checkout.pay (checkout.js:120)',
                 b'2026-12-12T13:37:00Z NOTICE auth 3 ok', b'2026-12-12T13:37:00Z INFO search')


def log_lines(rng, count):
    """One malformed line in 500; a few services take most of the traffic."""
    lines = []
    for i in range(count):
        if rng.randrange(500) == 0:
            lines.append(rng.choice(LOG_MALFORMED))
            continue
        second = i // 50
        level = rng.choices((b'INFO', b'DEBUG', b'WARN', b'ERROR'), (80, 10, 6, 4))[0]
        service = LOG_SERVICES[int((len(LOG_SERVICES) + 1) ** rng.random()) - 1]
        lines.append(b'2026-12-12T%02d:%02d:%02dZ %s %s %d %s' % (
            second // 3600 % 24, second // 60 % 60, second % 60, level, service,
            int(4000 ** rng.random()), rng.choice(LOG_MESSAGES)))
    return b''.join(line + b'\n' for line in lines)


def log_case(name, wire):
    return Case(name, wire, log_oracle.summary(wire))


def log_summary():
    good = b'2026-12-12T13:37:00Z ERROR billing 124 payment timed out\n'
    cases = [log_case(name, log_lines(random.Random(SEED + i), count))
             for i, (name, count) in enumerate(zip(SIZES, (500, 20000, 800000)))]
    edges = {
        'empty': b'', 'blank-lines': b'\n \t\r\n\n', 'one': good, 'no-final-newline': good + good[:-1],
        'carriage-return': good.replace(b'\n', b'\r\n') * 2, 'wide-blanks': b'  ' + good.replace(b' ', b' \t '),
        'bounds': b''.join(b'2026-12-12T13:37:00Z INFO api %s x\n' % n
                           for n in (b'0', b'-0', b'+7', b'007', b'4294967295', b'4294967296', b'-1', b'+', b'1.5')),
        'reasons': b''.join(line + b'\n' for line in (
            b'2026-12-12 13:37:00 INFO api 1 x', b'2026-12-12T13:37:00Z info api 1 x',
            b'2026-12-12T13:37:00Z INFO a\xc3\xa9 1 x', b'2026-12-12T13:37:00Z INFO api',
            b'2026-12-12T13:37:00Z INFO api 1 \r', b'never shown', good.strip())),
        'ties': b''.join(b'2026-12-12T13:37:00Z INFO %s 1 x\n' % n for n in (b'b', b'a', b'c', b'a', b'c')),
        'long-name': b''.join(b'2026-12-12T13:37:00Z INFO %s 1 x\n' % (b'n' * n) for n in (64, 65)),
        # A line must fit the 64 KiB chunk with its newline.
        'long-lines': b''.join(good[:-1] + b'.' * (n - len(good) + 1) + b'\n' for n in (65535, 65536, 200000)) + good,
    }
    return cases + [log_case(name, wire) for name, wire in edges.items()]


CONFIG_GOOD = (b'{"name": "gateway", "port": 8080, "workers": 4, "debug": false, "tags": ["edge", "eu"],\n'
               b' "limits": {"memory": 4096, "timeout": 30}}\n')


def config_member(rng, field):
    """One member of a document, usually right and sometimes wrong in the way a person would get it wrong."""
    right = {
        'name': lambda: b'"%s"' % rng.choice((b'gateway', b'billing', b'caf\xc3\xa9', b'a' * 64)),
        'port': lambda: b'%d' % rng.randrange(1, 65536),
        'workers': lambda: b'%d' % rng.randrange(1, 257),
        'debug': lambda: rng.choice((b'true', b'false')),
        'tags': lambda: b'[%s]' % b', '.join(b'"t%d"' % n for n in range(rng.randrange(0, 9))),
        'limits': lambda: b'{"memory": %d%s}' % (rng.randrange(1, 1048577), rng.choice((b'', b', "timeout": 30'))),
    }[field]
    wrong = (b'""', b'0', b'-1', b'65536', b'1.5', b'1e3', b'null', b'true', b'"x"', b'[]', b'{}', b'[1, "a", [2]]',
             b'99999999999999999999999999', b'-99999999999999999999', b'"%s"' % (b'z' * 65), b'"\\u00e9\\ud83d\\ude00"')
    return right() if rng.randrange(4) else rng.choice(wrong)


def config_document(rng):
    fields = ['name', 'port', 'workers', 'debug', 'tags', 'limits']
    rng.shuffle(fields)
    members = [(b'"%s"' % f.encode(), config_member(rng, f)) for f in fields if rng.randrange(8)]
    for key in rng.sample((b'"extra"', b'"na\\u006de"', b'"caf\xc3\xa9"', b'"port"', b'"x' + b'k' * 60 + b'"'), rng.randrange(3)):
        members.insert(rng.randrange(len(members) + 1), (key, rng.choice((b'1', b'"v"', b'[1, {"a": null}]', b'{}'))))
    blank = lambda: rng.choice((b'', b' ', b'\n', b'\r\n  ', b'\t'))
    text = b'{' + blank() + b',\n'.join(k + blank() + b':' + blank() + v for k, v in members) + blank() + b'}' + blank()
    if not rng.randrange(3):
        # A person's slip: cut it short, drop a byte or add one.
        at = rng.randrange(len(text) + 1)
        text = rng.choice((text[:at], text[:at] + text[at + 1:],
                           text[:at] + rng.choice((b'}', b',', b'"', b'\\', b'\x00', b'\xff', b'0')) + text[at:]))
    return text


def config_case(name, wire):
    status, stdout = config_oracle.check(wire)
    stderr = b'config_check: input is larger than 4 MiB\n' if len(wire) > config_oracle.INPUT_LIMIT else b''
    return Case(name, wire, stdout, status, stderr=stderr)


def config_check():
    nest = lambda n: b'{"name": "n", "port": 1, "limits": {"memory": 1}, "x": ' + b'[' * n + b'0' + b']' * n + b'}'
    members = b''.join(b'"u%d": 0,' % n for n in range(150))
    edges = {
        'empty': b'', 'blank': b'\n  \r\n\t', 'good': CONFIG_GOOD, 'no-final-newline': CONFIG_GOOD[:-1],
        'crlf': CONFIG_GOOD.replace(b'\n', b'\r\n'), 'lone-cr': CONFIG_GOOD.replace(b'\n', b'\r'),
        'byte-order-mark': b'\xef\xbb\xbf' + CONFIG_GOOD, 'trailing': CONFIG_GOOD + b'{}', 'two-documents': CONFIG_GOOD * 2,
        'not-an-object': b'[1, 2]', 'string-document': b'"x"', 'null-document': b'null', 'number-document': b'-0',
        'depth-limit': nest(15), 'depth-over': nest(16), 'depth-hostile': b'[' * 200000,
        'depth-hostile-objects': b'{"a":' * 50000,
        'truncated-string': CONFIG_GOOD[:20], 'truncated-number': b'{"name": "a", "port": -', 'truncated-literal': b'{"debug": tru',
        'truncated-escape': b'{"name": "a\\', 'truncated-unicode': b'{"name": "\\u00', 'truncated-pair': b'{"name": "\\ud83d\\u',
        'truncated-after-key': b'{"name"', 'truncated-after-comma': b'{"name": "a",', 'open': b'{',
        'bad-utf8-string': b'{"name": "a\xffb"}', 'bad-utf8-outside': b'{"name": 1}\xc3', 'overlong': b'{"name": "\xc0\x80"}',
        'surrogate-bytes': b'{"name": "\xed\xa0\x80"}', 'cut-sequence': b'{"name": "\xe2\x82"}',
        'beyond-unicode': b'{"name": "\xf4\x90\x80\x80"}',
        'escapes': b'{"na\\u006de": "a\\n\\t\\"\\\\\\/\\b\\f\\r", "name": "x", "\\ud83d\\ude00": 1}',
        'lone-high': b'{"name": "\\ud83d x"}', 'lone-low': b'{"name": "\\ude00"}', 'bad-pair': b'{"name": "\\ud83d\\u0041"}',
        'bad-escape': b'{"name": "\\x"}', 'bad-hex': b'{"name": "\\u00g0"}', 'control': b'{"name": "a\nb"}',
        'raw-tab': b'{"name": "a\tb"}',
        'numbers': b'{"port": 01, "workers": 1., "x": .5}', 'minus': b'{"port": -}', 'plus': b'{"port": +1}',
        'exponent': b'{"port": 1e}',
        'fraction': b'{"port": 80.0, "workers": 1E2, "limits": {"memory": 1.5e0}}', 'minus-zero': b'{"port": -0}',
        'huge': b'{"port": 99999999999999999999999999999999999999, "workers": -99999999999999999999999999}',
        'huge-fraction': b'{"port": ' + b'9' * 5000 + b'.5}', 'huge-unknown': b'{"x": ' + b'9' * 5000 + b'}',
        'many-problems': b'{' + members + b'"name": 1}',
        'exactly-100': b'{' + b''.join(b'"u%d": 0,' % n for n in range(98)) + b'"name": "a"}',
        'long-key': b'{"' + b'k' * 300 + b'": 1, "' + b'k' * 300 + b'": 2}',
        'raw-key-limit': b'{"' + b'k' * 38 + b'": 1, "' + b'k' * 39 + b'": 1}',
        'columns': b'{"name": "\xc3\xa9\xe2\x82\xac\xf0\x9f\x98\x80", "zz": 1,\n "\xc3\xa9": 2}',
        'duplicates': b'{"name": "a", "name": 1, "x": 1, "x": 2, "limits": {"memory": 1, "memory": 0}}',
        'dup-by-escape': b'{"name": "a", "n\\u0061me": "b"}', 'empty-key': b'{"": 1, "": 2}',
        'wrong-types': b'{"name": 1, "port": "80", "workers": null, "debug": 0, "tags": "a", "limits": []}',
        'object-wrong': b'{"name": {}, "port": [1, 2], "tags": {"a": 1}, "limits": 5}',
        'tags': b'{"tags": ["a", "", 1, ["b"], "' + b'c' * 33 + b'", "d", "e", "f", "g", "h"]}',
        'nested-schema': b'{"limits": {"memory": 0, "timeout": -1, "extra": {"memory": 1}}}',
        'trailing-comma': b'{"name": "a",}', 'trailing-comma-array': b'{"tags": ["a",]}', 'missing-colon': b'{"name" "a"}',
        'missing-comma': b'{"name": "a" "port": 1}', 'array-comma': b'{"tags": ["a" "b"]}', 'bad-key': b'{name: 1}',
        'bad-word': b'{"debug": nul}', 'junk': b'?', 'word-overrun': b'{"debug": truex}',
        'too-large': b' ' * (4 * 1024 * 1024 + 1), 'at-limit': b' ' * (4 * 1024 * 1024 - 2) + b'{}',
    }
    cases = [config_case(name, wire) for name, wire in edges.items()]
    cases += [config_case(f'random-{i}', config_document(random.Random(SEED + 100 + i))) for i in range(24)]
    # What a person would write, spread out over many blank lines: the cost of scanning.
    pad = lambda n: CONFIG_GOOD.replace(b',\n', b',' + b' \n' * n).replace(b'{"name"', b'{' + b'\n' * n + b'"name"')
    sized = [config_case(name, pad(n)) for name, n in zip(SIZES, (3, 20000, 600000))]
    return sized + cases

KV_STORE = 's.kv'
# Values are parts of this text, so a large input costs no time to make.
KV_TEXT = bytes(random.Random(SEED).choices(b'abcdefghijklmnopqrstuvwxyz 0123456789,.', k=4096))


def kv_value(rng):
    start = rng.randrange(len(KV_TEXT) - 64)
    return KV_TEXT[start:start + rng.randrange(65)]


def kv_case(name, held, script, verb='batch'):
    """The store of held before the command, and what the model answers."""
    initial = None if held is None else kv_oracle.store(held)
    status, stdout, final = kv_oracle.effects(initial, script, verb)
    return Case(name, script, stdout, status, (KV_STORE, verb),
                () if initial is None else ((KV_STORE, initial),),
                final_files=() if final is None else ((KV_STORE, final),))


def kv_script(rng, held, lines):
    """Half gets, four sets in ten and one delete in ten, all of keys that are there."""
    live, there, script = list(held), set(held), []
    for _ in range(lines):
        roll = rng.random()
        if roll < 0.5 and live:
            script.append(b'get ' + live[rng.randrange(len(live))])
        elif roll < 0.9 or not live:
            key = b'k%06d' % rng.randrange(2 * len(held) + 16)
            if key not in there:
                there.add(key)
                live.append(key)
            script.append(b'set ' + key + b' ' + kv_value(rng))
        else:
            at = rng.randrange(len(live))
            live[at], live[-1] = live[-1], live[at]
            there.discard(live[-1])
            script.append(b'delete ' + live.pop())
    return b'\n'.join(script) + b'\n'


def kv_longest_value():
    # Keep this untimed. Read w before and after the pending log crosses
    # 64 KiB, then overwrite, delete and recreate it without another flush.
    script = (b'get v\nset w 1\nget v\nget w\nset pad ' + b'p' * 65536 +
              b'\nget w\nset w 2\nget w\ndelete w\nset w 3\nget w\n')
    return kv_case('longest-value', {b'v': b'x' * kv_oracle.MAX_VALUE}, script)


def kv():
    cases = []
    for i, (name, keys, lines) in enumerate(zip(SIZES, (200, 10_000, 100_000), (2_000, 100_000, 1_000_000))):
        rng = random.Random(SEED + i)
        held = {b'k%06d' % n: kv_value(rng) for n in rng.sample(range(2 * keys), keys)}
        cases.append(kv_case(name, held, kv_script(rng, held, lines)))
    rng = random.Random(SEED + 10)
    held = {b'k%06d' % n: kv_value(rng) for n in rng.sample(range(4000), 2000)}
    cases += [kv_case('list', held, b'', 'list'),
              kv_case('empty', {}, b''),
              kv_case('no-final-newline', {}, b'set a 1\nset b two words\nget a\nget b'),
              kv_case('missing', {b'a': b'1'}, b'get a\nget b\ndelete b\ndelete a\nget a\nset a  2 \nget a\n'),
              kv_longest_value(),
              kv_case('bad-line', {}, b'set a 1\nget a\nlist\nget a\n'),
              kv_case('bad-key', {}, b'get a\tb\n'),
              kv_case('no-store', None, b'', 'list'),
              kv_case('usage', None, b'', 'drop')]
    return cases


def split_once_case(name, data):
    matched = missing = left_bytes = right_bytes = left_sum = right_sum = 0
    for line in data.split(b'\n'):
        left, separator, right = line.partition(b'=')
        if not separator:
            missing += 1
            continue
        matched += 1
        left_bytes += len(left)
        right_bytes += len(right)
        left_sum += sum(left)
        right_sum += sum(right)
    output = f'{matched} {missing} {left_bytes} {right_bytes} {left_sum} {right_sum}\n'.encode()
    return Case(name, data, output)


def split_once_workload():
    cases = []
    for i, (name, count) in enumerate(zip(SIZES, (32, 2048, 32768))):
        rng = random.Random(SEED + i)
        lines = []
        for line in range(count):
            key = rng.randbytes(rng.randrange(1, 17)).replace(b'\n', b'\x00').replace(b'=', b'\xff')
            value = rng.randbytes(rng.randrange(1, 65)).replace(b'\n', b'\x00').replace(b'=', b'\xff')
            forms = (key + b'=' + value, key, b'=' + value, key + b'=',
                     key + b'=' + value + b'=tail', b'=')
            lines.append(forms[line % len(forms)])
        cases.append(split_once_case(name, b'\n'.join(lines)))
    cases += [split_once_case('empty', b''),
              split_once_case('edges', b'a=b=c\n=right\nleft=\n=\nmissing\n\n\x00=\xff'),
              split_once_case('trailing-newline', b'key=value\n')]
    return cases


GENERATORS = {'expressions': expressions, 'packets': packets, 'nbody': nbody,
              'binary-trees': binary_trees, 'word-count': word_count,
              'identifier-intern': identifier_intern, 'read-input': read_input, 'hash-mix': hash_mix,
              'json': json_workload, 'sort': sort_workload, 'group-by': group_by,
              'fmt-ints': fmt_ints, 'fmt-mixed': fmt_mixed,
              'log-summary': log_summary, 'config-check': config_check, 'kv': kv,
              'typed-errors': typed_errors, 'random': random_workload, 'split-once': split_once_workload,
              'random-fill': random_fill_workload, 'reading-queue': reading_queue,
              'task-read-group': task_read_group}


# Two Crank frames per JSON level exhaust the tree-walking interpreter's
# Python stack near depth 35; compiled engines still check these cases.
TOO_DEEP_TO_INTERPRET = {('json', 'depth-64'), ('json', 'depth-65')}


# Keep interpreter coverage representative without interpreting large scanner inputs.
CONFIG_INTERPRETED = ('empty', 'good', 'trailing', 'depth-over', 'escapes', 'bad-utf8-string', 'columns',
                      'duplicates', 'wrong-types', 'tags', 'truncated-pair', 'random-0', 'random-1', 'random-2')


def interpreted(workload, case):
    if workload == 'kv':
        return case.name not in (*SIZES, 'list', 'longest-value')
    if workload == 'config-check':
        return case.name in CONFIG_INTERPRETED
    # Standard workloads run their timed sizes only when compiled.
    return (len(case.data) <= 2048 and (workload in SOURCES or case.name not in SIZES)
            and (workload, case.name) not in TOO_DEEP_TO_INTERPRET)


def command(args, *, data=None, env=None, check=True, timeout=120, cwd=ROOT):
    result = subprocess.run(args, cwd=cwd, env=env, input=data, capture_output=True, timeout=timeout)
    if check and result.returncode:
        # Blood can report compiler errors on stdout. Keep both streams bounded.
        details = ' '.join(f'{name}={data[:2048]!r}' for name, data in
                           (('stdout', result.stdout), ('stderr', result.stderr)) if data)
        raise RuntimeError(f'{args} exited {result.returncode}: {details}')
    return result


def run_case(args, case, *, timeout=120):
    """One run of a program on a case; with arguments or files, in a new folder that holds the files."""
    if not case.args and not case.files and case.final_files is None:
        return command(args, data=case.data, check=False, timeout=timeout)
    with tempfile.TemporaryDirectory() as folder:
        for name, content in case.files:
            (Path(folder) / name).write_bytes(content)
        start = time.perf_counter_ns()
        run = subprocess.run([*args, *case.args], cwd=folder, input=case.data, capture_output=True, timeout=timeout)
        run.process_ms = (time.perf_counter_ns() - start) / 1e6
        if case.final_files is not None:
            run.final_files = {path.name: digest(path.read_bytes()) for path in Path(folder).iterdir()}
        return run


def check_files(case, run, key):
    expected = {name: digest(content) for name, content in case.final_files}
    if run.final_files != expected:
        raise ValueError(f'{key}/{case.name}: expected final files {expected}, got {run.final_files}')
    return run.final_files


def frontend(source):
    _, checker, diagnostics, _ = compile_path(source)
    if diagnostics:
        raise ValueError([d.message for d in diagnostics])
    return lower(checker)


def native_runners(tools):
    return (*NATIVE, *(key for key in ('zig', *EXTRA_COMPILERS) if tools.get(key)))


def build_env(dest):
    return {**os.environ, **BLOOD_ENV, 'GOCACHE': str(dest / 'go-cache'), 'GOTOOLCHAIN': 'local',
            'GOPROXY': 'off', 'GOWORK': 'off', 'GOFLAGS': '',
            'GOOSE_HOME': str(dest / 'goose-cache'),
            'ZIG_GLOBAL_CACHE_DIR': str(dest / 'zig-global-cache'),
            'ZIG_LOCAL_CACHE_DIR': str(dest / 'zig-local-cache')}


@contextmanager
def prepare_build(workload, dest, key):
    """Keep Blood's writable package store private to one compiler invocation."""
    (dest / key).mkdir(parents=True, exist_ok=True)
    if key != 'blood':
        yield ROOT
        return
    port = ROOT / 'benchmarks/programs' / workload
    with tempfile.TemporaryDirectory(dir=dest / key) as folder:
        cwd = Path(folder)
        for name in ('main.blood', 'package.blood'):
            shutil.copyfile(port / name, cwd / name)
        yield cwd


def compile_program(workload, dest, key, args, env):
    with prepare_build(workload, dest, key) as cwd:
        start = time.perf_counter_ns()
        command(args, env=env, cwd=cwd, timeout=180 if key in EXTRA_COMPILERS else 120)
        return (time.perf_counter_ns() - start) / 1e6


def build_commands(workload, dest, tools):
    source = source_path(workload)
    port = ROOT / 'benchmarks/programs' / workload
    uni = [sys.executable, str(ROOT / 'crank'), 'build', str(source)]
    commands = {
        'unified-debug': [*uni, '--target', 'native'],
        'unified-release': [*uni, '--target', 'native', '--release'],
        'clang-wasm': [*uni, '--target', 'wasm', '--release'],
        'direct-wasm': [*uni, '--target', 'wasm', '--wasm-backend', 'direct', '--release'],
    }
    for key in commands:
        commands[key] += ['-o', str(dest / key)]
    commands['c'] = [tools['clang'], '-std=c11', '-O3', '-g', '-Wall', '-Wextra',
                     str(port / 'main.c'), '-o', str(artifact(dest, 'c')),
                     *host_target().link_options(), *host_target().math_library()]
    commands['rust'] = [tools['rustc'], '--edition=2021', '-C', 'opt-level=3', '-C',
                        'overflow-checks=yes', str(port / 'main.rs'), '-o', str(artifact(dest, 'rust'))]
    commands['go'] = [tools['go'], 'build', '-trimpath', '-o', str(artifact(dest, 'go')), str(port / 'main.go')]
    if tools['zig']:
        libc = ['-lc'] if workload in ('expressions', 'kv') else []
        # Zig tunes for the build host by default; baseline keeps it on the
        # portable x86-64 target the C, Rust, Go and Crank builds use.
        commands['zig'] = [tools['zig'], 'build-exe', '-O', 'ReleaseSafe', '-mcpu', 'baseline', *libc,
                           str(port / 'main.zig'), '-femit-bin=' + str(artifact(dest, 'zig'))]
    if tools.get('blood'):
        module = 'crank_' + workload.replace('-', '_') + '.main'
        commands['blood'] = [tools['blood'], 'build', '--release', module,
                             '-o', str(artifact(dest, 'blood').resolve())]
    if tools.get('goose'):
        commands['goose'] = [tools['goose'], 'build', '--offline', '--cc', tools['clang'], '-o',
                             str(artifact(dest, 'goose')), str(port / 'main.goose')]
    return commands


def artifact(dest, key):
    return dest / key / ('module.wasm' if key in WASM else host_target().program_name)


def artifact_inventory(dest, commands):
    return {key: {'bytes': artifact(dest, key).stat().st_size,
                  'sha256': digest(artifact(dest, key).read_bytes())} for key in commands}


def check_outcome(case, status, stdout, key, stderr=b''):
    if (status, stdout) != (case.status, case.stdout):
        raise ValueError(f'{key}/{case.name}: expected ({case.status}, {case.stdout[:400]!r}), '
                         f'got ({status}, {stdout[:400]!r}), stderr={stderr[:400]!r}')


def execute(dest, key, case, tools):
    path = artifact(dest, key)
    is_wasm = key in WASM
    args = ([tools['node'], *NODE_FLAGS, ROOT / 'tools/bench/benchmark_programs_wasm.mjs', path]
            if is_wasm else [path])
    if is_wasm and (case.args or case.files):
        args.append('--')
    start = time.perf_counter_ns()
    run = run_case(args, case, timeout=120 if case.final_files is not None else 30)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    times = {'process_ms': run.process_ms if case.final_files is not None else elapsed}
    if is_wasm:
        if run.returncode:
            raise RuntimeError(f'{key}/{case.name} driver error: {run.stderr.decode(errors="replace")}')
        metrics = json.loads(run.stdout)
        status = metrics.pop('status')
        stdout = base64.b64decode(metrics.pop('stdout_base64'), validate=True)
        consumed = metrics.pop('consumed_bytes')
        stopped = case.final_files is not None and case.status == 2
        if type(consumed) is not int or not 0 <= consumed <= len(case.data) or (not stopped and consumed != len(case.data)):
            raise ValueError(f'{key}/{case.name}: input not fully read')
        times.update(metrics)
    else:
        status, stdout = run.returncode, run.stdout
    check_outcome(case, status, stdout, key, run.stderr)
    result = {'status': status, 'stdout': case.stdout_record(stdout)}
    if case.stderr is not None:
        if run.stderr != case.stderr:
            raise ValueError(f'{key}/{case.name}: expected stderr {case.stderr!r}, got {run.stderr[:400]!r}')
        result['stderr'] = run.stderr.decode('ascii')
    if case.final_files is not None:
        result['final_files'] = check_files(case, run, key)
    if is_wasm and (case.stderr is not None or case.final_files is not None):
        result['consumed_bytes'] = consumed
    return result, times


@contextmanager
def validation_check(failures, location):
    """Only validation collects independent failures. Timed runs always fail immediately."""
    try:
        yield
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        if failures is None:
            raise
        detail = str(error).removeprefix(location.partition('/')[2] + ': ')
        message = f'{location}: {detail}'[:6000]
        failures.append(message)
        print(f'FAILED {message}', file=sys.stderr, flush=True)


def validate_log_cli(dest, commands, sample, failures=None):
    """Check file selection and error exits outside the timed stdin runs."""
    path = 'service log.txt'
    cases = (
        Case('named-file', b'ignored', sample.stdout, args=(path,), files=((path, sample.data),)),
        Case('missing-file', b'', b'', status=1, args=('missing',)),
        Case('usage', b'', b'', status=1, args=(path, path), files=((path, sample.data),)),
    )
    checks = {}
    for case in cases:
        results = {}
        for key in commands:
            if key in WASM:
                continue  # The Wasm driver supplies stdin only.
            with validation_check(failures, f'log-summary/{key}/{case.name}'):
                run = run_case([artifact(dest, key)], case, timeout=30)
                check_outcome(case, run.returncode, run.stdout, key, run.stderr)
                # Platform and language runtimes spell OS errors differently.
                if case.name == 'missing-file':
                    valid = (run.stderr.startswith(b'log_summary: ') and
                             bool(run.stderr.removeprefix(b'log_summary: ').strip()) and b'usage:' not in run.stderr)
                elif case.name == 'usage':
                    valid = run.stderr.strip() == b'log_summary: usage: log_summary [FILE]'
                else:
                    valid = not run.stderr
                if not valid:
                    raise ValueError(f'{key}/{case.name}: unexpected stderr {run.stderr[:400]!r}')
                results[key] = {'status': run.returncode, 'stderr': run.stderr.decode(errors='replace')}
        checks[case.name] = {'input': case.metadata(), 'results': results}
    return checks


def summarize(values):
    return {'median_ms': statistics.median(values), 'samples_ms': values}


def measure(action, samples):
    values = []
    for _ in range(samples):
        start = time.perf_counter_ns()
        action()
        values.append((time.perf_counter_ns() - start) / 1e6)
    return summarize(values)


def round_orders(runners, rounds, seed):
    """One order of the runners per round, never the same twice in a row."""
    rng, order = random.Random(seed), list(runners)
    for _ in range(rounds):
        previous = list(order)
        while len(order) > 1 and order == previous:
            rng.shuffle(order)
        yield tuple(order)


def paired(base, candidate, seed):
    """Per-round candidate/base ratios, their median and a seeded bootstrap 95% interval of it."""
    if len(base) != len(candidate) or not base:
        raise ValueError(f'paired samples need equal, nonzero counts, got {len(base)} and {len(candidate)}')
    ratios = [c / b for b, c in zip(base, candidate)]
    rng = random.Random(seed)
    medians = sorted(statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(BOOTSTRAP))
    return {'ratios': ratios, 'median_ratio': statistics.median(ratios),
            'interval95': [medians[int(BOOTSTRAP * 0.025)], medians[int(BOOTSTRAP * 0.975) - 1]],
            'min_ratio': min(ratios), 'max_ratio': max(ratios),
            'candidate_faster_rounds': sum(ratio < 1 for ratio in ratios)}


def linear_hash_mix(dest, tools):
    """Diagnose scaling of the validated hash-mix engines without changing suite timings."""
    # Use equal-width decimal inputs and enough rounds to limit startup's share.
    # Computing the independent four-value oracles stays outside every sample.
    counts = {'N': 5_000_000, '10N': 50_000_000}
    cases = {label: Case(label, f'{count:09d}\n'.encode(), hash_mix_output(count), stderr=b'')
             for label, count in counts.items()}
    low, high = 8.5, 11.5
    results = {}
    for key in (*native_runners(tools), *WASM):
        metric = 'guest_ms' if key in WASM else 'process_ms'
        seed = f'{SEED}/hash-mix/linear/{key}'
        samples = {label: [] for label in cases}
        for case in cases.values():
            execute(dest, key, case, tools)
        orders = list(round_orders(cases, 10, seed))
        for order in orders:
            for label in order:
                value = execute(dest, key, cases[label], tools)[1][metric]
                if not math.isfinite(value) or value <= 0:
                    raise ValueError(f'{key}/{label}: invalid {metric} {value}')
                samples[label].append(value)
        paired_times = paired(samples['N'], samples['10N'], seed)
        ratio = paired_times['median_ratio']
        results[key] = {'metric': metric, 'seed': seed, 'orders': orders, 'samples_ms': samples,
                        'ratios': paired_times['ratios'], 'median_ratio': ratio,
                        'interval95': paired_times['interval95'], 'in_range': low <= ratio <= high}
    return {'schema': 'crank.linear-workload.v1', 'workload': 'hash-mix', 'iterations': counts,
            'inputs': {label: case.metadata() for label, case in cases.items()},
            'median_ratio_range': [low, high], 'engines': results}


def paired_timings(workload, timings):
    """Keep process and guest comparisons separate and resample whole rounds."""
    result = {}
    for size, runners in timings.items():
        comparisons = {}
        for key, metrics in runners.items():
            if key in ('c', 'clang-wasm'):
                continue
            reference, metric = ('clang-wasm', 'guest_ms') if key in WASM else ('c', 'process_ms')
            seed = f'{SEED}/{workload}/{size}/{reference}'
            comparisons[key] = {'reference': reference, 'metric': metric, 'seed': seed,
                                **paired(runners[reference][metric]['samples_ms'], metrics[metric]['samples_ms'], seed)}
        result[size] = comparisons
    return result


@contextmanager
def progress(stage):
    """Report CI wall time outside samples, leaving measured commands and data alone."""
    if os.environ.get('CRANK_BENCH_PROGRESS') != '1':
        yield
        return
    print(f'Starting {stage}', file=sys.stderr, flush=True)
    start = time.monotonic()
    try:
        yield
    finally:
        print(f'{stage} elapsed {time.monotonic() - start:.2f}s', file=sys.stderr, flush=True)


def runtimes(dest, cases, tools, samples, *, orders=None):
    """Time one size and one kind of runner at a time.

    All sizes and runners used to share one order from one fixed seed, so every
    report had the same jobs before each program. On one Xeon that order put json
    at 1.17x to 1.28x C in four tries; large runs alone gave 1.08x. Now only
    runs of the same size and kind compete, in orders of each workload's own,
    and every runner gets an unmeasured run first.
    """
    native = native_runners(tools)
    records = {case.name: {key: {} for key in (*native, *WASM)} for case in cases if case.name in SIZES}
    for case in cases:
        if case.name not in SIZES:
            continue
        for runners, rounds in ((native, NATIVE_ROUNDS[case.name]), (WASM, samples)):
            group = 'wasm' if runners == WASM else 'native'
            stage = f'{dest.name}/{case.name}/{group} warmup and {rounds} rounds'
            with progress(stage):
                for key in runners:
                    execute(dest, key, case, tools)
                for order in round_orders(runners, rounds, f'{SEED}/{dest.name}/{case.name}/{runners[0]}'):
                    if orders is not None:
                        orders.setdefault(case.name, {}).setdefault(group, []).append(order)
                    for key in order:
                        _, metrics = execute(dest, key, case, tools)
                        for name, value in metrics.items():
                            records[case.name][key].setdefault(name, []).append(value)
            if os.environ.get('CRANK_BENCH_PROGRESS') == '1':
                # Exclude warmups and file staging. Show which runner dominated a slow group.
                totals = {key: sum(records[case.name][key]['process_ms']) for key in runners}
                detail = ', '.join(f'{key}={ms / 1000:.2f}s' for key, ms in totals.items())
                print(f'{dest.name}/{case.name}/{group} timed processes {detail}', file=sys.stderr, flush=True)
    return {size: {key: {metric: summarize(v) for metric, v in metrics.items()}
                   for key, metrics in runners.items()} for size, runners in records.items()}


def build_times(workload, dest, tools, env, samples):
    source = source_path(workload)
    typed = frontend(source)
    # This tree is separate from the correctness-checked launch artifacts.
    dest.mkdir(parents=True, exist_ok=True)
    with progress(f'{workload}/compiler stages'):
        results = {
            'frontend_through_typed_ir': measure(lambda: frontend(source), samples),
            'direct_binary_and_manifest_in_memory': measure(lambda: DirectWasmBackend(typed).generate(), samples),
            'direct_artifacts_from_typed_ir': measure(lambda: build_direct(typed, dest / 'direct-wasm'), samples),
        }
    for key, args in build_commands(workload, dest, tools).items():
        if key == 'unified-debug':
            continue
        with progress(f'{workload}/{key} build samples'):
            results[key + '_full_command'] = summarize(
                [compile_program(workload, dest, key, args, env) for _ in range(samples)])
    return results


def file_hashes(paths, failures=None):
    hashes = {}
    for path in sorted(paths):
        name = str(path.relative_to(ROOT))
        with validation_check(failures, name):
            hashes[name] = digest(path.read_bytes())
    return hashes


def system_info(tools):
    versions = {k: command([v, 'version' if k in {'go', 'zig'} else '--version']).stdout.decode().strip()
                for k, v in tools.items() if v and k not in EXTRA_COMPILERS}
    compiler_sha256 = {}
    for key in EXTRA_COMPILERS:
        if tools.get(key):
            exe = tools[key]
            with tempfile.TemporaryDirectory() as cwd:
                versions[key] = command([exe, '--version'], cwd=cwd, env={**os.environ, **BLOOD_ENV}).stdout.decode().strip()
            with Path(exe).open('rb') as binary:
                compiler_sha256[key] = hashlib.file_digest(binary, 'sha256').hexdigest()
    cpu = platform.processor()
    cpuinfo = Path('/proc/cpuinfo')
    if cpuinfo.exists():
        cpu = next((line.split(':', 1)[1].strip() for line in cpuinfo.read_text().splitlines()
                    if line.startswith('model name')), cpu)
    return {'platform': platform.platform(), 'cpu': cpu, 'python': sys.version, 'tools': tools,
            'versions': versions, 'node_flags': NODE_FLAGS, 'zig_available': bool(tools['zig']),
            'compiler_sha256': compiler_sha256,
            'cpu_affinity': sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else None,
            'git_head': command(['git', 'rev-parse', 'HEAD']).stdout.decode().strip()}


def write_json(path, report):
    path.write_text(json.dumps(report, indent=2) + '\n')


def kv_go_supported(go):
    """The KV port uses os.Root.Rename, added in Go 1.25."""
    if not go:
        return False
    try:
        version = command([go, 'version'], env={**os.environ, 'GOTOOLCHAIN': 'local', 'GOWORK': 'off'},
                          check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    match = re.match(rb'go version go(\d+)\.(\d+)(?:[.\s]|$)', version.stdout)
    return version.returncode == 0 and match is not None and tuple(map(int, match.groups())) >= (1, 25)


def select_workloads(requested, go):
    """Keep stdin workloads available on hosts lacking the KV filesystem or toolchain."""
    if requested is not None and 'kv' not in requested:
        return tuple(requested)
    reason = None
    if sys.platform != 'darwin' and not (sys.platform == 'linux' and Path('/proc/self/fd').is_dir()):
        reason = 'the Wasm file host and POSIX Zig port require macOS or Linux with /proc/self/fd'
    elif not kv_go_supported(go):
        reason = 'the Go port requires a local Go 1.25 or newer (os.Root.Rename)'
    if reason:
        if requested is not None:
            raise SystemExit(f'Cannot run kv: {reason}')
        print(f'Skipping kv: {reason}', file=sys.stderr)
        return tuple(name for name in WORKLOADS if name != 'kv')
    return tuple(WORKLOADS if requested is None else requested)


def run(phase, dest, samples, workloads=None, *, blood=None, goose=None):
    if phase == 'linear' and (not workloads or 'hash-mix' not in workloads):
        raise ValueError('linear requires a validated selection containing hash-mix')
    tools = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
    for key, path in (('blood', blood), ('goose', goose)):
        if path is not None:
            exe = Path(path).resolve()
            if not exe.is_file() or not os.access(exe, os.X_OK):
                raise RuntimeError(f'{key} compiler is not executable: {exe}')
            tools[key] = str(exe)
    workloads = select_workloads(workloads, tools['go'])
    for k in ('clang', 'rustc', 'go', 'node'):
        if not tools[k]:
            raise RuntimeError(f'{k} is required')
    # A workflow that sets PYTHONDONTWRITEBYTECODE would time the compiler compiling its own modules in every
    # `crank build`: about 0.7 s of 1.2 s. An installed compiler has its bytecode.
    from scripts.compile_bytecode import compile_bytecode
    compile_bytecode(ROOT)
    env = build_env(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with progress(f'{phase} input generation'):
        inputs = {k: GENERATORS[k]() for k in workloads}
    sources = [source_path(k) for k in workloads]
    for name in set(workloads).intersection(APPLICATIONS):
        app = source_path(name).parent
        sources.extend(path for path in app.rglob('*.crk') if path != source_path(name))
        sources.append(app / 'oracle.py')
        for file in ('crank.toml', 'crank.lock'):
            if (app / file).exists():
                sources.append(app / file)
    sources += [ROOT / 'benchmarks/programs' / k / ('main.' + ext)
                for k in workloads for ext in ('c', 'rs', 'go')]
    for key, files in (('zig', ('main.zig',)), ('blood', ('main.blood', 'package.blood')), ('goose', ('main.goose',))):
        if tools.get(key):
            sources.extend(ROOT / 'benchmarks/programs' / k / file for k in workloads for file in files)
    sources += [ROOT / 'crank.py', Path(__file__).resolve(), *(ROOT / 'crank_lang').rglob('*.py')]
    for folder, pattern in (('core', '*.crk'), ('base', '*.crk'), ('runtime/c', '*.h'), ('runtime/js', '*.mjs')):
        sources.extend((ROOT / folder).rglob(pattern))
    sources.append(ROOT / 'tools/bench/benchmark_programs_wasm.mjs')
    failures = [] if phase == 'validate' else None
    hashes = file_hashes(sources, failures)
    datasets = {k: {c.name: c.metadata() for c in cases} for k, cases in inputs.items()}
    manifest = dest / 'validation.json'
    if phase == 'validate':
        report = {'system': system_info(tools), 'inputs': datasets, 'source_sha256': hashes,
                  'seed': SEED, 'workloads': {}, 'complete': False}
        write_json(manifest, report)
        for workload, cases in inputs.items():
            base = dest / workload
            commands = build_commands(workload, base, tools)
            artifacts = {}
            for key, args in commands.items():
                with validation_check(failures, f'{workload}/{key}/build'), progress(f'{workload}/{key} validation build'):
                    compile_program(workload, base, key, args, env)
                    artifacts.update(artifact_inventory(base, [key]))
            checks = {case.name: {} for case in cases}
            # Never launch a stale executable after its replacement failed to build.
            with progress(f'{workload} compiled checks'):
                for case in cases:
                    for key in artifacts:
                        with validation_check(failures, f'{workload}/{key}/{case.name}'):
                            checks[case.name][key] = execute(base, key, case, tools)[0]
            with progress(f'{workload} interpreter checks'):
                interpreter_checks = {}
                source = source_path(workload)
                for case in cases:
                    if interpreted(workload, case):
                        steps = {'log-summary': '2000000', 'config-check': '20000000', 'kv': '20000000'}.get(workload, '200000')
                        args = [sys.executable, ROOT / 'crank', 'run', source, '--steps', steps]
                        if case.args:
                            args.append('--')
                        with validation_check(failures, f'{workload}/interpreter/{case.name}'):
                            result = run_case(args, case)
                            check_outcome(case, result.returncode, result.stdout, 'interpreter', result.stderr)
                            checked = {'status': result.returncode, 'stdout': case.stdout_record(result.stdout)}
                            if case.final_files is not None:
                                checked['final_files'] = check_files(case, result, 'interpreter')
                            interpreter_checks[case.name] = checked
            report['workloads'][workload] = {'commands': commands, 'checks': checks, 'interpreter': interpreter_checks,
                                             'artifacts': artifacts}
            if workload == 'log-summary':
                sample = next(case for case in cases if case.name == 'medium')
                report['workloads'][workload]['native_cli'] = validate_log_cli(base, artifacts, sample, failures)
            passed = sum(map(len, checks.values()))
            print(f'{workload}: {passed}/{len(cases)*len(commands)} compiled and '
                  f'{len(interpreter_checks)} interpreter checks passed', flush=True)
            if failures:
                report['failures'] = failures
                write_json(manifest, report)
        if failures:
            raise RuntimeError(f'{len(failures)} validation failures. See {manifest}')
        report['complete'] = True
        write_json(manifest, report)
        return
    report = json.loads(manifest.read_text())
    if not report['complete'] or report['source_sha256'] != hashes or report['inputs'] != datasets:
        raise ValueError('Inputs or sources changed; rerun validate')
    system = system_info(tools)
    if (system['versions'] != report['system']['versions'] or
            system['compiler_sha256'] != report['system']['compiler_sha256']):
        raise ValueError('Toolchain changed; rerun validate')
    if set(report['workloads']) != set(workloads):
        raise ValueError('Workloads changed; rerun validate')
    for workload, entry in report['workloads'].items():
        if entry['commands'] != build_commands(workload, dest / workload, tools):
            raise ValueError(f'{workload} build commands changed; rerun validate')
        current = artifact_inventory(dest / workload, entry['commands'])
        if current != entry['artifacts']:
            raise ValueError(f'{workload} artifact changed; rerun validate')
    if phase == 'linear':
        diagnostic = linear_hash_mix(dest / 'hash-mix', tools)
        diagnostic['system'] = system
        diagnostic['artifacts'] = report['workloads']['hash-mix']['artifacts']
        write_json(dest / 'linear.json', diagnostic)
        for key, cell in diagnostic['engines'].items():
            verdict = 'in range' if cell['in_range'] else 'outside range'
            print(f"{key} {cell['metric']} T(10N)/T(N) {cell['median_ratio']:.3f} ({verdict})")
        print(dest / 'linear.json', flush=True)
        return
    report['measurement_system'] = system
    report['utc_start'] = datetime.now(timezone.utc).isoformat()
    report['samples'] = samples
    report['native_rounds'] = NATIVE_ROUNDS
    report['methodology'] = {
        'files': 'Fresh working directory per launch. Initial files restored before timing, final file digests checked afterwards.',
        'cache_state': 'Validation precedes measurement. OS cache uncontrolled. Go, Goose and Zig use persistent per-output build caches. No cache eviction.',
        'native': 'Fresh process per invocation; same input pipe and captured stdout/status. Includes startup, reading, computation, formatting, exit.',
        'wasm': 'Fresh Node process, module and instance. Input preloaded before compilation. Guest time includes synchronous host byte copies and formatting. First guest invocation on each instance.',
        'build': 'Blood uses a fresh package directory per invocation, staged outside timing. First two in-process stages omit output writes. Direct artifact API starts at typed IR. Full commands include process startup and normal artifact writes; native Unified produces executable and shared library. Go/Goose/Zig cache hits may reuse compiled work.',
        'paired': f'Per-round ratios to native C or Clang Wasm, median and percentile 95% interval from {BOOTSTRAP} seeded bootstrap resamples of the rounds. Shared-runner estimates only.',
        'order': 'One size at a time, native and Wasm apart, after one unmeasured run per runner. A new seeded order each round; sample i of every runner is round i. Runtime samples finish before any timed build command.',
    }
    for workload, cases in inputs.items():
        entry = report['workloads'][workload]
        entry['orders'] = {}
        entry['runtime'] = runtimes(dest / workload, cases, tools, samples, orders=entry['orders'])
    for workload, entry in report['workloads'].items():
        entry['paired'] = paired_timings(workload, entry['runtime'])
        timed_dir = dest / 'build-timing' / workload
        entry['build_commands'] = {key: args for key, args in build_commands(workload, timed_dir, tools).items()
                                   if key != 'unified-debug'}
        entry['build'] = build_times(workload, timed_dir, tools, env, samples)
    report['utc_end'] = datetime.now(timezone.utc).isoformat()
    write_json(dest / 'report.json', report)
    print(dest / 'report.json', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['validate', 'measure', 'linear'],
                        help='linear diagnoses hash-mix scaling after validation using ten fixed pairs')
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs/program-benchmarks')
    parser.add_argument('--samples', type=int, choices=range(5, 8), default=5,
                        help='rounds of the Wasm runs and of the builds; NATIVE_ROUNDS holds the native ones')
    parser.add_argument('--blood', type=Path, help='include the native Blood port using this compiler executable')
    parser.add_argument('--goose', type=Path, help='include the native Goose port using this compiler executable')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--workloads', nargs='+', choices=list(ALL_WORKLOADS),
                           help='validate and measure must use the same selection')
    selection.add_argument('--all-workloads', dest='workloads', action='store_const', const=tuple(ALL_WORKLOADS),
                           help='require all workloads, including KV on a compatible host with Go 1.25+')
    opts = parser.parse_args()
    run(opts.phase, opts.output.resolve(), opts.samples, opts.workloads, blood=opts.blood, goose=opts.goose)
