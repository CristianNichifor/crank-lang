"""Debug builds map native code to .uni lines; release builds emit no #line."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = """module demo.trap

fn pick(values: [3]i32, index: usize) -> i32 {
    let doubled = index * 2
    return values[doubled]
}

fn main() {
    let values = [3]i32 { 1, 2, 3 }
    print("first:", pick(values, 0))
    print("second:", pick(values, 2))
}
"""


@unittest.skipUnless(shutil.which('clang'), 'Clang required for native builds')
class DebugLineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.source = self.directory / 'trap.uni'
        self.source.write_text(PROGRAM)

    def build(self, name, *args):
        out = self.directory / name
        subprocess.run([sys.executable, ROOT / 'uni.py', 'build', self.source, '-o', out,
                        '--target', 'native', '--native-artifact', 'exe', *args],
                       check=True, capture_output=True, text=True, timeout=120)
        return out

    def test_release_emits_no_line_directives(self):
        out = self.build('release', '--release')
        self.assertNotIn('#line', (out / 'module.c').read_text())

    def test_debug_lines_name_the_uni_source(self):
        out = self.build('debug')
        text = (out / 'module.c').read_text()
        directive = f'#line 5 "{self.source}"'
        self.assertIn(directive, text)
        # Every C line of a statement carries its own directive, so calls on
        # later C lines of a statement still report that statement's line.
        lines = text.splitlines()
        index = lines.index('    uni_u64 u_v_6 = uni_index((uni_i64)u_v_5, 3ULL);')
        self.assertEqual(lines[index - 1], directive)

    @unittest.skipUnless(shutil.which('llvm-symbolizer') and shutil.which('llvm-objdump'),
                         'llvm-symbolizer and llvm-objdump required')
    def test_symbolizer_maps_call_sites_to_uni_lines(self):
        program = self.build('debug') / 'program'
        disassembly = subprocess.run(['llvm-objdump', '-d', '--no-show-raw-insn', program],
                                     check=True, capture_output=True, text=True).stdout
        body = disassembly.split('<u_function_1>:', 1)[1].split('\n\n', 1)[0]
        calls = [m.group(1) for m in re.finditer(r'^\s*([0-9a-f]+):\s+call\w*\s+\S+ <u_function_0>',
                                                 body, re.M)]
        self.assertEqual(len(calls), 2)
        symbolized = subprocess.run(['llvm-symbolizer', f'--obj={program}', *('0x' + c for c in calls)],
                                    check=True, capture_output=True, text=True).stdout
        locations = re.findall(r'trap\.uni:(\d+):', symbolized)
        self.assertEqual(locations, ['10', '11'])


if __name__ == '__main__':
    unittest.main()
