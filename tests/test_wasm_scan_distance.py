"""Loop-invariant limits in Direct Wasm scanners, including wrapping starts."""
import shutil
import subprocess
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import Module, OP, const, local_get, local_set


POS, END, START = map(local_get, range(3))
SNAPSHOT = POS + local_set(2)
OPEN = b'\x02\x40\x03\x40'
CLOSE = b'\x0c\x00\x0b\x0b'
STOP = POS + END + OP['i64.eq'] + b'\x0d\x01'
STEP = POS + const(1, 'i64') + OP['i64.add'] + local_set(0)
EMPTY = POS + START + OP['i64.eq']
RESULT = b'\x04\x7e' + const(-1, 'i64') + OP['else'] + POS + OP['end']
SAVINGS = const(0, 'i32') + OP['drop']


def scan(width, *, moved=False):
    advance = const(width, 'i64') + OP['i64.add'] if moved else b''
    distance = b'' if moved else OP['i64.sub'] + const(width, 'i64')
    return (POS + advance + local_set(2) + OPEN + STOP
            + POS + START + distance + OP['i64.eq'] + b'\x0d\x01'
            + STEP + CLOSE + POS + advance + START + OP['i64.eq'] + RESULT)


def clean(code):
    return tidy(code, 2, 1, ('i64',), lambda _: (0, 0))[0]


class ScanDistanceTests(unittest.TestCase):
    def test_limit_calculated_once_and_empty_check_adjusted(self):
        for width in (4, 9, 10, 63):
            source = SAVINGS + scan(width)
            result = clean(source)
            self.assertEqual(result, scan(width, moved=True))
            self.assertLessEqual(len(result), len(source))
            self.assertLessEqual(len(decode(result)), len(decode(source)))
            inner = result.split(OPEN)[1].split(CLOSE)[0]
            self.assertEqual(inner, STOP + EMPTY + b'\x0d\x01' + STEP)

    def test_scanner_with_a_fresh_accumulator_and_an_early_exit(self):
        prefix = const(0, 'i64') + local_set(3) + OPEN
        # A delimiter can terminate the scan before the width comparison.
        stop = STOP + POS + local_get(3) + OP['i64.eq'] + b'\x0d\x01'

        def body(moved):
            return scan(10, moved=moved).replace(OPEN, prefix).replace(STOP, stop)

        original = SAVINGS + body(False)
        actual, slots = tidy(original, 4, 1, (), lambda _: (0, 0))
        self.assertEqual(slots, ())
        self.assertEqual(actual, body(True))

    def test_refuse_extra_observers_writes_other_comparisons_and_no_budget(self):
        original = scan(10)
        self.assertEqual(clean(original), original)
        guard = POS + START + OP['i64.lt_u'] + b'\x04\x40\x00\x0b'
        for body in (scan(3), scan(64),
                     original.replace(STOP, guard + STOP),
                     original.replace(STOP, START + local_set(1) + STOP),
                     original.replace(STOP, END + local_set(2) + STOP),
                     original.replace(SNAPSHOT, END + local_set(2)),
                     original.replace(EMPTY, POS + START + OP['i64.lt_u']),
                     original.replace(const(10, 'i64'), END),
                     original.replace(OPEN, b'\x02\x40' + END + local_set(0) + b'\x03\x40')):
            with self.subTest(body=body):
                self.assertEqual(clean(SAVINGS + body), body)

    @unittest.skipUnless(shutil.which("node"), "Node is required for Wasm execution")
    def test_empty_short_long_and_wraparound_scans(self):
        module = Module()
        for width in (4, 9, 10, 63):
            for name, body in [('original', scan(width)), ('optimized', clean(SAVINGS + scan(width)))]:
                slot = module.declare_function(('i64', 'i64'), 'i64', name + str(width))
                module.define_function(slot, ('i64',), body)
        script = """
const assert = require('node:assert/strict');
const e = new WebAssembly.Instance(new WebAssembly.Module(require('node:fs').readFileSync(0))).exports;
for (const width of [4, 9, 10, 63])
  for (const pos of [0n, 83n, -5n, -1n, (1n << 63n) - 2n])
    for (let n = 0n; n <= 70n; ++n)
      assert.equal(e['optimized' + width](pos, pos + n), e['original' + width](pos, pos + n));
"""
        subprocess.run(["node", "-e", script], input=module.encode(), timeout=10, check=True)
