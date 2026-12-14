"""Behavior the config-arena duplicate index must keep under optimization:
growth thresholds, crafted hash collisions, duplicates and allocation failure."""
import ctypes
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Cell, Interpreter
from test_config_arena import GUEST_RUNNER, REPORT
from test_config_program import oracle
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
# The scalar export runner, reading its many calls from stdin, not argv.
SWEEP_RUNNER = scalar.RUNNER.replace(
    "const [directory, casesJSON] = process.argv.slice(2);",
    "const [directory] = process.argv.slice(2);\n"
    "const casesJSON = (await import('node:fs')).readFileSync(0, 'utf8');")
assert SWEEP_RUNNER != scalar.RUNNER


def text_hash(data):
    """Independent copy of core.text.hash_bytes_unstable (seeded multiply-mix)."""
    mask, k, h = 2**64 - 1, 11400714819323198485, 2611923443488327891
    n = len(data)
    h ^= n
    if n >= 8:
        words = [data[i:i + 8] for i in range(0, n - 8, 8)] + [data[n - 8:], bytes(8)]
    elif n >= 4:
        words = [data[:4] + data[n - 4:], bytes(8)]
    else:
        words = [bytes([data[n - 1], data[n // 2], data[0]]) if n else b'', bytes(8)]
    for word in words:
        h = ((h ^ int.from_bytes(word, 'little')) * k) & mask
        h ^= h >> 32
    return h


def composite_hash(section, key):
    return text_hash(section + b'\0' + key)


def colliding(sections, count, modulus=2048):
    """(section, key) pairs whose composite hashes agree modulo modulus, so they
    share one bucket at every power-of-two size up to it."""
    pairs, candidate, residue = [], 0, None
    while len(pairs) < count:
        for section in sections:
            key = b'c%07d' % candidate
            value = composite_hash(section, key) % modulus
            if residue is None:
                residue = value
            if value == residue:
                pairs.append((section, key))
        candidate += 1
    return pairs[:count]


def root_first(pairs):
    # The root section cannot be reopened after a header.
    return sorted(pairs, key=lambda pair: pair[0] != b'')


def document(pairs):
    lines, current = [], b''
    for index, (section, key) in enumerate(pairs):
        if section != current:
            lines.append(b'[' + section + b']')
            current = section
        lines.append(key + b'="v%d"' % index)
    return b'\n'.join(lines) + b'\n'


def distinct(count):
    # Root keys, then the same names under [s]: composites differ only by section.
    half = count // 2
    return ([(b'', b'k%d' % i) for i in range(half)]
            + [(b's', b'k%d' % i) for i in range(count - half)])


def threshold_counts():
    counts = []
    for power in range(3, 12):
        counts += [2**power - 1, 2**power, 2**power + 1]
    return counts


def duplicated(pairs, at):
    """Repeats pair `at` as the final line; root pairs must come first."""
    section, key = pairs[at]
    wire = document(pairs)
    if section:
        return wire + b'[' + section + b']\n' + key + b'="dup"\n'
    split = next((i for i, (s, _) in enumerate(pairs) if s), len(pairs))
    return document(pairs[:split] + [(b'', key)] + pairs[split:])


def probe_source(wire):
    """Parses an embedded document in an arena of the given budget."""
    data = ', '.join(map(str, wire))
    return f'''import "core:config_arena"
import "core:map"
import "base:mem"
error Error {{ include map.Error, include mem.ArenaError }}
fn oom() -> Error!void {{ fail Error.OutOfMemory }}
fn ok() -> Error!void {{ return }}
fn input() -> [{len(wire)}]u8 {{ return [{len(wire)}]u8 {{{data}}} }}
type Outcome {{ value: i64 }}
fn fold(seed: u32, bytes: []u8) -> u32 {{
    mut digest = seed
    for byte in bytes {{ digest = (digest * 257 + (byte as u32)) % 65521 }}
    return (digest * 257) % 65521
}}
fn attempt(budget: usize, outcome: mut Outcome) -> Error!void {{
    mut heap = system_allocator()
    mut space = try arena(mut heap, budget)
    let wire = input()
    let parsed = try config_arena.parse(mut space, view(wire))
    match move parsed {{
        config_arena.ParseResult.Parsed(entries) {{
            mut digest: u32 = 1
            for item in entries.storage {{
                digest = fold(digest, item.section)
                digest = fold(digest, item.key)
                digest = fold(digest, item.value)
            }}
            outcome.value = (entries.storage.len as i64) * 65536 + (digest as i64)
        }}
        config_arena.ParseResult.Invalid(problem) {{ outcome.value = (0 as i64) - 1000000 - (problem.start as i64) }}
    }}
    return
}}
// -1 allocation failure, -2 any other error, -3 leaked allocation.
export extern "C" fn probe(budget: usize) -> i64 {{
    mut outcome = Outcome {{ value: 0 as i64 }}
    let result = attempt(budget, mut outcome)
    if live_allocations() != 0 {{ return -3 as i64 }}
    if result == oom() {{ return -1 as i64 }}
    if result != ok() {{ return -2 as i64 }}
    return outcome.value
}}
fn main() {{}}
'''


def expected_probe(wire):
    status, text = oracle(wire)
    fields = text.split()
    if status:
        return -1000000 - int(fields[3])
    return int(fields[1]) * 65536 + int(fields[-1])


def stream_cases():
    """Every document the report must handle exactly like the oracle."""
    cases = {}
    for count in threshold_counts():
        pairs = distinct(count)
        cases[f'distinct-{count}'] = document(pairs)
        # Repeats of the first (root) and the last (sectioned) key.
        cases[f'duplicate-first-{count}'] = duplicated(pairs, 0)
        cases[f'duplicate-last-{count}'] = duplicated(pairs, count - 1)
    pairs = root_first(colliding([b'', b'a', b'zz'], 300))
    cases['collide-300'] = document(pairs)
    for at in (0, 150, 299):
        cases[f'collide-duplicate-{at}'] = duplicated(pairs, at)
    return cases


def interpreter_cases():
    # The reference interpreter is slow; keep its share small but over growth.
    small = {name: wire for name, wire in stream_cases().items()
             if name.rsplit('-', 1)[-1].isdigit() and int(name.rsplit('-', 1)[-1]) <= 33
             and not name.startswith('collide')}
    pairs = root_first(colliding([b'', b'a'], 40))
    small['collide-40'] = document(pairs)
    small['collide-duplicate-39'] = duplicated(pairs, 39)
    return small


# Forty entries grow the index twice from its initial eight buckets.
SWEEP = {'distinct': document(distinct(40)),
         'collide-duplicate': duplicated(root_first(colliding([b'', b'a', b'b'], 40)), 20)}


class IndexBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.folder = Path(temporary.name)

    def test_generated_inputs_exercise_what_they_claim(self):
        cases = stream_cases()
        for count in threshold_counts():
            self.assertTrue(oracle(cases[f'distinct-{count}'])[1].startswith(
                b'entries %d ' % count))
            for kind in ('first', 'last'):
                self.assertTrue(oracle(cases[f'duplicate-{kind}-{count}'])[1].startswith(
                    b'error duplicate-key'))
        pairs = colliding([b'', b'a', b'zz'], 300)
        self.assertEqual({section for section, _ in pairs}, {b'', b'a', b'zz'})
        self.assertEqual(len({composite_hash(*pair) % 2048 for pair in pairs}), 1)
        self.assertEqual(len(set(pairs)), 300)
        self.assertTrue(oracle(cases['collide-300'])[1].startswith(b'entries 300 '))

    def test_native_report_matches_oracle(self):
        native = self.folder / 'native'
        build(checked(REPORT), native, target='native', optimize=True)
        for name, wire in stream_cases().items():
            with self.subTest(name=name):
                result = subprocess.run([native / 'program'], input=wire,
                                        capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout), oracle(wire))
                self.assertEqual(result.stderr, b'')

    def test_interpreter_report_matches_oracle(self):
        current, output = [b''], []
        vm = Interpreter(checked(REPORT), lambda line: output.append((line+'\n').encode()),
                         input_reader=lambda limit: current[0], byte_writer=output.append,
                         limit=50000000)
        for name, wire in interpreter_cases().items():
            with self.subTest(name=name):
                current[0], output[:] = wire, []
                vm.steps = 0
                result = vm.run()
                self.assertIsNone(result.error)
                self.assertEqual((result.value, b''.join(output)), oracle(wire))
                self.assertEqual(vm.live, 0)

    @unittest.skipUnless(shutil.which('node'), 'Node required for Wasm guests')
    def test_wasm_guests_report_matches_oracle(self):
        source = REPORT.read_text().replace('arena(mut heap, 67108864)', 'arena(mut heap, 4194304)')
        self.assertIn('arena(mut heap, 4194304)', source)
        source += '\nexport extern "C" fn live()->usize {return live_allocations()}\n'
        path = self.folder / 'guest-report.crk'
        path.write_text(source)
        ir = checked(path)
        encoded = [(wire.hex(), *(lambda e: (e[0], e[1].hex()))(oracle(wire)))
                   for wire in stream_cases().values()]
        for engine in ('direct', 'clang'):
            with self.subTest(engine=engine):
                output = self.folder / f'guest-{engine}'
                if engine == 'direct':
                    build_direct(ir, output, wasm_memory_pages=256)
                else:
                    build(ir, output, target='wasm', optimize=True, wasm_memory_pages=256)
                result = subprocess.run(['node', '--input-type=module', '-e', GUEST_RUNNER,
                                         (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(), str(output)],
                                        input=json.dumps(encoded), text=True,
                                        capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'Node required for Wasm guests')
    def test_allocation_failure_sweep_agrees_on_every_engine(self):
        # One arena budget per call, every 4 bytes from 1 to past success, so the
        # failure lands on each carve in turn: index reservation, composite keys,
        # bucket chains, growth (whose failure is not an insert failure), copies
        # and the entry list. Each call either fails with "allocation failed" or
        # matches the oracle exactly, frees everything, and the engines agree.
        # Wasm runs largest budget first: its heap never splits blocks.
        for name, wire in SWEEP.items():
            with self.subTest(name=name):
                expected = expected_probe(wire)
                path = self.folder / f'sweep-{name}.crk'
                path.write_text(probe_source(wire))
                ir = checked(path)
                native = self.folder / f'sweep-{name}-native'
                _, manifest = build(ir, native, target='native', optimize=True)
                probe = getattr(ctypes.CDLL(str(native / 'module.so')),
                                manifest['probe']['symbol'])
                probe.argtypes, probe.restype = [ctypes.c_uint64], ctypes.c_int64
                top = 1
                while probe(top) != expected:
                    self.assertEqual(probe(top), -1, top)
                    top *= 2
                budgets = list(range(top + 512, 0, -4)) + [1]
                outcomes = {budget: probe(budget) for budget in budgets}
                self.assertEqual(set(outcomes.values()), {-1, expected})
                self.assertEqual(outcomes[1], -1)
                self.assertEqual(probe(top + 512), expected, 'native recovers')
                for engine in ('direct', 'clang'):
                    output = self.folder / f'sweep-{name}-{engine}'
                    if engine == 'direct':
                        build_direct(ir, output, wasm_memory_pages=4)
                    else:
                        build(ir, output, target='wasm', optimize=True, wasm_memory_pages=4)
                    calls = [('probe', [budget]) for budget in budgets + [top + 512]]
                    result = subprocess.run(
                        ['node', '--input-type=module', '-e', SWEEP_RUNNER,
                         (ROOT/'runtime/js/wasm-runtime.mjs').as_uri(), str(output)],
                        input=json.dumps(calls), capture_output=True, text=True, timeout=120)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    got = json.loads(result.stdout)
                    want = [{'value': str(outcomes[budget])} for budget in budgets]
                    self.assertEqual(got, want + [{'value': str(expected)}], engine)
                # The reference interpreter is slow: sample the sweep, and always
                # include the smallest succeeding budget and the one below it.
                minimum = min(b for b, value in outcomes.items() if value == expected)
                sample = sorted({1, minimum - 4, minimum, top + 512} | set(budgets[::331]))
                vm = Interpreter(ir, limit=50000000)
                function = ir.functions[ir.exports['probe']]
                for budget in sample:
                    self.assertEqual(vm.invoke(function, {'budget': Cell(budget)}),
                                     outcomes[budget], budget)
