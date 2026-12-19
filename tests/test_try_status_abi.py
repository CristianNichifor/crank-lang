"""Small fallible leaves inline; internal E!void results are their code."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402

SOURCE = textwrap.dedent('''\
    module scratch.try_status

    error Error { NegativeStep = "negative step" }

    fn step(value: i32) -> Error!void {
        if value < 0 { fail Error.NegativeStep }
        return
    }
    fn level(value: i32) -> Error!void {
        try step(value)
        try step(value - 1)
        return
    }
    fn wide(value: i32) -> Error!i64 {
        try level(value)
        return value as i64 * 3000000000
    }
    fn small(value: i32) -> Error!i32 {
        let w = try wide(value)
        return (w / 1000000000) as i32
    }
    export extern "C" fn probe(value: i32) -> i32 {
        return small(value) catch -7
    }
    fn main() -> Error!void {
        assert_equal(probe(5), 15)
        assert_equal(probe(0), -7)
        level(-3) catch print("caught", 1)
        try level(0)
        return
    }
''')
TYPED = textwrap.dedent('''\
    error Low { Bad = "bad" }
    error Other { Odd = "odd" }
    error High { include Other, include Low }

    fn low(value: i32) -> Low!void {
        if value < 0 { fail Low.Bad }
    }
    fn high(value: i32) -> High!i32 {
        try low(value)
        return value
    }
    fn main() { print(high(-1) catch 7) }
''')

# word is a fallible leaf that only the item/list cycle calls; spare has the
# same body but main calls it too.
PARSER = textwrap.dedent('''\
    module scratch.parser

    error Error { Bad = "bad" }

    type Cursor { pos: usize, words: u64 }

    fn letter(byte: u8) -> bool { return byte >= 97 and byte <= 122 }

    fn word(data: []u8, c: mut Cursor) -> Error!void {
        mut pos = c.pos
        while pos < data.len and letter(data[pos]) { pos += 1 }
        if pos == c.pos or pos - c.pos > 16 { fail Error.Bad }
        c.words += 1
        c.pos = pos
    }
    fn spare(data: []u8, c: mut Cursor) -> Error!void {
        mut pos = c.pos
        while pos < data.len and letter(data[pos]) { pos += 1 }
        if pos == c.pos or pos - c.pos > 16 { fail Error.Bad }
        c.words += 1
        c.pos = pos
    }
    fn item(data: []u8, c: mut Cursor) -> Error!void {
        if c.pos < data.len and data[c.pos] == 40 {
            try list(data, mut c)
        } else {
            try word(data, mut c)
            try spare(data, mut c)
        }
    }
    fn list(data: []u8, c: mut Cursor) -> Error!void {
        c.pos += 1
        while c.pos < data.len and data[c.pos] != 41 { try item(data, mut c) }
        c.pos += 1
    }
    fn main() -> Error!void {
        mut c = Cursor {pos: 0, words: 0}
        let text = [10]u8 { 40, 97, 98, 40, 99, 100, 41, 101, 102, 41 }
        let data = text[0..10]
        try item(data, mut c)
        try spare(data, mut c)
        print(c.words)
    }
''')


@unittest.skipUnless(shutil.which('clang'), 'Clang is not installed')
class TryStatusAbiTests(unittest.TestCase):
    def build(self, directory, *flags, source=SOURCE):
        text, source = source, Path(directory) / 'try_status.crk'
        source.write_text(text)
        output = Path(directory) / 'out'
        subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '-o', str(output),
                        '--target', 'native', *flags], check=True, capture_output=True, text=True, timeout=120)
        return output

    def test_small_fallible_leaves_inline(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.build(directory)
            c = (output / 'module.c').read_text()
            self.assertIn('static inline __attribute__((always_inline)) __attribute__((unused)) UNI_ERES(', c)
            run = subprocess.run([str(output / host_target().program_name)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout.splitlines(), ['caught 1', 'negative step'])

    def test_a_leaf_only_a_call_cycle_calls_inlines(self):
        with tempfile.TemporaryDirectory() as directory:
            c = (self.build(directory, '--emit', 'c', source=PARSER) / 'module.c').read_text()
            forced = 'static inline __attribute__((always_inline)) __attribute__((unused)) UNI_ERES('
            self.assertRegex(c, re.escape(forced) + r'uni_type_\w+\) u_function_word_')
            self.assertNotRegex(c, re.escape(forced) + r'uni_type_\w+\) u_function_spare_')

    def test_release_build_keeps_failure_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.build(directory, '--release')
            run = subprocess.run([str(output / host_target().program_name)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 1)
            self.assertEqual(run.stdout.splitlines(), ['caught 1', 'negative step'])

    def test_mapped_error_code_is_known_to_fail(self):
        # Without it Clang keeps an inlined success value merged with the failure path.
        with tempfile.TemporaryDirectory() as directory:
            c = (self.build(directory, source=TYPED) / 'module.c').read_text()
            # E!void is its code; a value of at most 32 bits travels beside the code.
            self.assertRegex(c, r'UNI_ERES\(uni_type_\w+\) u_function_low_')
            self.assertRegex(c, r'UNI_CRES\(uni_type_\w+\) u_function_high_')
            self.assertRegex(c, r'\.failed=u_v_\d+\.failed \+ 1u\};\n(?:#line.*\n)?\s*UNI_ASSUME\(u_v_\d+\.failed != 0\);')


if __name__ == '__main__':
    unittest.main()
