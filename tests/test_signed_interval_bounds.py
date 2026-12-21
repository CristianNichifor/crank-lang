"""Fixed-array checks can use a dominating interval for a signed local."""
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.tooling.bounds_report import _sites
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[1]
FULL_GUARD = "if i < 0 or i >= 4 { return -1 }"


def program(guard=FULL_GUARD, index="i as usize", after="", *, mutable=False):
    binding = "mut" if mutable else "let"
    return f'''
export extern "C" fn probe(input: i32, other: i32) -> i32 {{
    let values = [4]i32 {{ 11, 12, 13, 14 }}
    {binding} i = input
    {guard}
    {after}
    return values[{index}]
}}
'''


class SignedIntervalBoundsTests(unittest.TestCase):
    def assert_check(self, text, retained):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.crk"
            path.write_text(text)
            ir = checked(path)
        self.assertEqual(_sites(CBackend(ir))[2], int(retained))
        direct = DirectWasmBackend(ir, inline_calls=False)
        direct.trap_reports = True
        binary, _ = direct.generate()
        self.assertEqual(b"R004" in binary, retained)

    def test_exact_signed_endpoints_elide_fixed_array_check(self):
        for guard in (FULL_GUARD, "if 0 > i { return -1 } if 3 < i { return -1 }"):
            with self.subTest(guard=guard):
                self.assert_check(program(guard), False)

    def test_near_misses_keep_the_check(self):
        cases = {
            "missing lower": program("if i >= 4 { return -1 }"),
            "weak upper": program("if i < 0 or i > 4 { return -1 }"),
            "different name": program(index="other as usize"),
            "updated name": program(after="i = other", mutable=True),
            "lent name": (program(after="replace(mut i, other)", mutable=True)
                          + "\nfn replace(value: mut i32, next: i32) { value = next }\n"),
            "potential signed overflow": program(index="(i + 2147483647) as usize"),
            "only one disjunct required": program("if !(i >= 0 or i < 4) { return -1 }"),
        }
        for label, source in cases.items():
            with self.subTest(label=label):
                self.assert_check(source, True)

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("clang", "wasm-ld", "node")),
                         "needs Clang, wasm-ld and Node")
    def test_values_and_trap_order_match_on_all_backends(self):
        cases = [
            program().replace('export extern "C" fn probe', "fn safe"),
            program("if i >= 4 { return -1 }").replace('export extern "C" fn probe', "fn missing_lower"),
            program("if i < 0 or i > 4 { return -1 }").replace('export extern "C" fn probe', "fn weak_upper"),
            program(after="i = other", mutable=True).replace('export extern "C" fn probe', "fn updated"),
            program(index="(i + 2147483647) as usize").replace('export extern "C" fn probe', "fn overflow"),
        ]
        tests = '''
test "signed guard edges" {
    assert_equal(safe(-1, 0), -1)
    assert_equal(safe(0, 0), 11)
    assert_equal(safe(3, 0), 14)
    assert_equal(safe(4, 0), -1)
}

test "negative cast traps first" traps integer_overflow {
    print(missing_lower(-1, 0))
}

test "inclusive upper endpoint traps" traps index_out_of_bounds {
    print(weak_upper(4, 0))
}

test "a later write invalidates prior endpoints" traps index_out_of_bounds {
    print(updated(1, 4))
}

test "signed arithmetic traps before indexing" traps integer_overflow {
    print(overflow(1, 0))
}
'''
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.crk"
            path.write_text("".join(cases) + tests)
            run = subprocess.run([sys.executable, ROOT / "crank", "test", path, "--backend", "all"],
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
