"""A record literal may name its record through a type alias."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def crank(*words):
    return subprocess.run([sys.executable, str(ROOT / 'crank.py'), *words], capture_output=True, text=True, cwd=ROOT)


class AliasRecordLiteralTest(unittest.TestCase):
    def source(self, text, *words):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(text)
            return crank(*words, str(path))

    def test_alias_of_a_record(self):
        done = self.source('''type Point { x: i32, y: i32 }
type Place = Point
type Spot = Place
fn main() -> i32 {
    let p = Place { x: 40, y: 2 }
    let q: Point = Spot { x: p.x, y: p.y }
    print(q.x + q.y)
    return 0
}
''', 'run')
        self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ['42']), done.stdout + done.stderr)

    def test_upper_case_alias_of_a_lower_case_c_record(self):
        done = self.source('''extern "C" type demo_point { x: i32, y: i32 }
type DemoPoint = demo_point
fn sum(p: demo_point) -> i32 { return p.x + p.y }
fn main() -> i32 {
    print(sum(DemoPoint { x: 40, y: 2 }))
    return 0
}
''', 'check', '--target', 'native')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_alias_of_a_generic_record(self):
        done = self.source('''type Pair(comptime T: Type) { a: T, b: T }
type P = Pair(i32)
fn main() -> i32 {
    let p = P { a: 40, b: 2 }
    let q: Pair(i32) = p
    print(q.a + q.b)
    return 0
}
''', 'run')
        self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ['42']), done.stdout + done.stderr)

    def test_alias_imported_from_another_module(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / 'shapes.crk').write_text('''pub type Point { x: i32, y: i32 }
pub type Pair(comptime T: Type) { a: T, b: T }
pub type Place = Point
pub type P = Pair(i32)
pub fn sum(p: Point) -> i32 { return p.x + p.y }
''')
            (folder / 'main.crk').write_text('''import shapes.{Place, P, sum}
fn main() -> i32 {
    let p = P { a: 40, b: 2 }
    print(sum(Place { x: p.a, y: p.b }))
    return 0
}
''')
            done = crank('run', str(folder / 'main.crk'))
            self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ['42']), done.stdout + done.stderr)
            (folder / 'main.crk').write_text('''import "project:shapes"
fn main() -> i32 {
    let p = shapes.P { a: 40, b: 2 }
    print(shapes.sum(shapes.Place { x: p.a, y: p.b }))
    return 0
}
''')
            done = crank('run', str(folder / 'main.crk'))
            self.assertEqual((done.returncode, done.stdout.splitlines()[:1]), (0, ['42']), done.stdout + done.stderr)

    def test_alias_of_a_number_is_still_no_record(self):
        done = self.source('''type Wide = i64
fn main() -> i32 {
    let w = Wide { x: 1 }
    return 0
}
''', 'check')
        self.assertEqual(done.returncode, 1)
        self.assertIn('E102', done.stdout + done.stderr)


if __name__ == '__main__':
    unittest.main()
