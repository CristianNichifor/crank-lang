"""The range-fact rules walk a statement once per key and question; the answers stay what they were."""
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.ir import bounds_facts, pass_verify  # noqa: E402
from crank_lang.semantics.liveness import expression_children  # noqa: E402
from test_native_bounds_facts import SOURCE  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from tools.review import bounds_programs  # noqa: E402

REPEATS = """type Cursor { at: usize, end: usize }

fn bump(i: mut usize) { i += 1 }

fn scan(s: []u8, t: []u8, n: usize) -> usize {
    mut i: usize = 0
    mut j = n
    mut c = Cursor { at: 0, end: 0 }
    mut total: usize = 0
    while i < s.len and i < t.len and (s[i] == 1 or s[i] == 2 or t[i] == 3) {
        total += s[i] as usize + t[i] as usize
        i += 1
    }
    if j < s.len and j < t.len and j + 1 < s.len {
        total += s[j] as usize + t[j] as usize
        bump(mut j)
    } else {
        return total
    }
    if c.at < s.len and c.at < t.len { total += s[c.at] as usize c.at += 1 }
    while j > 0 and j <= s.len {
        j -= 1
        total += s[j] as usize
    }
    return total
}

fn below(s: []u8, i: usize) -> usize {
    if i < s.len { if i + 1 < s.len { return i + 1 } return i }
    return s.len - 1
}
export extern "C" fn entry(n: usize) -> usize { return scan("12345", "1234", n) + below("12", n) }
"""


def reference_writes(node, key, is_write):
    """_writes as it was at 4e9840d7: three generators for each node it visits."""
    if isinstance(key, bounds_facts.VolatileView):
        key = key.key
        is_write = bounds_facts._changes_view(key)
    binding = bounds_facts.key_binding(key)
    pending = [(node, None, None)]
    while pending:
        item, parent, grand = pending.pop()
        if item.kind == "name" and item.attrs.get("binding") == binding:
            if isinstance(key, tuple) and parent is not None and parent.kind == "member" \
                    and parent.children and parent.children[0] is item:
                if is_write(parent, grand):
                    return True
            elif is_write(item, parent):
                return True
        pending.extend((child, item, parent) for child in expression_children(item))
        pending.extend((child, item, parent) for child in item.attrs.get("body", ()))
        pending.extend((child, item, parent) for child in item.attrs.get("else", ()))
    return False


def every_question(node, may_write_index):
    """_asked_once as if it kept nothing."""
    return may_write_index


def as_before():
    """The rules of 4e9840d7: the old walk, and every question answered by a walk."""
    return patch.multiple(bounds_facts, _writes=reference_writes, _asked_once=every_question)


def sources():
    yield "facts", SOURCE
    yield "repeats", REPEATS
    for seed in (0, 1):
        yield f"seed {seed}", bounds_programs.prog(random.Random(seed), 6, 0)


def lowered(source, directory):
    path = Path(directory) / "probe.crk"
    path.write_text(source, encoding="utf-8")
    return checked(str(path))


def emitted_c(source, audit=False):
    with TemporaryDirectory() as directory:
        def run():
            backend = CBackend(lowered(source, directory), profile="hosted")
            backend.kept_checks = []
            text, manifest = backend.generate()
            kept = [(n.token.line, n.token.col, reason, missing) for n, reason, missing in backend.kept_checks]
            return text.replace(directory, "WORK"), repr(manifest).replace(directory, "WORK"), kept
        if audit:
            with pass_verify.verification("native"):
                return run()
        return run()


def emitted_wasm(source, audit=False):
    with TemporaryDirectory() as directory:
        def run():
            return repr(DirectWasmBackend(lowered(source, directory), profile="hosted").generate()).replace(directory, "WORK")
        if audit:
            with pass_verify.verification("direct-wasm"):
                return run()
        return run()


def statements(ir):
    """Every statement and expression of every function, with the keys a fact could rest on."""
    for fn in ir.functions.values():
        pending, found, keys = list(fn.children), [], set()
        while pending:
            item = pending.pop()
            found.append(item)
            if item.kind == "name" and item.attrs.get("binding") is not None:
                keys.add(item.attrs["binding"])
            if item.kind == "member" and item.children and item.children[0].kind == "name" \
                    and item.children[0].attrs.get("binding") is not None:
                keys.add((item.children[0].attrs["binding"], item.value))
            pending.extend(expression_children(item))
            pending.extend(item.attrs.get("body", ()))
            pending.extend(item.attrs.get("else", ()))
        yield found, sorted(keys, key=repr)


class Recorded:
    """A predicate that answers as `inner` does and keeps the uses it was shown, in order."""

    def __init__(self, inner):
        self.inner, self.seen = inner, []

    def __call__(self, item, parent):
        self.seen.append((id(item), id(parent)))
        return self.inner(item, parent)


class OneWalk(unittest.TestCase):
    def test_each_walk_judges_the_same_uses_in_the_same_order(self):
        asked = written = 0
        for name, source in sources():
            with self.subTest(source=name), TemporaryDirectory() as directory:
                for nodes, keys in statements(lowered(source, directory)):
                    for node in nodes:
                        if node.kind not in {"if", "while", "for", "assign", "bind", "expr", "return", "binary", "call"}:
                            continue
                        for key in keys:
                            for probe in (key, bounds_facts.VolatileView(key)):
                                for inner in (bounds_facts.may_write_wide_use, lambda item, parent: False):
                                    new, old = Recorded(inner), Recorded(inner)
                                    got = bounds_facts._writes(node, probe, new)
                                    want = reference_writes(node, probe, old)
                                    self.assertIs(got, want)
                                    self.assertEqual(new.seen, old.seen)
                                    asked += 1
                                    written += got
                            for rule in (bounds_facts.may_write, bounds_facts.may_write_wide):
                                with as_before():
                                    want = rule(node, key)
                                self.assertIs(rule(node, key), want)
                            for rule in (bounds_facts.only_lowers, bounds_facts.only_raises):
                                with as_before():
                                    want = rule(node, key, frozenset())
                                self.assertIs(rule(node, key, frozenset()), want)
        self.assertGreater(written, 100)
        self.assertGreater(asked - written, 100)

    def test_a_walk_makes_no_generator(self):
        """The old walk entered three generator frames for each node; the walk now enters none."""
        with TemporaryDirectory() as directory:
            ir = lowered(REPEATS, directory)
        scan = ir.functions["scan"]
        key = next(node.attrs["binding"] for node in scan.children if node.kind == "bind")

        def frames(walk):
            entered = []

            def watch(frame, event, _):
                if event == "call" and frame.f_code.co_name == "<genexpr>":
                    entered.append(frame.f_code.co_filename)
            sys.setprofile(watch)
            try:
                answers = [walk(statement, key, bounds_facts.may_write_wide_use) for statement in scan.children]
            finally:
                sys.setprofile(None)
            return answers, len(entered)
        answers, now = frames(bounds_facts._writes)
        want, before = frames(reference_writes)
        self.assertEqual(answers, want)
        self.assertIn(True, answers)
        self.assertIn(False, answers)
        self.assertEqual(now, 0)
        self.assertGreater(before, 100)


class SharedAnswers(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as directory:
            self.ir = lowered(REPEATS, directory)
        self.scan = self.ir.functions["scan"]
        self.params = {p.value: p.attrs["binding"] for p in self.scan.attrs["params"]}
        self.views = frozenset({self.params["s"], self.params["t"]})

    def walks(self, run):
        count = [0]
        walk = bounds_facts._writes

        def counted(node, key, is_write):
            count[0] += 1
            return walk(node, key, is_write)
        with patch.object(bounds_facts, "_writes", counted):
            result = run()
        return result, count[0]

    def test_a_condition_is_walked_once_for_each_key(self):
        loop = next(node for node in self.scan.children if node.kind == "while")
        guard = next(node for node in self.scan.children if node.kind == "if")
        for condition in (loop.children[0], guard.children[0]):
            for holds in (True, False):
                with self.subTest(line=condition.token.line, holds=holds):
                    run = lambda: bounds_facts.bound_facts(condition, self.views, None, holds)  # noqa: E731
                    facts, shared = self.walks(run)
                    with as_before():
                        want, separate = self.walks(run)
                    self.assertEqual(facts, want)
                    keys = {key for fact in facts for key in bounds_facts.fact_keys(fact)}
                    if facts:
                        self.assertEqual(shared, len(keys))
                    self.assertLessEqual(shared, separate)
        facts, shared = self.walks(lambda: bounds_facts.bound_facts(guard.children[0], self.views))
        with as_before():
            _, separate = self.walks(lambda: bounds_facts.bound_facts(guard.children[0], self.views))
        self.assertEqual(len(facts), 3)
        self.assertEqual((shared, separate), (1, 3))

    def test_statement_rules_agree_and_walk_no_more(self):
        fewer = 0
        for name, source in sources():
            with self.subTest(source=name), TemporaryDirectory() as directory:
                ir = lowered(source, directory)
                for fn in ir.functions.values():
                    views = frozenset(p.attrs["binding"] for p in fn.attrs.get("params") or ()
                                      if p.attrs["type"].name == "slice")

                    def written(node, key):
                        return bounds_facts.may_write_index(node, key, frozenset())
                    pending = list(fn.children)
                    while pending:
                        n = pending.pop()
                        pending.extend(n.attrs.get("body", ()))
                        pending.extend(n.attrs.get("else", ()))
                        if n.kind not in {"if", "while"}:
                            continue
                        runs = (
                            lambda: bounds_facts.facts_after_statement(n, frozenset(), views, {}, written),
                            lambda: bounds_facts.refuted_indexes(n.children[0], n, views),
                            lambda: bounds_facts.sure_indexes(n),
                            lambda: bounds_facts.volatile_guard_facts(n.children[0], frozenset(), frozenset()),
                            lambda: bounds_facts.volatile_facts_after_statement(n, frozenset(), frozenset(), written),
                            lambda: bounds_facts.transitive_facts(
                                n.children[0], bounds_facts.bound_facts(n.children[0], views)),
                        )
                        for run in runs:
                            got, shared = self.walks(run)
                            with as_before():
                                want, separate = self.walks(run)
                            self.assertEqual(got, want)
                            self.assertLessEqual(shared, separate)
                            fewer += separate - shared
                    address_taken = frozenset()
                    with as_before():
                        want = bounds_facts.result_below_parameters(fn, address_taken)
                    self.assertEqual(bounds_facts.result_below_parameters(fn, address_taken), want)
        self.assertGreater(fewer, 0)

    def test_answers_end_with_the_call(self):
        """Nothing is kept between two calls: a statement changed in between is walked again."""
        guard = next(node for node in self.scan.children if node.kind == "if")
        condition = guard.children[0]
        before = bounds_facts.bound_facts(condition, self.views)
        self.assertEqual(len(before), 3)
        asked = []

        def written(node, key):
            asked.append((id(node), key))
            return len(asked) > 2
        once = bounds_facts._asked_once(guard, written)
        key = next(iter(before))[1]
        self.assertFalse(once(guard, key))
        self.assertFalse(once(guard, key))
        self.assertEqual(len(asked), 1)
        self.assertFalse(once(condition, key))  # another node is asked each time
        self.assertTrue(once(condition, key))
        self.assertEqual(len(asked), 3)
        self.assertTrue(bounds_facts._asked_once(guard, written)(guard, key))  # a new call asks again
        # The index is now lent on by a later operand of the same condition: its facts go.
        name = next(item for item in self.leaves(condition) if item.attrs.get("binding") == key)
        lend = type(name)("prefix", name.token, "mut", [name])
        holder = next(item for item in self.leaves(condition, parents=True) if name in item.children)
        holder.children = [lend if child is name else child for child in holder.children]
        self.assertEqual(bounds_facts.bound_facts(condition, self.views), set())

    def leaves(self, node, parents=False):
        pending = [node]
        while pending:
            item = pending.pop()
            if parents == bool(item.children):
                yield item
            pending.extend(item.children)


class Emitted(unittest.TestCase):
    def test_c_and_direct_wasm_are_what_the_old_walk_gave(self):
        for name, source in sources():
            for audit in (False, True):
                with self.subTest(source=name, audit=audit):
                    c, wasm = emitted_c(source, audit), emitted_wasm(source, audit)
                    with as_before():
                        self.assertEqual(emitted_c(source, audit), c)
                        self.assertEqual(emitted_wasm(source, audit), wasm)
        self.assertTrue(emitted_c(SOURCE)[2])
        self.assertIn("uni_index(", emitted_c(REPEATS)[0])

    def test_the_module_keeps_nothing_between_emissions(self):
        def held():
            return {name: (id(value), len(value)) for name, value in vars(bounds_facts).items()
                    if isinstance(value, (dict, list, set))}
        before = held()
        emitted_c(REPEATS)
        emitted_wasm(REPEATS)
        self.assertEqual(held(), before)
        self.assertEqual(before, {name: slot for name, slot in before.items() if name.startswith("__")})


if __name__ == "__main__":
    unittest.main()
