"""Replays of one structural pass share where the nodes of a body are, never what an earlier pass concluded."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import expression_children
from crank_lang.ir import loop_verify, origin_verify, pass_verify, place_verify, shared_bodies
from crank_lang.ir.allocator_verify import verify_providers
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.origin_verify import DescriptorDefinitions, OriginEvidence
from crank_lang.ir.pass_verify import nodes, slab_proofs, structural, verification
from crank_lang.ir.place_verify import verify_places
from crank_lang.ir.shared_bodies import SharedBodies, listing
from tools.checks.conformance import checked

ROOT = Path(__file__).parent
FIXTURES = ("fixtures/guarded-subslices.crk", "fixtures/affine-subslices.crk", "pass/slab-str-elements.crk",
            "pass/view-drop-paths.crk", "pass/range-loops.crk", "pass/task-scope.crk")


def reference(body):
    """pass_verify.nodes as it was before it stopped copying empty operand lists."""
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        yield node
        for key in ("arms", "else", "body"):
            pending.extend(reversed(node.attrs.get(key, ())))
        pending.extend(reversed(list(expression_children(node))))


def guarded(body):
    """The former place walk: each node with the branch conditions around it."""
    pending = [(n, ()) for n in reversed(body)]
    while pending:
        node, guards = pending.pop()
        yield node, guards
        for key in ("arms", "else", "body"):
            path = guards
            if node.kind == "if" and key in ("body", "else"):
                path += ((node.children[0], key == "body"),)
            pending.extend((c, path) for c in reversed(node.attrs.get(key, ())))
        pending.extend((c, guards) for c in reversed(expression_children(node)))


def outcome(action):
    try:
        action()
    except Exception as error:
        return type(error), getattr(getattr(error, "diagnostic", None), "message", str(error)), getattr(error, "node", None)
    return None


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with verification("native"):
            cls.programs = {name: checked(ROOT / name) for name in FIXTURES}

    def setUp(self):
        context = verification("native")
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def program(self, name):
        return deepcopy(self.programs[name])


class ListingTests(Case):
    def test_the_walk_keeps_its_order_and_the_listing_repeats_it(self):
        total = 0
        for ir in self.programs.values():
            bodies = SharedBodies()
            for fn in ir.functions.values():
                expected = [id(n) for n in reference(fn.children)]
                self.assertEqual([id(n) for n in nodes(fn.children)], expected)
                self.assertEqual([id(n) for n in bodies.of(fn)], expected)
                self.assertEqual([id(n) for n in origin_verify._walk(fn.children)], expected)
                self.assertIs(bodies.of(fn), bodies.of(fn))
                self.assertIsInstance(bodies.of(fn), tuple)
                total += len(expected)
        self.assertGreater(total, 1000)

    def test_the_walk_still_reads_a_node_after_its_consumer_rewrote_it(self):
        fn = self.program("pass/range-loops.crk").functions["main"]
        first = fn.children[0]
        walk = nodes([first])
        self.assertIs(next(walk), first)
        added = deepcopy(first)
        first.kind, first.children = "expr", [added]
        for key in ("arms", "else", "body", "fields"):
            first.attrs.pop(key, None)
        self.assertIs(next(walk), added)

    def test_malformed_shapes_fail_the_walk_as_before(self):
        for change in ({"children": None}, {"children": 0}, {"children": set()}, {"children": ()},
                       {"body": None}, {"else": 0}, {"arms": None}, {"arms": ()}, {"fields": None}, {"fields": {}}):
            with self.subTest(change=change):
                body = self.program("pass/range-loops.crk").functions["main"].children
                node = next(n for n in reference(body) if n.kind != "call")
                for key, value in change.items():
                    if key == "children":
                        node.children = value
                    else:
                        node.attrs[key] = value
                old, new = [], []
                before = outcome(lambda: old.extend(id(n) for n in reference(body)))
                self.assertEqual(outcome(lambda: new.extend(id(n) for n in nodes(body))), before)
                self.assertEqual(new, old)

    def test_replays_require_operand_sequences_with_and_without_the_listing(self):
        # An empty set holds no node, yet it is not an operand list.
        for value in (set(), None, 0):
            ir = self.program("pass/range-loops.crk")
            leaf = next(n for n in nodes(ir.functions["main"].children) if n.kind == "literal")
            leaf.children = value
            for bodies in (None, SharedBodies()):
                with self.subTest(value=value, shared=bodies is not None):
                    with self.assertRaises(TypeError):
                        verify_places(ir, "s", bodies)
                    with self.assertRaises(TypeError):
                        for fn in ir.functions.values():
                            loop_verify.ranges(fn, "s", bodies and bodies.of(fn))
                    with self.assertRaises(TypeError):
                        structural(ir, "s")

    def test_branch_paths_match_the_former_place_walk(self):
        conditions = 0
        for ir in self.programs.values():
            for fn in ir.functions.values():
                expected = list(guarded(fn.children))
                self.assertEqual([id(n) for n, _ in expected], [id(n) for n in nodes(fn.children)])
                found = list(place_verify._paths(fn.children))
                self.assertEqual(len(found), len(expected))
                for path, (_, guards) in zip(found, expected):
                    self.assertEqual([(id(c), t) for c, t in path], [(id(c), t) for c, t in guards])
                    conditions += len(path)
        self.assertGreater(conditions, 50)


class SharedEvidenceTests(Case):
    def test_a_replay_reaches_the_same_evidence_with_and_without_the_listing(self):
        tables = ("backing", "view_origins", "local_storage", "loans_after", "before", "after", "returned", "view_types")
        for name, ir in self.programs.items():
            with self.subTest(program=name):
                bodies = SharedBodies()
                alone = OriginEvidence(ir, "s", verify_drops=True)
                shared = OriginEvidence(ir, "s", verify_drops=True, bodies=bodies)
                for table in tables:
                    self.assertEqual(getattr(shared, table), getattr(alone, table), table)
                self.assertIsNone(shared.bodies)
                for fn in ir.functions.values():
                    one, two = DescriptorDefinitions(fn, ir), DescriptorDefinitions(fn, ir, bodies.of(fn))
                    for table in ("before", "values", "fixed", "aliases", "iterators"):
                        self.assertEqual(getattr(one, table), getattr(two, table), table)

    def test_a_pass_leaves_the_program_and_its_listing_unchanged(self):
        made = []

        class Recorded(SharedBodies):
            def __init__(self):
                super().__init__()
                made.append(self)

        for ir in self.programs.values():
            before = ir.dump()
            with patch.object(shared_bodies, "SharedBodies", Recorded):
                structural(ir, "s")
            self.assertEqual(ir.dump(), before)
            # The last replay read the same nodes a fresh walk finds now.
            for fn in ir.functions.values():
                self.assertEqual([id(n) for n in made[-1].of(fn)], [id(n) for n in reference(fn.children)])
        self.assertEqual(len(made), len(self.programs))

    def test_one_pass_lists_each_body_once(self):
        ir = self.programs["pass/range-loops.crk"]
        walked = []

        def counted(body):
            walked.append(id(body))
            return listing(body)

        with patch.object(shared_bodies, "listing", counted):
            structural(ir, "s")
            self.assertEqual(walked, [id(fn.children) for fn in ir.functions.values()])
            structural(ir, "s")  # nothing is kept from the pass before
        self.assertEqual(len(walked), 2 * len(ir.functions))


class RejectionTests(Case):
    """Every program passes, is changed, and must fail the next pass at the changed node."""

    def rejected(self, ir, change, reason):
        structural(ir, "s")
        blamed = change()
        found = outcome(lambda: structural(ir, "s"))
        self.assertIsNotNone(found, "malformed IR was accepted")
        self.assertIs(found[0], IRInvariantError)
        self.assertIn(reason, found[1])
        if blamed is not None:
            self.assertIs(found[2], blamed)

    def test_guard_reversed_after_an_accepted_pass(self):
        ir = self.program("fixtures/guarded-subslices.crk")

        def change():
            ir.functions["ordered"].children[0].children[0].value = ">="
        self.rejected(ir, change, "function ordered: cannot rederive disjoint subslice loans")

    def test_loans_moved_to_the_other_branch(self):
        ir = self.program("fixtures/guarded-subslices.crk")

        def change():
            branch = ir.functions["ordered"].children[0]
            branch.attrs["body"], branch.attrs["else"] = branch.attrs["else"], branch.attrs["body"]
        self.rejected(ir, change, "cannot rederive disjoint subslice loans")

    def test_overlap_is_reported_before_a_later_malformed_branch(self):
        ir = self.program("fixtures/affine-subslices.crk")
        fn = ir.functions["frame"]
        branch = type(fn)("if", fn.token, attrs={"body": [], "else": []})
        fn.children.append(branch)
        for bodies in (None, SharedBodies()):
            with self.assertRaises(IndexError):
                verify_places(ir, "s", bodies)
        call = next(n for n in nodes(fn.children) if n.kind == "call")
        call.children[2].children[1] = deepcopy(call.children[1].children[0].children[1])
        for bodies in (None, SharedBodies()):
            with self.assertRaises(IRInvariantError) as raised:
                verify_places(ir, "s", bodies)
            self.assertIn("function frame: cannot rederive disjoint subslice loans", raised.exception.diagnostic.message)

    def test_range_step_changed_after_an_accepted_pass(self):
        ir = self.program("pass/range-loops.crk")

        def change():
            step = next(n for fn in ir.functions.values() for n in nodes(fn.children) if "step_proof" in n.attrs)
            step.children[1].value = 2
            return step
        self.rejected(ir, change, "range induction: expected a same-type unit increment")

    def test_statement_inserted_after_an_accepted_pass_is_seen(self):
        ir = self.program("pass/range-loops.crk")

        def change():
            fn = ir.functions["main"]
            step = next(n for f in ir.functions.values() for n in nodes(f.children) if "step_proof" in n.attrs)
            stray = deepcopy(next(n for n in nodes(fn.children) if n.kind == "literal"))
            stray.attrs["step_proof"] = step.attrs["step_proof"]
            fn.children.insert(0, type(stray)("expr", stray.token, None, [stray]))
            return stray
        self.rejected(ir, change, "range induction: proof outside a range loop")

    def test_slab_brand_cannot_come_from_the_proof_tag(self):
        ir = self.program("pass/slab-str-elements.crk")
        index = next(n for fn in ir.functions.values() for n in nodes(fn.children) if n.attrs.get("proof") == "slab-brand")
        for bodies in (None, SharedBodies()):
            slab_proofs(ir, bodies)
        with patch("crank_lang.semantics.origins.analyze_brands", lambda copied: None):
            for bodies in (None, SharedBodies()):
                found = outcome(lambda: slab_proofs(ir, bodies))
                self.assertIn("unchecked index has no rederived brand evidence", found[1])
                self.assertIs(found[2], index)

    def test_replays_with_a_listing_reject_what_they_reject_alone(self):
        replays = {
            "places": verify_places,
            "providers": verify_providers,
            "ranges": lambda ir, stage, bodies=None: [
                loop_verify.ranges(fn, stage, bodies and bodies.of(fn)) for fn in ir.functions.values()],
            "origins": lambda ir, stage, bodies=None: OriginEvidence(ir, stage, verify_drops=True, bodies=bodies),
        }
        rejected = set()
        for name in FIXTURES:
            for kind in ("cleared origins", "step", "operand"):
                ir = self.program(name)
                everything = [n for fn in ir.functions.values() for n in nodes(fn.children)]
                if kind == "cleared origins":
                    for info in ir.binding_info.values():
                        info["origins"] = ()
                elif kind == "step":
                    for node in everything:
                        if "step_proof" in node.attrs:
                            node.children[1].value = 2
                else:
                    for call in everything:
                        if call.kind == "call" and len(call.children) > 2:
                            call.children[2] = deepcopy(call.children[1])
                for step, replay in replays.items():
                    with self.subTest(program=name, change=kind, replay=step):
                        alone = outcome(lambda: replay(ir, "s"))
                        shared = outcome(lambda: replay(ir, "s", SharedBodies()))
                        self.assertEqual(shared and shared[:2], alone and alone[:2])
                        self.assertIs(shared and shared[2], alone and alone[2])
                        if alone:
                            rejected.add(step)
        self.assertLessEqual({"places", "ranges", "origins"}, rejected)


if __name__ == "__main__":
    unittest.main()
