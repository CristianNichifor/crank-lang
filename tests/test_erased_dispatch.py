"""Private G3 erased receiver experiment across all execution backends."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from tools.checks.borrowed_dispatch_probe import _erased_program
from tools.checks.fuzz_differential import execute_checked
from tools.profiling.wasm_instruction_profile import run_main


DECLARATIONS = """
import "core:io"
import "core:host" as core_host
trait Track {
    fn add(self: mut Self, delta: i32) -> i32
    fn read(self: ref Self) -> i32
    fn reset(self: mut Self)
}
type Counter { value: i32 }
type Ledger { samples: [2]i32, hits: u32 }
impl Track for Counter {
    fn add(self: mut Self, delta: i32) -> i32 {
        self.value += delta
        return self.value
    }
    fn read(self: ref Self) -> i32 { return self.value }
    fn reset(self: mut Self) { self.value = 0 }
}
impl Track for Ledger {
    fn add(self: mut Self, delta: i32) -> i32 {
        self.samples[1] += delta * 2
        self.hits += 1
        return self.samples[1]
    }
    fn read(self: ref Self) -> i32 { return self.samples[0] + self.samples[1] }
    fn reset(self: mut Self) { self = Ledger { samples: [2]i32 { 0, 0 }, hits: 0 } }
}
"""

DRIVER = """
fn main(host: core_host.Host) {
    mut data = [1]u8 { 0 }
    let n = io.read(host.stdin, mut data) catch 0
    if n == 0 { return }
    mut x = StorageCounter { value: Counter { value: 3 } }
    mut y = StorageLedger { value: Ledger { samples: [2]i32 { 7, 9 }, hits: 0 } }
    for i in 0..4 {
        if i % 2 == (data[0] as usize) % 2 { print(dispatchCounter0(mut x, i as i32)) }
        else { print(dispatchLedger0(mut y, i as i32)) }
    }
    print(dispatchCounter1(ref x), dispatchLedger1(ref y), y.value.hits)
    dispatchCounter2(mut x)
    dispatchLedger2(mut y)
    print(x.value.value, y.value.samples[0], y.value.samples[1], y.value.hits)
    print(live_allocations())
}
"""


def program(driver):
    return _erased_program(DECLARATIONS, driver, "Track", "Counter", "Ledger")


class ErasedDispatchTests(unittest.TestCase):
    def test_helpers_cannot_escape_or_be_invoked_directly(self):
        for name in ("route0", "thunkCounter0", "thunkLedger2"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "private dispatch"):
                program("fn main() { let f = " + name + " }")

    def test_checked_loans(self):
        for args, code in (("ref x", "E111"), ("mut y", "E103")):
            with self.subTest(args=args), self.assertRaises(Fault) as caught:
                program(DRIVER.replace("dispatchCounter0(mut x,", f"dispatchCounter0({args},"))
            self.assertEqual(caught.exception.diagnostic.code, code)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_one_address_per_receiver(self):
        for release in (False, True):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as work:
                ir = program(DRIVER)
                for i, args in enumerate((["i32"], [], [])):
                    for name in ("Counter", "Ledger"):
                        params = ir.functions[f"thunk{name}{i}"].attrs["params"]
                        self.assertEqual([p.attrs["type"].name for p in params], ["EnvPtr", *args])
                cases = {
                    b"0": b"3\n11\n5\n17\n5 24 2\n0 0 0 0\n0\n",
                    b"1": b"9\n4\n13\n7\n7 20 2\n0 0 0 0\n0\n",
                }
                for index, (data, output) in enumerate(cases.items()):
                    results = execute_checked(ir, Path(work), release, stdin=data, reuse_build=index > 0)
                    profile = run_main((Path(work) / "direct/module.wasm").read_bytes(), data)
                    self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                    for backend, result in results.items():
                        self.assertEqual(result, {"status": "exit:0", "output": output}, backend)
                    self.assertEqual(profile["stdout"], output)
                    # Direct calls are recorded separately by callee. Each
                    # slot has one common indirect site for both layouts.
                    indirect = sorted(f["classes"]["call"] - sum(f["callees"].values())
                                      for f in profile["functions"].values())
                    self.assertEqual([n for n in indirect if n], [2, 2, 4])
