"""Temporaries that only hand a value on go, and every result, trap and store stays."""
import json
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.direct_wasm.wasm_temps import join_temporaries, narrow_extended_locals
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import OP, Module, call, const, local_get, local_set, local_tee, uleb
from tools.checks import fuzz_differential as fuzz

NODE = shutil.which("node")
BLOCK, LOOP, IF, ELSE, END, TRAP = b"\x02\x40", b"\x03\x40", b"\x04\x40", b"\x05", b"\x0b", b"\x00"
RETURN, DROP = b"\x0f", b"\x1a"
GUARD = IF + TRAP + END
ADD, BELOW, WRAP, WIDEN = OP["i32.add"], OP["i32.lt_u"], OP["i32.wrap_i64"], OP["i64.extend_i32_u"]

# A read of local 4 that no write of its own line precedes.
ELSEWHERE = BLOCK + b"\x20\x04" + DROP + END


def i32(value):
    return const(value, "i32")


def i64(value):
    return const(value, "i64")


def br_if(depth):
    return b"\x0d" + uleb(depth)


def checked_sum(second, term=3, right=4, total=5):
    """The code of a checked sum of the value on the stack and second."""
    return (second + local_set(right) + local_tee(term) + local_get(right) + ADD + local_tee(total)
            + local_get(term) + BELOW)


class JoinTests(unittest.TestCase):
    def same(self, code):
        self.assertEqual(join_temporaries(code), code)

    def test_a_value_is_written_to_the_local_it_ends_in(self):
        self.assertEqual(join_temporaries(call(1) + local_set(3) + local_get(3) + call(2) + local_get(3) + local_set(4)),
                         call(1) + local_set(4) + local_get(4) + call(2))
        # The copy left its value on the stack too.
        self.assertEqual(join_temporaries(call(1) + local_set(3) + call(2) + local_get(3) + local_tee(4) + call(3)),
                         call(1) + local_set(4) + call(2) + local_get(4) + call(3))

    def test_a_use_of_the_target_in_between_keeps_the_temporary(self):
        for between in (local_get(4) + call(2), call(2) + local_set(4), call(2) + local_tee(4) + call(3)):
            self.same(call(1) + local_set(3) + between + local_get(3) + local_set(4) + ELSEWHERE)

    def test_a_temporary_read_behind_the_copy_reads_its_source(self):
        code = local_get(0) + local_set(3) + call(1) + local_get(3) + call(2)
        self.assertEqual(join_temporaries(code), call(1) + local_get(0) + call(2))
        self.same(local_get(0) + local_set(3) + call(1) + local_set(0) + local_get(3) + call(2))

    def test_a_source_that_a_copy_still_reads_is_no_target(self):
        code = local_get(0) + local_set(3) + call(1) + local_set(4) + local_get(3) + call(2) + local_get(4) + local_set(0)
        self.assertEqual(join_temporaries(code + LOOP + local_get(0) + call(2) + END),
                         call(1) + local_set(4) + local_get(0) + call(2) + local_get(4) + local_set(0)
                         + LOOP + local_get(0) + call(2) + END)

    def test_a_value_read_on_another_path_keeps_its_local(self):
        copy = call(1) + local_set(3) + local_get(3) + local_set(4)
        for edge in (BLOCK + local_get(0) + br_if(0) + copy + END, local_get(0) + IF + copy + END,
                     local_get(0) + IF + copy + ELSE + END, LOOP + local_get(3) + call(2) + copy + br_if(0) + END):
            self.same(edge + local_get(3) + call(2) + ELSEWHERE)
        # A trap guard has no other path.
        self.assertEqual(join_temporaries(call(1) + local_set(3) + local_get(0) + GUARD + local_get(3) + local_set(4)),
                         call(1) + local_set(4) + local_get(0) + GUARD)

    def test_a_checked_sum_tests_the_operand_at_hand(self):
        self.assertEqual(join_temporaries(local_get(0) + local_get(1) + ADD + checked_sum(call(1)) + GUARD + local_get(5) + call(2)),
                         local_get(0) + local_get(1) + ADD + call(1) + local_tee(4) + ADD + local_tee(5) + local_get(4)
                         + BELOW + GUARD + local_get(5) + call(2))
        # A sum that nothing reads needs no local, and a constant is read again instead of a copy.
        step = local_tee(3) + i32(1) + ADD + local_tee(5) + local_get(3) + BELOW
        self.assertEqual(join_temporaries(call(1) + step), call(1) + i32(1) + ADD + i32(1) + BELOW)
        # The first operand is read again.
        self.same(call(1) + step + GUARD + local_get(5) + call(2) + local_get(3) + call(2) + local_get(3) + call(2))

    def test_undecodable_code_is_unchanged(self):
        self.same(call(1) + local_set(3) + b"\xfd\x0c" + bytes(16) + DROP + local_get(3) + local_set(4))


class HighHalfTests(unittest.TestCase):
    KEEP = local_get(2) + i64(-1 << 32) + OP["i64.and"] + OP["i64.or"]

    def test_a_merge_with_an_unread_upper_half_goes(self):
        code = call(1) + WIDEN + self.KEEP + local_set(2) + local_get(2) + WRAP + call(2)
        self.assertEqual(narrow_extended_locals(code, 2, ("i64",)),
                         (call(1) + local_set(3) + local_get(3) + call(2), ("i64", "i32")))

    def test_whole_word_read_keeps_i64_but_only_merges_a_possible_nonzero_upper_half(self):
        reads = local_get(2) + WRAP + call(2) + local_get(2) + call(3)
        code = call(1) + WIDEN + self.KEEP + local_set(2) + reads
        self.assertEqual(narrow_extended_locals(code, 2, ("i64",)),
                         (call(1) + WIDEN + local_set(2) + reads, ("i64",)))
        nonzero = i64(1 << 32) + local_set(2) + code
        self.assertEqual(narrow_extended_locals(nonzero, 2, ("i64",)), (nonzero, ("i64",)))
        other = code.replace(i64(-1 << 32), i64(-1 << 31))
        self.assertEqual(narrow_extended_locals(other, 2, ("i64",)), (other, ("i64",)))


class _Moves:
    """One random function that hands values from local to local: copies, checked sums with their
    temporaries, merges of upper halves and tests against constants, in arms, loops and
    early exits. Every branch back to a loop costs fuel.

    A wrong value of any local shows in the result. Locals 0 to 5 are i32, 6 to 9 are i64, where 9 only
    ever holds a widened value that is read wrapped, 10 is the fuel of the loops, and 11 to 14 are
    temporaries: every straight line writes them before it reads them."""

    def __init__(self, seed):
        self.random, self.held = random.Random(seed), []
        self.code = i32(9) + local_set(10) + self.statements(6, 0) + LOOP + BLOCK + self.statements(6, 1) + END + self.spend() + br_if(0) + END
        self.code += self.result()

    def spend(self):
        return local_get(10) + local_get(10) + i32(0) + OP["i32.ne"] + OP["i32.sub"] + local_tee(10)

    def result(self):
        code = i64(7)
        for local in range(10):
            code += i64(0x100000001b3) + OP["i64.mul"] + local_get(local) + EXTRA.get(local, WIDEN) + OP["i64.xor"]
        return code

    def narrow(self):
        """A local that code outside the line may read, or in line() a temporary with a value."""
        return self.random.choice(self.held) if self.held and self.random.random() < .75 else self.random.randrange(6)

    def line(self):
        """Values handed on between temporaries, and in the end to the other locals."""
        r, code = self.random, b""
        for _ in range(r.randint(4, 14)):
            fresh, roll = r.randrange(11, 15), r.randrange(10)
            if roll < 4: code += local_get(self.narrow()) + local_set(fresh)
            elif roll < 6: code += self.value() + local_set(fresh)
            elif roll < 7: code += self.value() + local_tee(fresh) + local_set(r.randrange(6))
            elif roll < 8 and self.held: code += self.sum() + (GUARD if r.random() < .5 else local_set(r.randrange(6)))
            else: code += self.value() + local_set(r.randrange(6))
            if roll < 7 and fresh not in self.held: self.held.append(fresh)
        self.held = []
        return code

    def wide(self):
        return self.random.randrange(6, 9)

    def value(self):
        r = self.random
        return r.choice((lambda: local_get(self.narrow()), lambda: local_get(self.narrow()),
                         lambda: i32(r.choice((0, 1, 1, -1, 8, 1 << 30, -1 << 31))),
                         lambda: local_get(self.narrow()) + i32(1) + OP["i32.mul"],
                         lambda: local_get(self.random.randrange(6, 10)) + WRAP,
                         lambda: self.value() + self.value() + ADD,
                         lambda: self.value() + local_tee(self.narrow())))()

    def test(self):
        r, kind = self.random, self.random.randrange(4)
        if kind == 0:
            relation = r.choice(("i64.ne", "i64.lt_u", "i64.gt_u", "i64.le_u", "i64.ge_u", "i64.lt_s", "i64.eq"))
            return self.value() + WIDEN + i64(r.choice((0, 1, 8, (1 << 31) - 1, 1 << 31, 1 << 32, -1))) + OP[relation]
        if kind == 1:
            return self.sum()
        return self.value() + self.value() + OP[r.choice(("i32.lt_u", "i32.eq", "i32.ge_s"))]

    def sum(self):
        term, right, total = (self.narrow() for _ in range(3))
        shape = self.random.randrange(4)
        if shape == 0:
            return self.value() + checked_sum(self.value(), term, right, total)
        second = i32(self.random.choice((1, 1, 8, 1000, -1))) if shape == 1 else local_get(right)
        first = local_get(term) if self.random.random() < .5 else self.value() + local_tee(term)
        return first + second + ADD + local_tee(total) + local_get(term) + BELOW

    def statements(self, count, depth):
        return b"".join(self.statement(depth) for _ in range(self.random.randint(2, count)))

    def statement(self, depth):
        r, roll = self.random, self.random.randrange(130)
        if roll >= 100: return self.line()
        if roll < 25: return local_get(self.narrow()) + local_set(self.narrow())
        if roll < 40: return self.value() + local_set(self.narrow())
        if roll < 45: return self.value() + local_tee(self.narrow()) + local_get(self.narrow()) + ADD + local_set(self.narrow())
        if roll < 50: return local_get(self.wide()) + local_set(self.wide())
        if roll < 58:
            word = r.randrange(6, 10)
            merge = local_get(word) + i64(-1 << 32) + OP["i64.and"] + OP["i64.or"] if r.random() < .6 else b""
            return self.value() + WIDEN + merge + local_set(word)
        if roll < 63: return self.sum() + GUARD
        if roll < 70: return self.sum() + local_set(self.narrow())
        if roll < 73: return i32(64) + self.value() + OP["i32.store"] + uleb(2) + uleb(4 * r.randrange(4))
        if roll < 76: return self.test() + (br_if(0) if depth else IF + self.result() + RETURN + END)
        if roll < 78: return self.test() + IF + self.result() + RETURN + END
        if depth > 3: return self.test() + local_set(self.narrow())
        body = self.statements(4, depth + 1)
        if roll < 84: return BLOCK + body + self.test() + br_if(0) + self.statements(3, depth + 1) + END
        if roll < 95:
            return self.test() + IF + body + (ELSE + self.statements(4, depth + 1) if r.random() < .5 else b"") + END
        return LOOP + BLOCK + body + END + self.spend() + self.test() + OP["i32.and"] + br_if(0) + END


EXTRA = {6: b"", 7: b"", 8: b"", 9: WRAP + WIDEN}
PARAMS, LOCALS = ("i32", "i32", "i32"), ("i32",) * 3 + ("i64",) * 4 + ("i32",) * 5
RUN = """
const { exports } = new WebAssembly.Instance(new WebAssembly.Module(require('fs').readFileSync(process.argv[1])));
const memory = new Uint8Array(exports.memory.buffer), names = Object.keys(exports).filter(name => name[0] === 'a');
const values = [0, 1, -1, 8, 1 << 30, -(2 ** 31), 2 ** 31 - 1], report = { traps: 0, returns: 0, wrong: [] };
const run = (f, input) => {
  memory.fill(0, 0, 128);
  let result;
  try { result = String(f(...input)); } catch (error) { result = 'trap: ' + error.message; }
  return result + ' ' + Buffer.from(memory.subarray(0, 128)).toString('hex');
};
for (const name of names) for (let round = 0; round < 12; round++) {
  const input = [values[round % 7], values[(round * 3 + 1) % 7], values[(round * 5 + 2) % 7]];
  const plain = run(exports[name], input);
  report[plain.startsWith('trap') ? 'traps' : 'returns']++;
  for (const other of 'bcde') if (run(exports[other + name.slice(1)], input) !== plain) report.wrong.push([other + name.slice(1), input]);
}
console.log(JSON.stringify(report));
"""


def versions(code):
    """The plain code and what each rewrite, and all of them in the order of the backend, make of it."""
    def tidied(code, locals_=LOCALS):
        return tidy(code, len(PARAMS), 1, tuple(locals_), lambda index: (0, 0))
    narrowed = narrow_extended_locals(code, len(PARAMS), LOCALS)
    return ((code, LOCALS), (join_temporaries(code), LOCALS), narrowed, tidied(code),
            tidied(join_temporaries(narrowed[0]), narrowed[1]))


def compare(seeds):
    """(what Node reports, how many functions each rewrite changed)."""
    module, changed = Module(), [0] * 4
    module.declare_memory(1, export="memory")
    for seed in seeds:
        built = versions(_Moves(seed).code)
        for number, (code, locals_) in enumerate(built):
            if number: changed[number - 1] += code != built[0][0]
            index = module.declare_function(PARAMS, "i64", export=f"{'abcde'[number]}{seed}")
            module.define_function(index, locals_, code)
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp, "module.wasm")
        path.write_bytes(module.encode())
        done = subprocess.run([NODE, "-e", RUN, str(path)], capture_output=True, text=True, encoding="utf-8",
                              timeout=300)
    if done.returncode: raise AssertionError(done.stderr)
    return json.loads(done.stdout), changed


@unittest.skipUnless(NODE, "Node is not installed")
class RandomProgramTests(unittest.TestCase):
    def test_random_functions_keep_results_traps_and_memory(self):
        report, changed = compare(range(1000))
        self.assertEqual(report["wrong"][:5], [])
        self.assertGreater(min(changed), 200, changed)
        self.assertGreater(report["traps"], 500)
        self.assertGreater(report["returns"], 2000)

    @unittest.skipUnless(shutil.which("clang"), "Clang is not installed")
    def test_random_programs_print_the_same_on_every_backend(self):
        """The longer run is `tools/checks/fuzz_differential.py --profile locals --seeds 0:300 --jobs 3`."""
        for seed in range(6):
            with self.subTest(seed=seed):
                self.assertEqual(fuzz.check_seed(seed, profile="locals")["outcome"], "agreed")


if __name__ == "__main__":
    unittest.main()
