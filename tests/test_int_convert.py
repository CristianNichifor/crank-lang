"""int.convert(T, x) returns number.Error!T: x itself, or Overflow where x is outside T, on every backend."""
import json, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.integer_types import INTEGER_RANGES

TYPES = tuple(ty for ty in ('i8', 'i16', 'i32', 'i64', 'isize', 'u8', 'u16', 'u32', 'u64', 'usize') if ty in INTEGER_RANGES)
PAIRS = [(source, target) for source in TYPES for target in TYPES]


def values(source, target):
    """The bounds of both types and their neighbours, where the source holds them."""
    low, high = INTEGER_RANGES[source]
    to_low, to_high = INTEGER_RANGES[target]
    return sorted({v for v in (low, high, 0, -1, 1, to_low - 1, to_low, to_high, to_high + 1) if low <= v <= high})


def literal(value, ty):
    """A literal of the type; the lowest value has no positive literal to negate."""
    return f'int.min_value({ty})' if value < 0 and value == INTEGER_RANGES[ty][0] else str(value)


def program():
    lines, expected = [], []
    for source, target in PAIRS:
        lines.append(f'fn show_{source}_{target}(x: {source}) {{\n    let v = int.convert({target}, x) catch |e| {{ print(error_name(e)) return }}\n    print(v)\n}}\n')
    lines.append('fn narrowed(x: i64) -> number.Error!u8 { return try int.convert(u8, x) }\n')
    lines.append('fn main() {\n')
    for source, target in PAIRS:
        low, high = INTEGER_RANGES[target]
        for value in values(source, target):
            lines.append(f'    show_{source}_{target}({literal(value, source)})\n')
            expected.append(str(value) if low <= value <= high else 'Error.Overflow')
    lines.append('    print(narrowed(255) catch 0, narrowed(256) catch 7, narrowed(-1) catch 9)\n}\n')
    expected.append('255 7 9')
    return 'import "core:number"\n' + ''.join(lines), expected


class IntConvertTests(unittest.TestCase):
    def test_every_backend_agrees_at_the_bounds(self):
        source_text, expected = program()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'convert.crk'
            source.write_text(source_text)
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=600)
                    self.assertEqual(result.stdout.splitlines()[:len(expected)], expected)

    def test_a_type_parameter_is_a_target_or_a_source(self):
        text = '''import "core:number"
fn narrow(comptime T: Type, x: i64) -> number.Error!T { return try int.convert(T, x) }
fn show(comptime T: Type, x: i64) {
    let v = int.convert(T, x) catch |e| { print(error_name(e)) return }
    print(v)
}
fn widen(comptime S: Type, x: S) -> number.Error!u16 { return int.convert(u16, x) }
fn main() {
    show(u8, 255)
    show(u8, 256)
    show(i16, -32769)
    show(u64, -1)
    show(usize, 7)
    print(narrow(i8, -128) catch 1, narrow(i8, 128) catch 1)
    let small: i8 = -1
    let big: u64 = 65535
    print(widen(i8, small) catch 9, widen(u64, big) catch 9, widen(u64, big + 1) catch 9)
}
'''
        expected = ['255', 'Error.Overflow', 'Error.Overflow', 'Error.Overflow', '7', '-128 1', '9 65535 9']
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'generic.crk'
            source.write_text(text)
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', backend, str(source)],
                                            capture_output=True, text=True, check=True, timeout=300)
                    self.assertEqual(result.stdout.splitlines()[:len(expected)], expected)

    def test_a_no_trap_freestanding_object_holds_it(self):
        # The failure is a value, so the emitted check is no trap site (E720) and calls nothing.
        text = ('export extern "C" fn narrow(x: i64) -> u8 { return int.convert(u8, x) catch 255 }\n'
                'export extern "C" fn to_signed(x: u64) -> i32 { return int.convert(i32, x) catch -1 }\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'free.crk'
            source.write_text(text)
            folder = Path(directory) / 'out'
            result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '-o', str(folder),
                                     '--target', 'native', '--profile', 'freestanding', '--no-trap'],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            evidence = json.loads((folder / 'module.freestanding.json').read_text())
            self.assertEqual((evidence['undefined_symbols'], evidence['trap_instructions']), ([], 0))

    def test_a_propagated_failure_builds_without_a_trap(self):
        text = '''import "core:number"
fn narrow(x: i64) -> number.Error!u8 { return try int.convert(u8, x) }
fn both(x: i64, y: u64) -> number.Error!i32 {
    let a = try narrow(x)
    let b = try int.convert(i32, y)
    return int.wrapping_add(a as i32, b)
}
export extern "C" fn summed(x: i64, y: u64) -> i32 { return both(x, y) catch -1 }
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'free.crk'
            source.write_text(text)
            folder = Path(directory) / 'out'
            result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '-o', str(folder),
                                     '--target', 'native', '--profile', 'freestanding', '--no-trap'],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            evidence = json.loads((folder / 'module.freestanding.json').read_text())
            self.assertEqual((evidence['undefined_symbols'], evidence['trap_instructions']), ([], 0))

    def test_rejects_what_is_not_an_integer(self):
        cases = {'int.convert(f64, 1)': 'E380', 'int.convert(u8, 1.5)': 'E380', 'int.convert(bool, 1)': 'E380',
                 'int.convert(u8, true)': 'E380', 'int.convert(1, 1)': 'E380', 'int.convert(u8)': 'E108'}
        with tempfile.TemporaryDirectory() as directory:
            for call, code in cases.items():
                with self.subTest(call=call):
                    source = Path(directory) / 'bad.crk'
                    source.write_text(f'fn main() {{\n    let v = {call} catch 0\n    print(v)\n}}\n')
                    result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'check', str(source)],
                                            capture_output=True, text=True, timeout=300)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(code, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
