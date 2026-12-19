"""The C emitter drops the same proven slice checks as Direct Wasm, no others.

Clang Wasm compiles the same C, so both native and Clang Wasm traps must
match the interpreter for out-of-range starts.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from test_direct_descending_indexes import SOURCE
from test_checked_mul64_differential import subprocess_outcomes

FLOORS = (-1, 0, 1, 4, 5)
PAIRS = [(at, count) for at in (0, 1, 4, 5) for count in (0, 3, 4)]
CASES = ([(name, (floor,)) for name in ('down_at', 'pairs_at', 'below_at', 'at_length_at', 'rewound_at')
          for floor in FLOORS]
         + [(name, pair) for name in ('digits_at', 'loose_at', 'last_at', 'last_unguarded_at') for pair in PAIRS])


def checked_indexes(c_source):
    """Bounds checks per emitted function, keyed by its source name."""
    counts, current = {}, None
    for line in c_source.splitlines():
        header = re.match(r'static .*\bu_function_(\w+?)_[0-9a-f]{12}\(.*\)$', line)
        if header:
            current = header.group(1)
            counts.setdefault(current, 0)
        elif current and 'uni_index(' in line:
            counts[current] += 1
    return counts


@unittest.skipUnless(scalar.CLANG, 'requires clang')
class NativeDescendingIndexTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))
        cls.temp = tempfile.TemporaryDirectory()
        build(cls.ir, cls.temp.name, target='both')

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_only_proven_stores_lose_their_checks(self):
        counts = checked_indexes((Path(self.temp.name) / 'module.c').read_text())
        order = ('down', 'pairs', 'below', 'at_length', 'rewound', 'digits', 'loose', 'last', 'last_unguarded', 'sum')
        by_name = {name: count for name, count in counts.items() if name in order}
        self.assertEqual(by_name, {'down': 0, 'pairs': 0, 'below': 1, 'at_length': 1, 'rewound': 1,
                                   'digits': 0, 'loose': 1, 'last': 1, 'last_unguarded': 2, 'sum': 0})

    def test_out_of_range_stores_trap_like_the_interpreter(self):
        vm, wanted = Interpreter(self.ir, limit=100000), []
        for name, args in CASES:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(value)})
            except Fault:
                wanted.append({'trap': True})
        self.assertTrue(any('trap' in item for item in wanted))

        def native(case):
            name, args = case
            proc = subprocess.run([sys.executable, scalar.ROOT / 'crank', 'call', self.temp.name, name,
                                   *map(str, args)], capture_output=True, text=True, timeout=60)
            return {'value': proc.stdout.strip()} if proc.returncode == 0 else {'trap': True}

        if sys.platform == 'win32':
            # ctypes can turn the exception into an ordinary Python error.
            # Require both a recognized trap and the runtime report.
            self.assertEqual(subprocess_outcomes(Path(self.temp.name), CASES, wanted), wanted)
        else:
            with ThreadPoolExecutor(4) as pool:
                self.assertEqual(list(pool.map(native, CASES)), wanted)
        calls = [(name, [str(arg) for arg in args]) for name, args in CASES]
        self.assertEqual(self.execute(Path(self.temp.name), calls), wanted)


if __name__ == '__main__':
    unittest.main()