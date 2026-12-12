"""Fuzz the affine `where` prover at the values where its decision flips.

Each case is a comptime callee with affine where-clauses, called once with a
concrete argument and once from a generic caller whose own where-clauses bound
its parameter to a small window. A brute-force evaluator decides each case over
every admitted value. With one comptime parameter the interval prover is exact,
so the compiler must accept exactly the valid cases: an accept of an invalid
case is unsound, a reject of a valid case is a lost proof.
"""
from pathlib import Path
import random
import tempfile
import unittest

from crank_lang.semantics.affine import MAX_VALUE
from crank_lang.frontend.modules import compile_path

SEEDS = range(400)
OPS = {"<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b,
       ">": lambda a, b: a > b, "==": lambda a, b: a == b}


def term(coefficient, name):
    return name if coefficient == 1 else f"{coefficient} * {name}"


class Clause:
    """coefficient * name + offset OP bound, or bound - coefficient * name OP offset when negated."""

    def __init__(self, rng, name, pivot):
        self.coefficient = rng.choice((1, 1, 2, 3, 5))
        self.negated = rng.random() < 0.25
        self.op = rng.choice(("<=", ">=", "<", ">", "<=", ">=", "=="))
        self.offset = rng.randint(0, 9)
        # Place the boundary at the pivot, plus or minus the rounding a non-unit coefficient adds.
        self.bound = self.coefficient * pivot + self.offset + rng.choice((-1, 0, 0, 1))
        self.name = name

    def holds(self, value):
        left = self.coefficient * value + self.offset
        if self.negated:
            # bound - c*x OP offset  <=>  c*x + offset (mirrored OP) bound
            return OPS[self.op](self.bound - self.coefficient * value, self.offset)
        return OPS[self.op](left, self.bound)

    def source(self):
        if self.negated:
            return f"{self.bound} - {term(self.coefficient, self.name)} {self.op} {self.offset}"
        return f"{term(self.coefficient, self.name)} + {self.offset} {self.op} {self.bound}"


def generate(seed):
    rng = random.Random(seed)
    # Boundaries near zero, mid-range, and the comptime maximum.
    pivot = rng.choice((rng.randint(0, 12), rng.randint(100, 1000), MAX_VALUE - rng.randint(0, 12)))
    callee = [Clause(rng, "K", pivot) for _ in range(rng.randint(1, 3))]
    scale, shift = rng.choice((1, 1, 1, 2, 3)), rng.randint(-4, 4)
    # The caller's window: N in [low, high], stated with a possibly non-unit coefficient.
    centre = max(0, (pivot - shift) // scale)
    low = max(0, centre - rng.randint(0, 6))
    high = low + rng.choice((0, 0, 1, 2, 5, 12))
    lower_c, upper_c = rng.choice((1, 1, 2, 3)), rng.choice((1, 1, 2, 3))
    lower_slack, upper_slack = rng.randint(0, lower_c - 1), rng.randint(0, upper_c - 1)
    caller = [f"{term(lower_c, 'N')} >= {lower_c * low - lower_slack}",
              f"{term(upper_c, 'N')} <= {upper_c * high + upper_slack}"]
    admitted = [n for n in range(max(0, low - 2), high + 3)
                if lower_c * n >= lower_c * low - lower_slack and upper_c * n <= upper_c * high + upper_slack
                and n <= MAX_VALUE]
    argument = term(scale, "N") + (f" + {shift}" if shift > 0 else f" - {-shift}" if shift < 0 else "")
    concrete = max(0, pivot + rng.choice((-1, 0, 0, 1)))
    head = f"fn f(comptime K: usize) -> usize where {', '.join(c.source() for c in callee)} {{ return K }}\n"
    generic = head + (f"fn g(comptime N: usize) -> usize where {', '.join(caller)} {{ return f({argument}) }}\n"
                      "fn main() {}\n")
    direct = head + f"fn main() {{ print(f({concrete})) }}\n"

    def valid(k):
        return 0 <= k <= MAX_VALUE and all(c.holds(k) for c in callee)

    return [("concrete", direct, valid(concrete)),
            ("generic", generic, all(valid(scale * n + shift) for n in admitted) if admitted else None)]


def accepted(source):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp, "case.crk")
        path.write_text(source)
        diagnostics = compile_path(path)[2]
    return not diagnostics, [d.code for d in diagnostics]


class AffineWhereFuzzTests(unittest.TestCase):
    def test_clause_evaluator_matches_its_source(self):
        clause = Clause(random.Random(0), "K", 5)
        clause.coefficient, clause.offset, clause.bound, clause.op = 2, 1, 11, "<="
        self.assertEqual([clause.holds(k) for k in (4, 5, 6)], [True, True, False])
        clause.negated = True  # 11 - 2*K <= 1  <=>  K >= 5
        self.assertEqual([clause.holds(k) for k in (4, 5, 6)], [False, True, True])

    def test_prover_decides_exactly_at_boundaries(self):
        decided = {True: 0, False: 0}
        for seed in SEEDS:
            for kind, source, expected in generate(seed):
                if expected is None:
                    continue  # the caller's window is empty, so any decision is sound
                with self.subTest(seed=seed, kind=kind):
                    ok, codes = accepted(source)
                    self.assertEqual(ok, expected, f"{codes}\n{source}")
                    if not ok:
                        self.assertTrue(set(codes) <= {"E181", "E182"}, f"{codes}\n{source}")
                    decided[expected] += 1
        # Both sides of the boundary must be exercised, or the campaign proves nothing.
        self.assertGreater(decided[True], 40)
        self.assertGreater(decided[False], 40)


if __name__ == "__main__":
    unittest.main()
