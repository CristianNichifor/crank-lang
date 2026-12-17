"""buffer_append: one growth step, bulk copy, and failure on every backend."""
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build as clang_build
from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
from crank_lang.frontend.frontend import compile_source
from test_bounded_memory import RUN


ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')
NODE = shutil.which('node')
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm') if CLANG else ('interpreter', 'direct-wasm')

GROWTH = "import \"base:mem\"\nerror Error { include mem.Error }\ntype P { x: i32, y: i64 }\nfn work() -> Error!i32 {\n    mut heap = system_allocator()\n    mut b = try buffer_reserve(u8, mut heap, 2)\n    let src = try buffer_fill(mut heap, 5, 7 as u8)\n    try buffer_append(mut b, src)\n    try buffer_append(mut b, src[1..3])\n    assert_equal(b.len, 7)\n    assert_equal(buffer_capacity(b), 10)\n    try buffer_append(mut b, src[0..1])\n    assert_equal(buffer_capacity(b), 10)\n    assert_equal(b[7], 7 as u8)\n    mut w = try buffer_reserve(i32, mut heap, 0)\n    mut i = 0\n    while i < 10 {\n        mut chunk = try buffer_reserve(i32, mut heap, 3)\n        try buffer_push(mut chunk, i)\n        try buffer_push(mut chunk, i * 2)\n        try buffer_push(mut chunk, i * 3)\n        try buffer_append(mut w, chunk)\n        i = i + 1\n    }\n    assert_equal(w.len, 30)\n    assert_equal(w[29], 27)\n    mut ps = try buffer_reserve(P, mut heap, 1)\n    mut qs = try buffer_reserve(P, mut heap, 2)\n    try buffer_push(mut qs, P {x: 1, y: 2 as i64})\n    try buffer_push(mut qs, P {x: 3, y: 4 as i64})\n    try buffer_append(mut ps, qs)\n    try buffer_append(mut ps, qs)\n    assert_equal(ps.len, 4)\n    assert_equal(ps[3].y, 4 as i64)\n    return w[29] + ps[0].x\n}\nfn main() {\n    let n = work() catch -1\n    print(n)\n}\n"

# An arena-backed buffer grows within its arena.
ARENA = "import \"base:mem\"\nerror Error { include mem.ArenaError, include mem.Error }\nfn work() -> Error!i32 {\n    mut heap = system_allocator()\n    mut a = try arena(mut heap, 4096)\n    mut b = try buffer_reserve(u8, mut a, 2)\n    let src = try buffer_fill(mut heap, 100, 9 as u8)\n    try buffer_append(mut b, src)\n    try buffer_append(mut b, src[0..50])\n    assert_equal(b.len, 150)\n    return b[149] as i32 + buffer_capacity(b) as i32\n}\nfn main() { print(work() catch -1) }\n"

# Growing 40000 bytes by 40000 more cannot fit three pages; the prefix stays intact.
BOUNDED = """
    import "base:mem"
  error Error { include mem.ArenaError, include mem.PopError }
  fn oom() -> mem.Error!void { fail mem.Error.OutOfMemory }
    fn work() -> Error!i32 {
        mut heap = system_allocator()
        mut b = try buffer_fill(mut heap, 40000, 3 as u8)
        let more = try buffer_fill(mut heap, 40000, 5 as u8)
        let result = buffer_append(mut b, more)
        mut recovered = 0
        if result == oom() {
            assert_equal(b.len, 40000)
            assert_equal(buffer_capacity(b), 40000)
            mut small = try buffer_reserve(u8, mut heap, 8)
            try buffer_append(mut small, more[0..4])
            recovered = 100 + small[3] as i32
        } else { try result }
        return recovered + b[b.len - 1] as i32
    }
    export extern "C" fn probe() -> i32 {
        let n = work() catch -1
        assert_equal(live_allocations(), 0)
        return n
    }
"""

# The appended length exceeds the 64 MiB allocation limit.
LIMIT = """
    import "base:mem"
  error Error { include mem.ArenaError, include mem.PopError }
  fn oom() -> mem.Error!void { fail mem.Error.OutOfMemory }
    fn work() -> Error!i32 {
        mut heap = system_allocator()
        mut b = try buffer_fill(mut heap, 40000000, 3 as u8)
        let more = try buffer_fill(mut heap, 30000000, 5 as u8)
        if buffer_append(mut b, more) == oom() {
            assert_equal(b.len, 40000000)
            return 1
        }
        return 0
    }
    fn main() { print(work() catch -1) }
"""


class BufferAppendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def checked(self, source):
        _, _, checker, errors = compile_source(source)
        self.assertEqual(errors, [], '\n'.join(e.message for e in errors))
        return checker

    def run_program(self, source, backend):
        path = self.directory / 'program.crk'
        path.write_text(source)
        result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'run', '--backend', backend, str(path)],
                                capture_output=True, text=True, timeout=600, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.splitlines()[0]

    def test_growth_and_copy_agree_on_every_backend(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.assertEqual(self.run_program(GROWTH, backend), '28')
                self.assertEqual(self.run_program(ARENA, backend), '209')

    def test_native_append_tests_the_room_first(self):
        # A count that fits the room needs neither the limit test nor the growth path.
        if not CLANG:
            self.skipTest('Clang is required for the native backend')
        path, out = self.directory / 'growth.crk', self.directory / 'out'
        path.write_text(GROWTH)
        built = subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(path), '--target', 'native', '-o', str(out)],
                               capture_output=True, text=True, timeout=180, cwd=ROOT)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        code = re.sub(r'^#line .*\n', '', (out / 'module.c').read_text(), flags=re.M)
        room = re.findall(r'#else\n\s*if \((\w+) > (\S+)\.capacity - \2\.len\) \{\n\s*if \(\1 > \(UNI_ALLOCATION_LIMIT', code)
        self.assertEqual(len(room), 6, code)

    def test_native_limit_failure_keeps_prefix(self):
        if not CLANG:
            self.skipTest('Clang is required for the native backend')
        self.assertEqual(self.run_program(LIMIT, 'native'), '1')

    def test_bounded_wasm_failure_then_recovery(self):
        if not NODE:
            self.skipTest('Node is required for raw Wasm memory checks')
        checker = self.checked(BOUNDED)
        engines = ('direct', 'clang') if CLANG else ('direct',)
        for engine in engines:
            for pages, expected in [(3, 108), (6, 5)]:
                with self.subTest(engine=engine, pages=pages):
                    out = self.directory / engine
                    if engine == 'direct':
                        direct_build(checker, out, wasm_memory_pages=pages)
                    else:
                        clang_build(checker, out, target='wasm', optimize=True, wasm_memory_pages=pages)
                    result = subprocess.run([NODE, '-e', RUN, out, str(pages), json.dumps([('probe', [], expected)] * 3)],
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejections(self):
        cases = {
            'owning': ('error Error { Failed }\nfn f(b: mut Buffer(Buffer(u8)), s: []Buffer(u8)) -> Error!void { return buffer_append(mut b, s) }', 'E122'),
            'element': ('error Error { Failed }\nfn f(b: mut Buffer(u8), s: []i32) -> Error!void { return buffer_append(mut b, s) }', None),
            'not mut': ('error Error { Failed }\nfn f(b: mut Buffer(u8), s: []u8) -> Error!void { return buffer_append(b, s) }', 'E111'),
            'arity': ('error Error { Failed }\nfn f(b: mut Buffer(u8)) -> Error!void { return buffer_append(mut b) }', 'E108'),
        }
        for name, (source, code) in cases.items():
            with self.subTest(name=name):
                _, _, _, errors = compile_source(source)
                self.assertTrue(errors)
                if code: self.assertEqual(errors[0].code, code, errors[0].message)


if __name__ == '__main__':
    unittest.main()
