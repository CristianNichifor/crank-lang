"""Guards on usize fields of record bindings prove index checks on both backends."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from test_native_bounds_facts import function_bodies

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402

SOURCE = """module tests.field_bounds_facts

error Error { Failed }

type Cursor {
    pos: usize
    count: usize
}

fn guarded_field(source: []u8, state: mut Cursor) -> u8 {
    if state.pos < source.len { return source[state.pos] }
    return 0
}

fn stepped_field(source: []u8, state: mut Cursor) -> usize {
    mut total: usize = 0
    while state.pos + 1 < source.len {
        total += source[state.pos + 1] as usize
        state.pos += 1
    }
    return total
}

fn bump(state: mut Cursor) { state.pos += 7 }

fn lent_field(source: []u8, state: mut Cursor) -> u8 {
    if state.pos < source.len {
        bump(mut state)
        return source[state.pos]
    }
    return 0
}

fn clamp_index(source: []u8, state: mut Cursor) -> usize {
    if state.pos >= source.len { return source.len - 1 }
    return state.pos
}

fn clamped(source: []u8, state: mut Cursor) -> u8 {
    let at = clamp_index(source, mut state)
    return source[at]
}

fn clamped_direct(source: []u8, state: mut Cursor) -> u8 {
    return source[clamp_index(source, mut state)]
}

fn unclamped(source: []u8, state: mut Cursor) -> usize {
    if state.pos > 100 { return 0 }
    return state.pos
}

fn unclamped_read(source: []u8, state: mut Cursor) -> u8 {
    let at = unclamped(source, mut state)
    return source[at]
}

fn main() -> Error!i32 {
    let text = [6]u8 {49, 50, 32, 51, 32, 52}
    mut cursor = Cursor { pos: 2, count: 0 }
    print(guarded_field(text, mut cursor), stepped_field(text, mut cursor), cursor.pos)
    cursor.pos = 9
    print(guarded_field(text, mut cursor))
    print(clamped(text, mut cursor), clamped_direct(text, mut cursor))
    cursor.pos = 3
    print(unclamped_read(text, mut cursor))
    cursor.pos = 0
    print(lent_field(text, mut cursor))
    return 0
}
"""

EXPECTED = b'32 135 5\n0\n52 52\n51\n'
NAMES = ('guarded_field', 'stepped_field', 'bump', 'lent_field', 'clamp_index', 'clamped', 'clamped_direct', 'unclamped',
         'unclamped_read')


class FieldBoundsFactsTests(unittest.TestCase):
    def build_and_run(self, backend):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'fields.crk')
            source.write_text(SOURCE)
            return subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', backend, str(source)],
                                  capture_output=True, timeout=120, cwd=tmp)

    def test_direct_wasm_matches_the_interpreter(self):
        run = self.build_and_run('direct-wasm')
        self.assertTrue(run.stdout.startswith(EXPECTED), run.stdout + run.stderr)
        self.assertIn(b'error[R004]', run.stdout + run.stderr)

    @unittest.skipUnless(shutil.which('clang'), 'Clang is required')
    def test_native_drops_checks_until_the_record_is_lent(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'fields.crk')
            source.write_text(SOURCE)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', '--target', 'native',
                            '--native-artifact', 'exe', '-o', str(out), str(source)],
                           check=True, capture_output=True, timeout=120)
            bodies = function_bodies((out / 'module.c').read_text(), NAMES)
            self.assertNotIn('uni_index(', bodies['guarded_field'])
            self.assertNotIn('uni_index(', bodies['stepped_field'])
            # Lending the record with mut may move the field.
            self.assertIn('uni_index(', bodies['lent_field'])
            # A result every return keeps below the slice argument's length
            # proves the read; a result only below 100 does not.
            self.assertNotIn('uni_index(', bodies['clamped'])
            self.assertNotIn('uni_index(', bodies['clamped_direct'])
            self.assertIn('uni_index(', bodies['unclamped_read'])
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
            self.assertEqual(run.stdout, EXPECTED)
            self.assertNotEqual(run.returncode, 0)


if __name__ == '__main__':
    unittest.main()
