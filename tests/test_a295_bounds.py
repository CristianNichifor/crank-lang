"""The C emitter keeps may_write_index answers per function; they end with the state they rest on."""
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c import native_bounds  # noqa: E402
from crank_lang.backends.c.backend import CBackend  # noqa: E402
from crank_lang.ir import bounds_facts, pass_verify  # noqa: E402
from test_native_bounds_facts import SOURCE  # noqa: E402
from tools.checks.conformance import checked  # noqa: E402
from tools.review import bounds_programs  # noqa: E402

PROBE = """fn probe(s: []u8, i: usize, j: usize) -> u8 {
    mut at = i
    if at < s.len and j < s.len {
        let first = s[at]
        let second = s[j]
        at = j
        return first + second
    }
    return 0
}
export extern "C" fn entry(i: usize, j: usize) -> u8 { return probe("1234", i, j) }
"""


class Unkept(CBackend):
    """The emitter as it was: every question walks the statement again."""

    def may_write_index(self, node, binding):
        self.write_answers = None
        return super().may_write_index(node, binding)


class Compared(CBackend):
    """Checks each answer against a fresh walk at the moment it is given."""
    asked = given = 0

    def may_write_index(self, node, binding):
        held = self.write_answers is not None and (id(node), binding) in self.write_answers
        answer = super().may_write_index(node, binding)
        if isinstance(binding, bounds_facts.VolatileView) and bounds_facts.key_binding(binding) in self.readonly_views:
            fresh = bounds_facts.may_write_wide(node, binding)
        else:
            fresh = bounds_facts.may_write_index(node, binding, getattr(self, "address_taken", ()))
        assert answer == fresh, (node.kind, binding, answer, fresh)
        type(self).asked += 1
        type(self).given += held
        return answer


def emitted(kind, source, audit=False):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "probe.crk"
        path.write_text(source, encoding="utf-8")

        def run():
            backend = kind(checked(str(path)), profile="hosted")
            backend.kept_checks = []
            text, manifest = backend.generate()
            kept = [(n.token.line, n.token.col, reason, missing) for n, reason, missing in backend.kept_checks]
            return text.replace(directory, "WORK"), repr(manifest).replace(directory, "WORK"), kept, backend
        if audit:
            with pass_verify.verification("c"):
                return run()
        return run()


def sources():
    yield "facts", SOURCE
    yield "probe", PROBE
    for seed in (0, 1):
        yield f"seed {seed}", bounds_programs.prog(random.Random(seed), 6, 0)


class KeptAnswers(unittest.TestCase):
    def test_checks_and_explanations_are_unchanged(self):
        for name, source in sources():
            for audit in (False, True):
                with self.subTest(source=name, audit=audit):
                    kept = emitted(CBackend, source, audit)
                    plain = emitted(Unkept, source, audit)
                    self.assertEqual(kept[0], plain[0])
                    self.assertEqual(kept[1], plain[1])
                    self.assertEqual(kept[2], plain[2])
        self.assertIn("uni_index(", emitted(CBackend, PROBE)[0])
        self.assertTrue(emitted(CBackend, SOURCE)[2])

    def test_each_kept_answer_matches_a_fresh_walk(self):
        Compared.asked = Compared.given = 0
        for name, source in sources():
            with self.subTest(source=name):
                emitted(Compared, source)
        self.assertGreater(Compared.given, 0)
        self.assertLess(Compared.given, Compared.asked)

    def test_fewer_walks(self):
        def walks(kind):
            count = [0]
            walk = bounds_facts._writes

            def counted(node, key, is_write):
                count[0] += 1
                return walk(node, key, is_write)
            with patch.object(bounds_facts, "_writes", counted):
                emitted(kind, SOURCE)
            return count[0]
        self.assertLess(walks(CBackend), walks(Unkept))


class Invalidation(unittest.TestCase):
    def setUp(self):
        self.backend = emitted(CBackend, PROBE)[3]
        self.fn = next(fn for fn in self.functions() if fn.value == "probe")
        self.branch = next(node for node in self.fn.children if node.kind == "if")
        params = {p.value: p.attrs["binding"] for p in self.fn.attrs["params"]}
        self.j = params["j"]
        self.backend.address_taken = set()
        self.backend.reset_bounds_facts(self.fn)
        self.calls = []
        rule = bounds_facts.may_write_index

        def counted(node, binding, address_taken):
            self.calls.append((node, binding))
            return rule(node, binding, address_taken)
        patcher = patch.object(native_bounds.facts_rules, "may_write_index", counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def functions(self):
        functions = self.backend.ir.functions
        return list(functions.values()) if isinstance(functions, dict) else list(functions)

    def ask(self, node=None, binding=None):
        return self.backend.may_write_index(node or self.branch, self.j if binding is None else binding)

    def test_repeat_is_answered_once(self):
        self.assertFalse(self.ask())
        self.assertFalse(self.ask())
        self.assertEqual(len(self.calls), 1)

    def test_reset_drops_answers(self):
        self.ask()
        self.backend.reset_bounds_facts(self.fn)
        self.assertIsNone(self.backend.write_answers)
        self.ask()
        self.assertEqual(len(self.calls), 2)

    def test_address_taken_grown_in_place(self):
        self.assertFalse(self.ask())
        self.backend.address_taken.add(self.j)
        self.assertTrue(self.ask())
        self.assertEqual(len(self.calls), 2)

    def test_address_taken_replaced(self):
        self.assertFalse(self.ask())
        self.backend.address_taken = {self.j}
        self.assertTrue(self.ask())
        self.backend.address_taken = set()
        self.assertFalse(self.ask())
        self.assertEqual(len(self.calls), 3)

    def test_readonly_records_replaced(self):
        self.ask()
        self.backend.readonly_views = frozenset(self.backend.readonly_views) | {"another record"}
        self.ask()
        self.assertEqual(len(self.calls), 2)

    def test_keys_and_nodes_are_separate(self):
        at = next(node for node in self.fn.children if node.kind == "bind").attrs["binding"]
        self.assertFalse(self.ask())
        self.assertTrue(self.ask(binding=at))
        inner = self.branch.attrs["body"][0]
        self.assertFalse(self.ask(node=inner, binding=at))
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(self.ask(binding=at))
        self.assertEqual(len(self.calls), 3)

    def test_answer_is_tied_to_its_node(self):
        self.assertFalse(self.ask())
        slot = id(self.branch), self.j
        other = self.branch.attrs["body"][0]
        # As if the id now named another node: the held answer must not be used for it.
        self.backend.write_answers[slot] = (other, True)
        self.assertFalse(self.ask())
        self.assertEqual(len(self.calls), 2)

    def test_emitters_do_not_share_answers(self):
        self.ask()
        other = emitted(CBackend, PROBE)[3]
        self.assertIsNot(other.write_answers, self.backend.write_answers)
        self.assertIsNone(native_bounds.NativeBoundsFacts.write_answers)
        self.assertIsNone(native_bounds.NativeBoundsFacts.write_answer_guard)


if __name__ == "__main__":
    unittest.main()
