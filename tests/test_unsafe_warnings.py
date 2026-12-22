import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import tempfile

from crank_lang.frontend.modules import compile_path


def warnings_of(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.crk"
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
    assert not diagnostics, diagnostics
    return [w.code for w in checker.warnings]


class UnusedUnsafeTest(unittest.TestCase):
    def test_unsafe_without_an_unsafe_operation_warns(self):
        self.assertEqual(warnings_of("fn main() {\n    unsafe {\n        print(1)\n    }\n}\n"), ["W370"])

    def test_unsafe_around_a_pointer_read_is_quiet(self):
        source = ('import "base:ptr"\n\nfn main() {\n    let x = 1\n'
                  '    unsafe {\n        print(ptr.read(ptr.of(ref x)))\n    }\n}\n')
        self.assertEqual(warnings_of(source), [])

    def test_unsafe_around_an_arena_from_an_address_is_quiet(self):
        source = ('import "base:mem"\n\nfn left(base: usize) -> mem.ArenaError!usize {\n    unsafe {\n'
                  '        mut space = try arena_from_address(base, 64)\n        return arena_remaining(mut space)\n    }\n}\n\n'
                  'fn main() {\n    print(left(4096) catch 0)\n}\n')
        self.assertEqual(warnings_of(source), [])

    def test_unsafe_around_an_unsafe_atomic_ordering_is_quiet(self):
        # Without the block each of these is E763, so the block is not unused.
        for call in ("print(atomic.load(u32, flag, atomic.MemoryOrder.acquire))",
                     "atomic.store(u32, flag, 7, atomic.MemoryOrder.release)",
                     "print(atomic.wrapping_add(u32, flag, 1, atomic.MemoryOrder.acquire_release))"):
            with self.subTest(call=call):
                source = ('import "base:atomic"\n\nfn main() {\n    let flag = atomic.cell(u32, 0)\n'
                          '    unsafe {\n        ' + call + '\n    }\n}\n')
                self.assertEqual(warnings_of(source), [])

    def test_unsafe_around_a_safe_atomic_ordering_warns(self):
        source = ('import "base:atomic"\n\nfn main() {\n    let flag = atomic.cell(u32, 0)\n'
                  '    unsafe {\n        print(atomic.load(u32, flag, atomic.MemoryOrder.sequentially_consistent))\n    }\n}\n')
        self.assertEqual(warnings_of(source), ["W370"])


OFFSET = '''import "base:ptr"
fn load(i: usize) -> i32 {
    let a = [2]i32 { 4, 5 }
    unsafe {
        let p = ptr.of(ref a)
        let q = p
        return ptr.read(ptr.offset(q, i))
    }
}
fn main() { print(load(0)) }
'''

PAIR = '''import "base:c"
extern "C" fn values() -> MutPtr(i32);
fn join(a: mut []i32, b: []i32) {}
fn main() {
    unsafe {
        let p = values()
        let q = p
        join(mut c.mut_slice_from(p, 4), c.slice_from(q, 3))
    }
}
'''


CAST_PAIR = '''import "base:c"
fn combine(a: mut []i32, b: []u8) {}
fn main() {
    mut data = [4]i32 { 4, 5, 6, 7 }
    unsafe {
        let p = c.pointer_of(mut data)
        let q = c.offset(p, 1)
        let r = c.cast(q, u8)
        let z = c.offset(r, 4)
        combine(mut c.mut_slice_from(p, 2), c.slice_from(z, 8))
    }
}
'''


class UnsafeAdviceTests(unittest.TestCase):
    def cli(self, source, command, *args):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.crk"
            path.write_text(source)
            return subprocess.run([sys.executable, ROOT / "crank.py", command, path, *args],
                                  cwd=directory, text=True, capture_output=True, timeout=30)

    def test_cast_and_offset_use_original_byte_coordinates(self):
        for start, expected in ((4, []), (3, ["W379"])):
            with self.subTest(start=start):
                source = CAST_PAIR.replace("r, 4", f"r, {start}")
                self.assertEqual(warnings_of(source), expected)
                result = self.cli(source, "check", "--target", "native", "--strict-unsafe")
                self.assertEqual(result.returncode, int(bool(expected)), result.stderr)
                if expected:
                    self.assertIn("E379", result.stderr)
        self.assertEqual(warnings_of(CAST_PAIR.replace("z, 8", "z, 9")), ["W378", "W379"])
        distinct = CAST_PAIR.replace("unsafe {", "mut extra = [4]i32 { 0, 0, 0, 0 }\n    unsafe {")
        distinct = distinct.replace("let q = c.offset(p, 1)", "let q = c.pointer_of(mut extra)")
        self.assertEqual(warnings_of(distinct), [])

    def test_offset_chain_and_retyped_access(self):
        chain = OFFSET.replace("let q = p", "let q = ptr.offset(p, 1)")
        self.assertEqual(warnings_of(chain.replace("q, i", "q, 1")), ["W378"])
        larger = chain.replace("[2]i32 { 4, 5 }", "[3]i32 { 4, 5, 6 }")
        self.assertEqual(warnings_of(larger.replace("q, i", "q, 1")), [])
        for start, expected in ((8, []), (9, ["W378"])):
            source = CAST_PAIR.split("        combine(")[0]
            source += "        print(c.read(c.cast(z, i32)))\n    }\n}\n"
            self.assertEqual(warnings_of(source.replace("r, 4", f"r, {start}")), expected)

    def test_dynamic_and_known_offsets(self):
        for count, expected in (("i", ["W378"]), ("2", ["W378"]), ("0", []), ("1", [])):
            with self.subTest(count=count):
                self.assertEqual(warnings_of(OFFSET.replace("q, i", "q, " + count)), expected)
        self.assertEqual(warnings_of(PAIR.replace("let q = p", "let q = c.offset(p, 2)")),
                         ["W378", "W379"])

    def test_raw_arguments(self):
        self.assertEqual(warnings_of(PAIR), ["W379"])
        self.assertEqual(warnings_of(PAIR.replace("q, 3", "q, 0")), [])
        self.assertEqual(warnings_of(PAIR.replace("mut []", "[]").replace("mut c.mut_", "c.")), [])

    def test_diagnostics_and_strict_errors(self):
        for source, code in ((OFFSET, "378"), (PAIR, "379")):
            advisory = self.cli(source, "check", "--target", "native", "--json")
            self.assertEqual(advisory.returncode, 0, advisory.stdout)
            self.assertIn("W" + code, json.loads(advisory.stdout)["warnings"][0])
            strict = self.cli(source, "check", "--target", "native", "--strict-unsafe", "--json")
            self.assertEqual(strict.returncode, 1, strict.stdout)
            result = json.loads(strict.stdout)
            self.assertEqual(result["warnings"], [])
            self.assertEqual(result["issues"][0]["code"], "E" + code)
            self.assertTrue(result["issues"][0]["hint"])

    def test_cached_check_honors_strict_mode(self):
        for count, status in (("i", 1), ("1", 0)):
            with self.subTest(count=count):
                result = self.cli(OFFSET.replace("q, i", "q, " + count), "check",
                                  "--cache", "on", "--strict-unsafe")
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual("E378" in result.stderr, bool(status))

    def test_no_bypass_or_downgrade(self):
        for command in ("check", "run", "build", "test"):
            result = self.cli(OFFSET, command, "--strict-unsafe")
            self.assertEqual(result.returncode, 1)
            self.assertIn("error[E378]", result.stderr)
        for args in ((), ("--strict-unsafe",)):
            result = self.cli(PAIR.replace("q, 3", "p, 3"), "check", *args)
            self.assertEqual(result.returncode, 1)
            self.assertIn("error[E112]", result.stderr)
        result = self.cli("fn main() { unsafe { print(1) } }", "check", "--strict-unsafe")
        self.assertEqual(result.returncode, 0)
        self.assertIn("warning[W370]", result.stderr)


if __name__ == "__main__":
    unittest.main()
