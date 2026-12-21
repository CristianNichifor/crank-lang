"""Packed Direct Wasm operations on the compact u32 mask ABI."""
from collections import Counter
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.modules import compile_path
from tools.profiling.simd_pricing_probe.run import body_counts


OPS = {
    'bitmask': (0x09, 0x0c, 0x4e, 0x1b),
    'bit_and': (0x09, 0x09, 0x0c, 0x4e, 0x4e, 0x1b),
    'bit_or': (0x09, 0x09, 0x0c, 0x4e, 0x50, 0x1b),
    'bit_xor': (0x09, 0x09, 0x0c, 0x4e, 0x51, 0x1b),
    'bit_not': (0x09, 0x0c, 0x0c, 0x4e, 0x51, 0x1b),
    'count': (0x09, 0x0c, 0x4e, 0x1b),
    'any': (0x09, 0x0c, 0x4e, 0x53),
    'all': (0x09, 0x0c, 0x0c, 0x4e, 0x51, 0x53),
}
SHAPES = {'u8': 16, 'i8': 16, 'u16': 8, 'i16': 8, 'u32': 4,
          'i32': 4, 'u64': 2, 'i64': 2, 'f32': 4, 'f64': 2}


def source():
    lines = ['import "base:simd"', 'import "core:simd_mask" as mask']
    for ty, lanes in SHAPES.items():
        lines.append(f'''
type Shape_{ty} = simd.Vector({ty}, {lanes})
export extern "C" fn verify_{ty}(x: u32, y: u32) -> bool {{
    let a = mask.Mask(Shape_{ty}) {{ bits: x }}
    let b = mask.Mask(Shape_{ty}) {{ bits: y }}
    let low: u32 = {(1 << lanes) - 1}
    let clipped = x & low
    mut count: usize = 0
    for i in 0..{lanes} {{
        count = count + (((clipped >> (i as u32)) & 1) as usize)
    }}
    return mask.bitmask(a) == clipped
        and mask.bit_and(a, b).bits == ((x & y) & low)
        and mask.bit_or(a, b).bits == ((x | y) & low)
        and mask.bit_xor(a, b).bits == ((x ^ y) & low)
        and mask.bit_not(a).bits == (clipped ^ low)
        and mask.count(a) == count
        and mask.any(a) == (clipped != 0)
        and mask.all(a) == (clipped == low)
}}
''')
    return '\n'.join(lines)


class CompactMaskTests(unittest.TestCase):
    def test_instruction_inventory_and_gate_independence(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        path = root / 'main.crk'
        path.write_text(source())
        _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        for integer, floating in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(integer=integer, floating=floating):
                backend = DirectWasmBackend(checker, experimental_v128=integer,
                                            experimental_float_v128=floating)
                binary, _ = backend.generate()
                bodies = dict(body_counts(binary))
                expected_shapes = 8 * integer + 2 * floating
                for name, ops in OPS.items():
                    matches = [bodies[index] for fn, index in backend.functions.items()
                               if re.fullmatch(rf'm[0-9]+__{name}__ct_[0-9]+', fn)]
                    observed = [body for body in matches if body]
                    self.assertEqual(observed, [Counter(ops)] * expected_shapes)
                path = root / f'compact-{integer}-{floating}.wasm'
                path.write_bytes(binary)
                if shutil.which('node'):
                    subprocess.run(['node', '-e', '''
const assert = require('node:assert/strict');
const binary = require('node:fs').readFileSync(process.argv[1]);
const {exports} = new WebAssembly.Instance(new WebAssembly.Module(binary));
for (const [name, run] of Object.entries(exports)) {
    if (!name.startsWith('verify_')) continue;
    const values = [0, 1, 2, 3, 5, 15, 255, 0x8000, 0xffff, 0x80000000,
                    0xffff0000, 0xffff8003, 0xaaaa8005, 0xffffffff];
    for (const x of values) for (const y of values) {
        assert.equal(run(x, y), 1, name + '(' + x + ', ' + y + ')');
    }
}
''', path], check=True, timeout=30)
