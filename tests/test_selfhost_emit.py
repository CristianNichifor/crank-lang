"""Byte-identity of the self-hosted scalar Direct Wasm emitter with direct_wasm.py.

Builds selfhost/emit-driver.uni natively once, then compares its module with
the Python direct emitter's for each program. A program the driver reports as
unported (exit 3) is skipped, not failed: the compiler falls back to Python.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'selfhost' / 'emit-driver.uni'

PROGRAMS = {
    'while_compound_assignment': """
fn total(limit: i32) -> i64 {
    mut count: i32 = 0
    mut sum: i64 = 1
    while count < 10 {
        count += 1
        sum *= 3
        sum -= 1
    }
    return sum
}

fn main() -> i32 {
    let t = total(4)
    return 0
}
""",
    'if_else_branch_range': """
fn scale(x: i32, y: u8) -> i32 {
    mut total: i32 = 0
    let small: i32 = x % 100
    if small < 50 {
        total = small * 1000
    } else if small > 90 {
        total = 2
    } else {
        total = 7
    }
    if y >= 3 {
        total += 1
    }
    return total
}

fn main() -> i32 {
    let r = scale(3, 4)
    return r
}
""",
    'break_continue_true_loop': """
fn spin(n: u32) -> u32 {
    mut i: u32 = 0
    mut odd: u32 = 0
    while true {
        i += 1
        if i > 20 { break }
        if i % 2 == 0 { continue }
        odd += 1
    }
    return odd
}

fn main() {
    mut flag: bool = false
    flag = spin(3) == 10
    return
}
""",
    'learn_range_guard': """
fn clamp_mul(x: i32) -> i32 {
    if x < 0 or x > 1000 {
        return 0
    }
    let y = x * 1000
    return y + 1
}

fn main() -> i32 {
    let r = clamp_mul(5)
    return r
}
""",
    'inline_single_site': """
fn add(a: i32, b: i32) -> i32 {
    return a + b
}

fn main() -> i32 {
    let x = add(2, 3)
    return x * 2
}
""",
    'checked_mix': """
fn mix(a: i64, b: i64) -> i64 {
    let c = a * b
    return c - a / b + a % b
}

fn pick(x: u32, y: u32) -> bool {
    return x < y and y != 0 or x == 7
}

fn neg(v: i32) -> i32 {
    return -v + -3
}

fn main() -> i32 {
    let m = mix(10, 3)
    let ok = pick(1, 2)
    let n = neg(4)
    return n
}
""",
    'unsigned_void_main': """
fn helper(a: u64, b: u64) -> u64 {
    return a * b + 1
}

fn small(x: u8, y: u8) -> u8 {
    return x + y
}

fn main() {
    let r = helper(3, 4)
    let s = small(1, 2)
    let t = helper(r, 5)
    return
}
""",
    'exact_ranges': """
fn main() -> i32 {
    let a = 100
    let b = a * 3 - 7
    let c: i64 = 5
    let d = c + c * c
    return b
}
""",
    'mask_test': """
fn small(x: i32) -> bool {
    return x == 1 or x == 3 or x == 5 or x == 9
}

fn main() -> i32 {
    let a = small(3)
    let b = small(4)
    let k: u32 = 7
    let w = k * 2 + 1
    return 0
}
""",
    'float_literals': """
fn area(r: f64) -> f64 {
    return r * r * 3.14159
}

fn small(x: f32) -> f32 {
    return x + 0.1 - -2.5e-3
}

fn main() -> i32 {
    let a = area(2.0)
    let b = small(1.5)
    let c = -a + 1e10
    let d: f64 = 0.0
    let e = -0.0
    return 0
}
""",
    'call_count_sum': """
fn spin(n: i64) -> i64 {
    return spin(n - 1) + spin(n - 2) + 1
}

fn other(n: i64) -> i64 {
    return n + 1
}

fn main() -> i32 {
    let a = other(4)
    let s = spin(3)
    return 0
}
""",
    'wide_unsigned_ranges': """
fn main() -> i32 {
    let a: u64 = 10000000000000000000
    let b = a + 5
    let c: usize = 9223372036854775900
    let d = c * 1
    return 0
}
""",
    'no_main': """
fn twice(x: i32) -> i32 {
    return x + x
}
""",
}


class SelfhostEmitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        out = Path(cls.scratch.name) / 'emit-driver'
        build = subprocess.run(
            [sys.executable, str(ROOT / 'uni.py'), 'build', '--target', 'native', '--release',
             '-o', str(out), str(DRIVER)],
            capture_output=True, cwd=ROOT, timeout=600,
        )
        if build.returncode != 0:
            raise AssertionError(build.stdout.decode('utf-8', 'replace') + build.stderr.decode('utf-8', 'replace'))
        cls.program = out / 'program'

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def python_module(self, path):
        out = Path(self.scratch.name) / (path.stem + '.py')
        build = subprocess.run(
            [sys.executable, str(ROOT / 'uni.py'), 'build', '--target', 'wasm', '--wasm-backend', 'direct',
             '-o', str(out), str(path)],
            capture_output=True, cwd=ROOT, timeout=120,
        )
        self.assertEqual(build.returncode, 0, build.stdout.decode('utf-8', 'replace'))
        return (out / 'module.wasm').read_bytes()

    def test_modules_match_python(self):
        for name, source in PROGRAMS.items():
            with self.subTest(name):
                path = Path(self.scratch.name) / f'{name}.uni'
                path.write_text(source.lstrip())
                run = subprocess.run([str(self.program)], input=path.read_bytes(), capture_output=True, timeout=60)
                if run.returncode == 3:
                    self.skipTest(f'{name}: construct not ported')
                self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
                self.assertEqual(run.stdout, self.python_module(path))


if __name__ == '__main__':
    unittest.main()
