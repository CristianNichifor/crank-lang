"""Stage 5 context selection and scoped control-flow differential checks."""
from pathlib import Path
import unittest

from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Interpreter
import test_direct_wasm as scalar


class WasmCapabilityTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    execute = scalar.DirectWasmTests.execute
    generate = scalar.DirectWasmTests.generate
    direct = scalar.DirectWasmTests.direct
    differential = scalar.DirectWasmTests.differential

    def test_scoped_contexts_on_reused_instance(self):
        path = Path(__file__).parent / 'pass' / 'wasm-capability-scopes.crk'
        checker = self.checked(path.read_text())
        typed = lower(checker)
        vm = Interpreter(typed)
        for test in typed.tests:
            vm.test(test)
        cases = [('snapshots', [])] + [('exits', [str(mode)]) for mode in range(4)]
        self.assertEqual(self.differential(checker, cases * 4),
                         [{'value': str(v)} for v in [99, 1247, 147, 343, 149] * 4])
