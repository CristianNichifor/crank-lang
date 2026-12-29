"""Incremental C pruning and runtime selection on synthetic IR."""
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emission_fragments import _FunctionContents
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.ir.ir import ProgramIR
from crank_lang.semantics.host_uses import HostUses


def function(name, *calls, literal=None):
    token = Token("name", name, 0, 0, 1, 1)
    body = [Node("call", token, children=[Node("name", token, target)]) for target in calls]
    if literal:
        body.append(Node("record", token, attrs={"resolved": Ty(literal)}))
    return Node("fn", token, name, body)


def backend(*functions, previous=None):
    emitter = object.__new__(CBackend)
    emitter.ir = ProgramIR(functions={fn.value: fn for fn in functions})
    emitter._host_uses = None
    emitter._contents = _FunctionContents(previous)
    return emitter


class ReachabilityTests(unittest.TestCase):
    def compare(self, emitter, roots, expected_scans, *, setup=True):
        fresh = HostUses(emitter.ir)
        expected = fresh.reachable(roots)
        graph = emitter.host_uses(setup=setup)
        seen = []
        scan = HostUses._scan

        def observe(self, fn):
            seen.append(fn.value)
            return scan(self, fn)

        with patch.object(HostUses, "_scan", observe):
            self.assertEqual(graph.reachable(roots), expected)
            self.assertEqual(graph.made_in(expected), fresh.made_in(expected))
            self.assertCountEqual(seen, expected_scans)

    def test_edit_replays_edges_and_literal_types_but_recomputes_reachability(self):
        def program(callee, previous=None):
            return backend(function("main", "read", "read"), function("read", callee, literal="Value"),
                           function("left", "main"), function("right"), previous=previous)

        first = program("left")
        self.compare(first, ["main"], ["main", "read", "left"])
        edited = program("right", first._contents.staged)
        self.compare(edited, ["main"], ["read", "right"])
        self.compare(edited, ["read"], [])
        self.compare(edited, ["left"], [])
        unchanged = program("right", edited._contents.staged)
        self.compare(unchanged, ["main"], [])

    def test_indirect_names_and_changed_literals_match_a_fresh_graph(self):
        def program(literal, previous=None):
            main = function("main", "apply", literal=literal)
            main.children[0].attrs["names_function"] = "callback"
            main.children.append(Node("function_ref", main.token, "saved"))
            return backend(main, function("apply"), function("callback"), function("saved"),
                           previous=previous)

        first = program("Old")
        self.compare(first, ["main"], ["main", "apply", "callback", "saved"])
        second = program("New", first._contents.staged)
        self.compare(second, ["main"], ["main"])
        third = program("New", second._contents.staged)
        self.compare(third, ["main"], [])
        self.assertEqual(third.host_uses().made_in({"main"}), {"New"})

    def test_function_names_and_pruning_stage_are_part_of_the_key(self):
        first = backend(function("main", "helper"))
        self.compare(first, ["main"], ["main"])
        added = backend(function("main", "helper"), function("helper"), previous=first._contents.staged)
        self.compare(added, ["main"], ["main", "helper"])
        added.ir = first.ir
        self.compare(added, ["main"], ["main"], setup=False)
        again = backend(function("main", "helper"), function("helper"), previous=added._contents.staged)
        self.compare(again, ["main"], [])
        again.ir = first.ir
        self.compare(again, ["main"], [], setup=False)

    def test_cleanup_and_imports_require_the_full_graph(self):
        emitter = backend(function("main"))
        emitter.ir.imported["other"] = object()
        self.assertIsInstance(emitter.host_uses(), HostUses)
        other = backend(function("main"))
        other.ir.records["Owner"] = Node("record", None, "Owner", attrs={"drop": "cleanup"})
        self.assertIsInstance(other.host_uses(), HostUses)
