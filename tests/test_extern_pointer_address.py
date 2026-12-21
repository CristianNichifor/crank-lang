"""base:ptr addresses in a program that also declares scalar extern "C" functions."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import COFF, host_target

ROOT = Path(__file__).resolve().parents[1]
BODY = '''import "base:ptr"
type Cell { value: u64 }
fn aligned(items: []Cell) -> bool {
    for i in 0..items.len {
        mut at: usize = 1
        unsafe { at = ptr.address(ptr.of(ref items[i].value)) }
        if at % 8 != 0 { return false }
    }
    return true
}
fn probe() -> i32 { let x = [2]Cell { repeat Cell { value: 1 } } if aligned(x) { return 1 } return 0 }
'''
PLAIN = BODY + 'fn main() { print(probe()) }\n'
# The C layer is native only; its scalar imports and callbacks never see a pointer.
EXTERN = 'extern "C" fn abs(x: i32) -> i32;\n' + BODY + '''export extern "C" fn callback(x: i32) -> i32 { return x }
fn main() { unsafe { print(probe() + abs(0)) } }
'''


MOVES = '''import "base:ptr"
fn main() {
    mut a = [4]u64 {1, 2, 3, 4}
    unsafe {
        let p = ptr.of_mut(mut a[0])
        ptr.write(p, 9 as u64)
        let q = ptr.of_mut(mut a[2])
        ptr.write(q, 7 as u64)
        print(ptr.read(p), ptr.read(q), ptr.address(q) != ptr.address(p), ptr.equal(p, q))
    }
}
'''


def run(*command, check=True):
    return subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=300, check=check)


def build(source, folder, *options):
    folder.mkdir(parents=True)
    (folder / "main.crk").write_text(source)
    run(sys.executable, ROOT / "crank", "build", *options, "-o", folder / "out", folder / "main.crk")
    return folder / "out"


def build_with_libc(source, folder):
    if host_target() != COFF:
        return build(source, folder, "--target", "native", "--link-library", "c")
    # Windows provides these C imports in the default CRT, without a libc.so.
    output = build(source, folder, "--target", "native", "--emit", "c")
    run("clang", "-std=c11", output / "module.c", *COFF.link_options(), "-o", output / COFF.program_name)
    return output


class ExternPointerAddressTests(unittest.TestCase):
    def test_four_backends_agree_without_extern(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "plain.crk").write_text(PLAIN)
            interpreter = run(sys.executable, ROOT / "crank", "run", root / "plain.crk").stdout.splitlines()
            self.assertIn("1", interpreter)
            native = build(PLAIN, root / "native", "--target", "native")
            self.assertEqual(run(native / host_target().program_name).stdout.splitlines(), [line for line in interpreter if "interpreter steps" not in line])
            for backend in ("clang", "direct"):
                wasm = build(PLAIN, root / backend, "--target", "wasm", "--wasm-backend", backend)
                done = run("node", ROOT / "runtime/js/wasm-call.mjs", wasm, "__run")
                self.assertEqual(done.stdout.splitlines(), ["1"], backend)

    def test_native_build_with_scalar_extern_functions_reads_the_address(self):
        with tempfile.TemporaryDirectory() as folder:
            native = build_with_libc(EXTERN, Path(folder) / "native")
            self.assertEqual(run(native / host_target().program_name).stdout.splitlines(), ["1"])

    def test_native_build_with_pointer_extern_functions_reads_the_address(self):
        source = 'extern "C" fn strlen(s: Ptr(u8)) -> usize;\n' + MOVES
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "plain.crk").write_text(MOVES)
            expected = [line for line in run(sys.executable, ROOT / "crank", "run", root / "plain.crk").stdout.splitlines()
                        if "interpreter steps" not in line]
            self.assertEqual(expected, ["9 7 true false"])
            native = build_with_libc(source, root / "native")
            self.assertEqual(run(native / host_target().program_name).stdout.splitlines(), expected)


if __name__ == "__main__":
    unittest.main()
