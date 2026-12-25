"""The affine fast paths decide exactly what the plain normalization decides.

The reference below is the unoptimized procedure over plain tuples: a dict and a
sort for every combination, a fresh interval for every known name in a proof.
Random forms, including ones no parse produces (unsorted, repeated or zero
terms, a mutable symbol set), must give the same form, symbols, proof and
diagnostic through `crank_lang.semantics.affine`.
"""
import dataclasses
import random
import unittest
from types import SimpleNamespace
from unittest import mock

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics import affine
from crank_lang.semantics.affine import Affine, MAX_NODES, MAX_TERMS, MAX_VALUE

LIMIT = "Compile-time expression exceeds the term or coefficient limit"
NAMES = ("A", "B", "C", "N", "ns.K")


class Rejected(Exception):
    pass


def ref_form(constant=0, terms=(), symbols=frozenset()):
    return constant, tuple(terms), symbols | frozenset(n for n, _ in terms)


def ref_combine(left, right, scale=1):
    terms = dict(left[1])
    for name, value in right[1]:
        terms[name] = terms.get(name, 0) + scale * value
    result = ref_form(left[0] + scale * right[0], sorted((n, c) for n, c in terms.items() if c), left[2] | right[2])
    if len(result[1]) > MAX_TERMS or any(abs(x).bit_length() > 63 for x in [result[0], *(c for _, c in result[1])]):
        raise Rejected(LIMIT)
    return result


def ref_multiply(form, value):
    return ref_combine(ref_form(), form, value)


def ref_substitute(form, mapping):
    result = ref_form(form[0])
    for name, coefficient in form[1]:
        value = mapping.get(name, ref_form(0, ((name, 1),)))
        if type(value) is int:
            value = ref_form(value)
        if not isinstance(value, tuple):
            raise Rejected("Expected an integer compile-time argument")
        result = ref_combine(result, value, coefficient)
    return result


def ref_expression(node, names=None):
    count = 0

    def visit(n):
        nonlocal count
        count += 1
        if count > MAX_NODES:
            raise Rejected("Compile-time expression exceeds 128 nodes")
        if n.kind == "literal" and type(n.value) is int:
            return ref_combine(ref_form(), ref_form(n.value))
        if n.kind == "name" and (names is None or n.value in names):
            return ref_form(0, ((n.value, 1),))
        if n.kind == "member" and names is None and n.children[0].kind == "name":
            return ref_form(0, ((f"{n.children[0].value}.{n.value}", 1),))
        if n.kind == "prefix" and n.value == "-":
            return ref_multiply(visit(n.children[0]), -1)
        if n.kind == "binary" and n.value in {"+", "-", "*"}:
            left, right = (visit(c) for c in n.children)
            if n.value != "*":
                return ref_combine(left, right, 1 if n.value == "+" else -1)
            if left[1] and right[1]:
                raise Rejected("Nonlinear compile-time multiplication is not supported")
            return ref_multiply(right, left[0]) if not left[1] else ref_multiply(left, right[0])
        raise Rejected("Expected an affine integer expression using comptime parameters, literals, +, -, or constant multiplication")
    return visit(node)


def ref_constraints(nodes, names):
    result = []
    if len(nodes) > 32:
        raise Rejected("At most 32 compile-time constraints are allowed")
    for node in nodes:
        if node.kind != "binary" or node.value not in {"==", "<=", ">=", "<", ">"}:
            raise Rejected("A where constraint must compare affine integers")
        a, b = (ref_expression(c, names) for c in node.children)
        difference = ref_combine(a, b, -1)
        if node.value in {"<=", "<"}:
            difference = ref_multiply(difference, -1)
        if node.value in {"<", ">"}:
            difference = ref_combine(difference, ref_form(-1))
        result.append(difference)
        if node.value == "==":
            result.append(ref_multiply(difference, -1))
    return result


def ref_proves(value, assumptions, names):
    if any(value[:2] == condition[:2] for condition in assumptions):
        return True
    bounds = {name: [0, MAX_VALUE] for name in names}
    for constant, terms, _ in assumptions:
        if len(terms) != 1:
            continue
        name, c = terms[0]
        if name not in bounds:
            continue
        if c > 0:
            bounds[name][0] = max(bounds[name][0], -(constant // c))
        else:
            bounds[name][1] = min(bounds[name][1], constant // -c)
    total = value[0]
    for name, c in value[1]:
        if name not in bounds:
            return False
        lo, hi = bounds[name]
        total += c * (lo if c > 0 else hi)
    return total >= 0


def plain(value):
    return value.constant, value.terms, value.symbols


def built(form):
    return Affine(form[0], form[1], form[2])


def outcome(function, *args):
    """A comparable result: the form with its symbol set type, or the diagnostic."""
    try:
        result = function(*args)
    except Rejected as error:
        return "fault", "E180", str(error)
    except Fault as error:
        return "fault", error.diagnostic.code, error.diagnostic.message
    if isinstance(result, Affine):
        result = plain(result)
    if isinstance(result, list):
        return [(*plain(item), type(item.symbols)) if isinstance(item, Affine) else (*item, type(item[2])) for item in result]
    return (*result, type(result[2])) if isinstance(result, tuple) else result


def random_form(rng, canonical=False, wide=False):
    count = rng.choice((0, 0, 1, 1, 1, 2, 3))
    names = rng.sample(NAMES, count) if canonical else [rng.choice(NAMES) for _ in range(count)]
    magnitude = rng.choice((3, 3, 3, 1 << 62, 1 << 63)) if wide else 3
    terms = [(name, rng.randint(-magnitude, magnitude)) for name in names]
    if canonical:
        terms = sorted(term for term in terms if term[1])
    extra = frozenset(rng.sample(NAMES, rng.randint(0, 2)))
    symbols = set(extra) if not canonical and rng.random() < 0.1 else extra
    constant = rng.randint(-magnitude, magnitude) if wide else rng.randint(-20, 20)
    return ref_form(constant, terms, symbols)


def node(kind, value=None, *children):
    return SimpleNamespace(kind=kind, value=value, children=list(children), token=None)


def random_node(rng, depth):
    if depth == 0 or rng.random() < 0.25:
        pick = rng.random()
        if pick < 0.4:
            return node("literal", rng.choice((0, 1, 2, 7, (1 << 63) - 1, 1 << 63, -(1 << 63))))
        if pick < 0.8:
            return node("name", rng.choice(("N", "K", "M", "runtime")))
        if pick < 0.9:
            return node("member", "LIMIT", node("name", "config"))
        return node(rng.choice(("literal", "call")), "text")
    if rng.random() < 0.15:
        return node("prefix", rng.choice(("-", "-", "not")), random_node(rng, depth - 1))
    return node("binary", rng.choice(("+", "+", "-", "*", "*", "/")), random_node(rng, depth - 1), random_node(rng, depth - 1))


class AffineFastPathTests(unittest.TestCase):
    def test_record_layout_matches_the_internal_constructor(self):
        self.assertEqual([f.name for f in dataclasses.fields(Affine)], ["constant", "terms", "symbols"])
        made = affine._built(3, (("N", 2),), frozenset({"N", "K"}))
        public = Affine(3, (("N", 2),), frozenset({"K"}))
        self.assertEqual(vars(made), vars(public))
        self.assertEqual((made, hash(made), str(made)), (public, hash(public), str(public)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            made.constant = 4

    def test_constructor_keeps_given_symbols_and_names_every_term(self):
        self.assertEqual(Affine(5, (), frozenset({"N"})).symbols, frozenset({"N"}))
        self.assertEqual(Affine(5).symbols, frozenset())
        self.assertEqual(Affine(0, (("N", 1), ("K", 0))).symbols, frozenset({"N", "K"}))
        copied = {"A"}
        held = Affine(1, (), copied)
        self.assertIsNot(held.symbols, copied)
        self.assertEqual((type(held.symbols), held.symbols), (set, {"A"}))

    def test_combine_multiply_and_substitute_match_the_reference(self):
        rng = random.Random(295)
        faults = 0
        for case in range(6000):
            left, right = (random_form(rng, canonical=case % 3 == 0, wide=case % 5 == 0) for _ in range(2))
            scale = rng.choice((1, 1, -1, 0, 2, -3, 1 << 62))
            with self.subTest(left=left, right=right, scale=scale):
                expected = outcome(ref_combine, left, right, scale)
                self.assertEqual(outcome(built(left).combine, built(right), scale), expected)
                self.assertEqual(outcome(built(left).multiply, scale, None), outcome(ref_multiply, left, scale))
                choices = (2, 0, right, ref_form(4), None, "text", True)
                mapping = {name: rng.choice(choices) for name in rng.sample(NAMES, rng.randint(0, 4))}
                actual = {name: built(value) if isinstance(value, tuple) else value for name, value in mapping.items()}
                self.assertEqual(outcome(built(left).substitute, actual, None), outcome(ref_substitute, left, mapping))
                faults += expected[0] == "fault"
        self.assertGreater(faults, 50)

    def test_results_keep_the_symbols_of_cancelled_terms(self):
        n, k = Affine(0, (("N", 1),)), Affine(2, (("K", 3),))
        gone = n.combine(n, -1)
        self.assertEqual(plain(gone), (0, (), frozenset({"N"})))
        self.assertEqual(plain(gone.combine(k)), (2, (("K", 3),), frozenset({"N", "K"})))
        self.assertEqual(plain(k.multiply(0, None)), (0, (), frozenset({"K"})))
        self.assertEqual(plain(k.combine(n)), (2, (("K", 3), ("N", 1)), frozenset({"N", "K"})))
        self.assertEqual(plain(n.combine(k)), (2, (("K", 3), ("N", 1)), frozenset({"N", "K"})))
        self.assertEqual(plain(gone.substitute({"N": 9}, None)), (0, (), frozenset()))

    def test_coefficient_limit_is_the_same_boundary(self):
        edge = (1 << 63) - 1
        self.assertEqual(Affine(edge).combine(Affine(0)).constant, edge)
        self.assertEqual(Affine(-edge).combine(Affine(0)).constant, -edge)
        self.assertEqual(Affine(0, (("N", edge),)).multiply(-1, None).terms, (("N", -edge),))
        for form, other in ((Affine(edge), Affine(1)), (Affine(-edge), Affine(-1)),
                            (Affine(0, (("N", edge),)), Affine(0, (("N", 1),))),
                            (Affine(0, (("N", -edge),)), Affine(0, (("N", -1),)))):
            with self.assertRaises(Fault) as caught:
                form.combine(other)
            self.assertEqual((caught.exception.diagnostic.code, caught.exception.diagnostic.message), ("E180", LIMIT))
        many = [Affine(0, ((f"S{index:02}", 1),)) for index in range(MAX_TERMS + 1)]
        total = Affine()
        for term in many[:MAX_TERMS]:
            total = total.combine(term)
        self.assertEqual(len(total.terms), MAX_TERMS)
        with self.assertRaises(Fault):
            total.combine(many[MAX_TERMS])

    def test_expressions_and_constraints_match_the_reference(self):
        rng = random.Random(2950)
        seen = set()
        for case in range(3000):
            tree = random_node(rng, rng.randint(0, 5))
            names = rng.choice((None, {"N", "K"}, {"N", "K", "M"}, ()))
            with self.subTest(case=case):
                expected = outcome(ref_expression, tree, names)
                self.assertEqual(outcome(affine.expression, tree, names), expected)
                seen.add(expected[2] if expected[0] == "fault" else "form")
                clauses = [node(rng.choice(("==", "<=", ">=", "<", ">", "!=")), None, tree, random_node(rng, 2))
                           for _ in range(rng.randint(1, 3))]
                clauses[-1].kind = rng.choice(("binary", "binary", "binary", "call"))
                for clause in clauses[:-1]:
                    clause.kind = "binary"
                for clause in clauses:
                    clause.value = clause.value if clause.kind == "binary" else "f"
                self.assertEqual(outcome(affine.constraints, clauses, names or ()), outcome(ref_constraints, clauses, names or ()))
        self.assertEqual(len(seen), 4, seen)  # a form, the limit, a nonlinear product and a non-affine leaf

    def test_node_budget_counts_every_visit(self):
        def chain(leaves):
            tree = node("name", "N")
            for _ in range(leaves - 1):
                tree = node("binary", "+", tree, node("literal", 1))
            return tree
        fits = chain((MAX_NODES + 1) // 2)  # 64 leaves and 63 operators
        self.assertEqual(plain(affine.expression(fits)), (63, (("N", 1),), frozenset({"N"})))
        with self.assertRaises(Fault) as caught:
            affine.expression(node("prefix", "-", node("prefix", "-", fits)))
        self.assertEqual(caught.exception.diagnostic.message, "Compile-time expression exceeds 128 nodes")
        self.assertEqual(outcome(affine.constraints, [node("binary", "==", fits, fits)] * 33, {"N"}),
                         ("fault", "E180", "At most 32 compile-time constraints are allowed"))

    def test_proofs_match_the_reference(self):
        rng = random.Random(29500)
        proved = {True: 0, False: 0}
        for case in range(6000):
            assumptions = [random_form(rng, canonical=True) for _ in range(rng.randint(0, 6))]
            value = rng.choice(assumptions) if assumptions and rng.random() < 0.1 else random_form(rng, canonical=case % 4 != 0)
            names = rng.choice((set(NAMES), {"A", "N"}, ("B", "C", "N"), frozenset(), {"A": 1, "ns.K": 2}))
            with self.subTest(value=value, assumptions=assumptions, names=names):
                expected = ref_proves(value, assumptions, names)
                self.assertIs(affine.proves(built(value), [built(item) for item in assumptions], names), expected)
                proved[expected] += 1
        self.assertGreater(min(proved.values()), 500)

    def test_stated_assumption_wins_over_an_unknown_symbol(self):
        relation = Affine(-1, (("X", 1), ("outside", -1)))
        self.assertTrue(affine.proves(Affine(-1, (("X", 1), ("outside", -1))), [Affine(3, (("X", -1),)), relation], {"X"}))
        self.assertFalse(affine.proves(Affine(-2, (("X", 1), ("outside", -1))), [relation], {"X"}))
        self.assertFalse(affine.proves(Affine(0, (("outside", 1),)), [Affine(-5, (("outside", 1),))], {"X"}))
        self.assertTrue(affine.proves(Affine(-5, (("X", 1),)), [Affine(-5, (("X", 2),)), Affine(-11, (("X", 2),))], {"X"}))
        self.assertFalse(affine.proves(Affine(-7, (("X", 1),)), [Affine(-11, (("X", 2),))], {"X"}))

    def test_one_record_per_node_and_none_for_supplied_arguments(self):
        made = []
        original, post_init = affine._built, Affine.__post_init__

        def counted(*args):
            made.append(args)
            return original(*args)

        def public(self):
            made.append(self)
            post_init(self)

        tree = node("binary", "+", node("binary", "*", node("literal", 2), node("name", "N")), node("literal", 1))
        constraint = node("binary", "<", node("name", "N"), node("literal", 8))
        form = affine.expression(tree, {"N"})
        with mock.patch.object(affine, "_built", counted), mock.patch.object(Affine, "__post_init__", public):
            self.assertEqual(plain(affine.expression(tree, {"N"})), (1, (("N", 2),), frozenset({"N"})))
            self.assertEqual(len(made), 5)  # three leaves, the product and the sum
            del made[:]
            self.assertEqual(plain(form.substitute({"N": Affine(0, (("K", 1),))}, None)), (1, (("K", 2),), frozenset({"K"})))
            self.assertEqual(len(made), 3)  # the argument, the running constant and one combination
            del made[:]
            self.assertEqual([plain(item) for item in affine.constraints([constraint], {"N"})], [(7, (("N", -1),), frozenset({"N"}))])
            self.assertEqual(len(made), 5)  # two leaves, the difference, its negation and the strict step
            del made[:]
            self.assertTrue(affine.proves(form, [Affine(-1, (("N", 1),))], {"N", "K"}))
            self.assertEqual(len(made), 1)  # only the assumption written by this test


if __name__ == "__main__":
    unittest.main()
