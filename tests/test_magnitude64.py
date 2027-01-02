"""Private native 64-bit slice reduction and independent audit."""
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from crank_lang.backends.c import sum_audit
from crank_lang.backends.c.backend import CBackend
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import verification
from tools.checks.conformance import checked


GUARD = "#if defined(__SIZEOF_INT128__) && !defined(__wasm__)"


def program(body="sum += x", types=("i64", "u64")):
    with TemporaryDirectory() as work:
        path = Path(work, "main.crk")
        path.write_text("".join(f"""
fn reduce{ty}(xs: []{ty}, seed: {ty}) -> {ty} {{
    mut sum = seed
    for x in xs {{ {body} }}
    return sum
}}

export extern "C" fn probe{ty}(seed: {ty}, a: {ty}, b: {ty}) -> {ty} {{
    let values = [16]{ty} {{ a, b, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0 }}
    return reduce{ty}(values, seed)
}}
""" for ty in types))
        return checked(path)


def emit(ir, **options):
    return CBackend(ir, profile="freestanding", **options).generate()[0]


class Magnitude64Tests(TestCase):
    def test_private_guard_and_checked_replay(self):
        ir = program()
        plain = emit(ir)
        self.assertNotIn(GUARD, plain)
        self.assertEqual(plain, emit(ir, experimental_magnitude64=False))
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            emit(ir, experimental_magnitude64=1)
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            emit(ir, experimental_magnitude64=True, _function_emission_reuse=object())
        with verification("native"):
            code = emit(ir, experimental_magnitude64=True)
        self.assertEqual(code, emit(ir, experimental_magnitude64=True))
        self.assertEqual(code.count(GUARD), 2)
        for block in code.split(GUARD)[1:]:
            first, replay = block.split("#endif", 1)
            self.assertRegex(first, r">= 16 && u_v_\d+ <= 2147483648ULL")
            self.assertIn("unsigned __int128 u_size_", first)
            self.assertIn("if (!u_summed_", first)
            self.assertRegex(replay, r"for \(uni_u64 u_index_\d+=0;")
            if "__int128 u_part_" in first:
                self.assertEqual(first.count("-(__int128)"), 2)
                self.assertIn("<= 9223372036854775807ULL", first)
                self.assertIn("uni_checked_i64_add(", replay)
            else:
                self.assertIn("<= 18446744073709551615ULL", first)
                self.assertIn("uni_checked_u64_add(", replay)
        self.assertNotIn(GUARD, emit(program("sum += x sum += 1"), experimental_magnitude64=True))

    def test_narrow_and_pointer_sized_sums_keep_checked_loops(self):
        ir = program(types=("usize", "u16", "i16"))
        with verification("native"):
            self.assertEqual(emit(ir), emit(ir, experimental_magnitude64=True))
            self.assertNotIn("u_summed_", emit(ir))
            with patch.dict(CBackend.MAGNITUDE_BITS, usize=64):
                with self.assertRaisesRegex(IRInvariantError, "invalid magnitude reduction"):
                    emit(ir, experimental_magnitude64=True)

    def test_audit_rejects_wrong_target_width_or_guard(self):
        ir = program()
        original = sum_audit.magnitude

        def forged(function, loop, decision, allow64, unsigned, integer, maximum):
            original(function, loop, *change(decision, allow64, unsigned, integer, maximum))

        for change in (
                lambda d, a, u, i, m: (("other", d[1]), a, u, i, m),
                lambda d, a, u, i, m: (d, False, u, i, m),
                lambda d, a, u, i, m: (d, a, "uni_u64", "uni_i64", m),
                lambda d, a, u, i, m: (d, a, u, i, m + 1)):
            with self.subTest(change=change), verification("native"), patch.object(sum_audit, "magnitude", forged):
                with self.assertRaisesRegex(IRInvariantError, "slice sum validation"):
                    emit(ir, experimental_magnitude64=True)

    @skipUnless(shutil.which("clang"), "Clang unavailable")
    def test_minimum_seed_and_intermediate_overflow_before_cancellation(self):
        # Give the freestanding trap a distinct exit status to avoid core files.
        source = """extern void exit(int);
#define __builtin_trap() exit(42)
""" + emit(program(), experimental_magnitude64=True) + """
int main(int argc, char **argv) {
    const int64_t hi = 9223372036854775807LL, lo = -hi - 1;
    const uint64_t top = 18446744073709551615ULL;
    switch (argv[1][0]) {
        case 'p': return probei64(hi, 1, -1) != hi;
        case 'n': return probei64(lo, -1, 1) != lo;
        case 'u': return probeu64(top, 1, 0) != 0;
    }
    return probei64(0, lo, hi) != -1 || probei64(lo, 1, -1) != lo ||
           probei64(hi, -1, 1) != hi || probei64(-10, 4, 5) != -1 ||
           probeu64(top - 3, 1, 2) != top;
}
"""
        with TemporaryDirectory() as work:
            exe = Path(work, "test.exe")
            for flags in ([], ["-U__SIZEOF_INT128__"]):
                subprocess.run(["clang", "-O3", "-std=c11", *flags, "-x", "c", "-", "-o", exe],
                               input=source, text=True, timeout=30, check=True)
                for case, status in (("ok", 0), ("p", 42), ("n", 42), ("u", 42)):
                    with self.subTest(flags=flags, case=case):
                        self.assertEqual(subprocess.run([exe, case], timeout=10).returncode, status)
