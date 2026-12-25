"""core:map gives the bytes of removed keys back in linear time, whatever the
lengths of the keys, and without a second slab (docs/reference/map.md)."""
from functools import cache
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.interpreter.runtime import Cell, Interpreter
from native_exports import native_calls
from test_map import oracle
from tools.checks.conformance import checked
import test_direct_wasm as scalar

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/map-compaction.crk'
MASK = 2**64 - 1
SIZES = ((0, 1, 2, 3, 4, 5, 8, 40), (1,), (4,), (1, 3, 300, 2), (65536, 3, 65535, 70000))
# kind, seed, steps, keys: the arguments of churned.
CHURNS = [(kind, 1, 600, 60) for kind in range(4)]
# room, layers, live, live_size, gone, gone_size: the arguments of piled.
PILES = {
    'chosen starts': (256, 16, 24, 4, 8, 52),
    'one length': (256, 4, 64, 32, 64, 32),
    'one byte': (4, 1, 16, 1, 1, 112),
    'three bytes': (256, 8, 32, 3, 1, 416),
    'nothing stays': (4, 1, 0, 4, 16, 64),
    'one key leaves': (4, 1, 8, 8, 1, 64),
    'pages': (4, 2, 1, 4096, 1, 4096),
}
# These take the interpreter minutes.
LONG_CHURNS = [(3, 2, 6000, 90), (4, 1, 200, 12), (0, 3, 6000, 700)]
LONG_PILE = (4, 2, 1, 65536, 1, 65536)
PROTOTYPES = 'void *refusable_malloc(__SIZE_TYPE__); void *refusable_realloc(void *, __SIZE_TYPE__);\n'
# Refuses allocation number REFUSE and the one after it, the exact retry.
REFUSE = '''#include <stdio.h>
#include <stdlib.h>
static unsigned long turn, asked;
__attribute__((constructor)) static void begin(void) { turn = strtoul(getenv("REFUSE"), 0, 10); }
__attribute__((destructor)) static void end(void) { fprintf(stderr, "asked %lu", asked); }
static int refused(void) { asked++; return turn && (asked == turn || asked == turn + 1); }
void *refusable_malloc(size_t bytes) { return refused() ? 0 : malloc(bytes); }
void *refusable_realloc(void *old, size_t bytes) { return refused() ? 0 : realloc(old, bytes); }
'''
STRIDE = int(os.environ.get('REFUSED_STRIDE', 23))


@cache
def spelled(size, number, wide):
    letters = bytearray(b'z' * size)
    for i in range(min(size, 4)): letters[i] = 97 + number // 26**i % 26
    if size > 3: letters[3] = 97 + number // 17576
    head = {0: b'', 1: b'', 2: b'\xc3', 3: b'\xe2\x82'}.get(size, b'\xf0\x9f\x98') if wide else b''
    if head: letters[:len(head) + 1] = head + bytes([128 + number % 64])
    return bytes(letters)


hashed = cache(oracle)


def fold(digest, value): return (digest ^ value) * 1099511628211 & MASK


def model(kind, seed, steps, keys):
    """What churned returns, from a list of entries in the order of the map."""
    entries, state, digest = [], seed, 1
    for step in range(steps):
        state = (state * 6364136223846793005 + 1442695040888963407) & MASK
        drawn = state >> 33
        what = ((0, 0, 0, 0, 0, 1, 2, 3), (0, 0, 4, 4, 1, 1, 2, 3))[step // 64 % 2][drawn % 8]
        number = drawn // 8 % keys
        key = spelled(SIZES[kind][number % len(SIZES[kind])], number, number % 5 == 0)
        at = next((i for i, entry in enumerate(entries) if entry[0] == key), None)
        done = 1 if what == 0 else 0
        if what == 0:
            if at is None: entries.append([key, step + 10])
            else: entries[at][1] = step + 10
        elif at is not None:
            done = 2 if what == 4 else entries[at][1]
            if what == 3: entries[at][1] = step + 10
            elif what == 2: del entries[at]
            else:
                entries[at] = entries[-1]
                entries.pop()
        digest = fold(digest, done)
        if step % 16 == 15:
            inner = 7
            for key, value in entries: inner = fold(fold(inner, value), hashed(key))
            digest = fold(digest, inner)
    return (digest ^ digest >> 32) & 0xFFFFFFFF


class MapCompactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = checked(FIXTURE)

    def interpret(self, name, arguments, fits=None):
        vm = Interpreter(self.ir, limit=100_000_000)
        if fits: vm.heap_fits = fits
        function = self.ir.functions[name]
        result = vm.invoke(function, {parameter.value: Cell(value) for parameter, value in zip(function.attrs['params'], arguments)})
        self.assertEqual(vm.live, 0)
        return result, vm.steps

    def test_the_lengths_of_the_keys_do_not_choose_the_cost(self):
        # A step is a statement or an expression, so the count is exact. Removed keys
        # under five bytes cost a turn each byte; the others are skipped at once.
        for name, pile in PILES.items():
            _, layers, live, _, gone, _ = pile
            with self.subTest(name):
                cost = self.interpret('piled', [*pile, 1])[1] - self.interpret('piled', [*pile, 0])[1]
                self.assertLess(cost, 1000 + 300 * layers * (live + gone))

    def test_every_backend_agrees_with_the_model(self):
        calls = [('churned', list(churn)) for churn in CHURNS] + [('piled', [*pile, 2]) for pile in PILES.values()]
        expected = [model(*churn) for churn in CHURNS] + [layers * live + 1 for _, layers, live, *_ in PILES.values()]
        for (name, arguments), result in zip(calls, expected):
            self.assertEqual(self.interpret(name, arguments)[0], result, (name, arguments))
        calls += [('churned', list(churn)) for churn in LONG_CHURNS] + [('piled', [*LONG_PILE, 2])]
        expected += [model(*churn) for churn in LONG_CHURNS] + [3]
        texts = [(name, [str(value) for value in arguments]) for name, arguments in calls]
        with tempfile.TemporaryDirectory() as folder:
            build_direct(self.ir, folder)
            self.assertEqual([int(row['value']) & 0xFFFFFFFF for row in scalar.DirectWasmTests.execute(self, folder, texts, timeout=120)], expected)
        if not shutil.which('clang'): self.skipTest('Clang is not installed')
        with tempfile.TemporaryDirectory() as folder:
            build(self.ir, folder, optimize=True)
            self.assertEqual(native_calls(folder, calls), expected)
            self.assertEqual([int(row['value']) & 0xFFFFFFFF for row in scalar.DirectWasmTests.execute(self, folder, texts, timeout=120)], expected)

    def test_each_refused_allocation_leaves_the_map_as_it_was(self):
        churn = (3, 1, 200, 60)
        expected, asked, turn = model(*churn), 1, 0
        while turn < asked:
            asked = 0

            # The larger request and the exact one after it.
            def fits(_bytes):
                nonlocal asked
                asked += 1
                return asked - 1 not in (turn, turn + 1)

            with self.subTest(turn=turn): self.assertEqual(self.interpret('churned', churn, fits)[0], expected)
            turn += 1
        self.assertGreater(turn, 10)

    @unittest.skipUnless(shutil.which('clang') and host_target().program_name == 'program', 'needs ELF or Mach-O Clang')
    def test_sanitizers_accept_it_also_when_storage_is_refused(self):
        text = CBackend(self.ir).generate()[0]
        for call in ('malloc', 'realloc'):
            self.assertIn(f'={call}(', text)
            text = text.replace(f'={call}(', f'=refusable_{call}(')
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'map.c').write_text(PROTOTYPES + text)
            (folder / 'refuse.c').write_text(REFUSE)
            subprocess.run(['clang', '-std=c11', '-O1', '-g', '-w', '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                            folder / 'map.c', folder / 'refuse.c', '-lm', '-o', folder / 'map'], check=True, capture_output=True, timeout=300)

            def run(turn):
                ran = subprocess.run([folder / 'map'], capture_output=True, text=True, timeout=120, env={**os.environ, 'REFUSE': str(turn)})
                errors, _, asked = ran.stderr.rpartition('asked ')
                self.assertEqual((ran.returncode, errors, [int(line) for line in ran.stdout.split()]), (0, '', expected), turn)
                return int(asked)

            expected = [model(kind, seed, 3000, 90) for kind in range(4) for seed in (1, 2, 3)] + [model(4, 1, 200, 12)]
            asked = run(0)
            for turn in range(1, asked + 1, STRIDE): run(turn)


if __name__ == '__main__':
    unittest.main()
