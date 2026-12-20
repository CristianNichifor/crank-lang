"""A true range guard can discharge a check without changing its own execution."""
from collections import Counter
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.backends.direct_wasm.wasm_binary import OP
from crank_lang.backends.direct_wasm.wasm_code import decode
from tools.checks.conformance import checked
from test_native_bounds_facts import function_bodies


FIXTURE = Path(__file__).parent / 'pass' / 'normalized-guards.crk'
PROVEN = ('swapped', 'negated', 'nested')
CHECKED = ('boundary', 'different', 'either', 'changed')


class NormalizedGuardsTests(unittest.TestCase):
    def test_native_reads_are_checked_only_without_a_sufficient_guard(self):
        emitted, _ = CBackend(checked(FIXTURE)).generate()
        bodies = function_bodies(emitted, PROVEN + CHECKED)
        for name in PROVEN + CHECKED:
            with self.subTest(name=name):
                self.assertEqual(bodies[name].count('uni_index('), int(name in CHECKED))

    def test_direct_reads_keep_the_expected_number_of_checks(self):
        generate = MemoryEmitter.generate
        checks = {}

        def counted(emitter):
            code = generate(emitter)
            if emitter.fn.value in PROVEN + CHECKED:
                ops = Counter(op for op, _, _ in decode(code))
                checks[emitter.fn.value] = ops[OP['i64.ge_u'][0]]
            return code

        with patch.object(MemoryEmitter, 'generate', counted):
            DirectWasmBackend(checked(FIXTURE)).generate()
        # The comparison in the original guard remains, even if the
        # element check (another unsigned >= comparison) disappears.
        guards = {'negated', 'either', 'changed'}
        self.assertEqual(checks, {name: int(name in guards) + int(name in CHECKED)
                                  for name in PROVEN + CHECKED})
