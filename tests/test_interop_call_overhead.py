from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

import interop_call_overhead
from crank_lang.tooling import native_instruction_profile


class CallOverheadTests(unittest.TestCase):
    def test_opaque_extern_call_costs_more_until_the_kernel_is_visible(self):
        if not native_instruction_profile.available()[0]:
            self.skipTest('instruction counters unavailable')
        if not (shutil.which('clang') and shutil.which('ld.lld')):
            self.skipTest('clang and ld.lld are required')
        with tempfile.TemporaryDirectory() as work:
            rows = interop_call_overhead.measure(Path(work))['variants']
        per_iteration = {name: row['instructions_per_iteration'] for name, row in rows.items()}
        self.assertGreater(per_iteration['extern'], per_iteration['guest'] + 4)
        self.assertAlmostEqual(per_iteration['extern-thin'], per_iteration['extern'], delta=0.5)
        self.assertAlmostEqual(per_iteration['lto-what-if'], per_iteration['guest'], delta=0.5)
        for mode in ('thin', 'full'):
            self.assertLessEqual(per_iteration[f'extern-bitcode-{mode}'], per_iteration['guest'] * 1.05)


if __name__ == '__main__':
    unittest.main()
