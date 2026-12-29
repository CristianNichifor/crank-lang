"""Call-cycle queries on synthetic graphs, without lowering or emitting bodies."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.semantics import arena_provenance


def backend_for(edges):
    backend = object.__new__(CBackend)
    callers, callees = {}, {}
    for caller, callee in edges:
        callers.setdefault(callee, set()).add(caller)
        callees.setdefault(caller, set()).add(callee)
    backend._call_graph = callers, callees
    return backend


class LinkageCycleTests(unittest.TestCase):
    def test_roots_leaves_and_direct_recursion_need_no_component_walk(self):
        backend = backend_for([("root", "loop"), ("loop", "loop"), ("loop", "leaf")])
        self.assertTrue(backend.reaches_itself(SimpleNamespace(value="loop")))
        for name in ("root", "leaf", "isolated"):
            self.assertFalse(backend.cycle_member(name))
        self.assertNotIn("mutual_recursion", vars(backend))

    def test_shared_tail_between_recursive_groups_is_not_itself_recursive(self):
        edges = [("a", "b"), ("b", "a"), ("a", "middle"), ("b", "middle"),
                 ("middle", "c"), ("c", "d"), ("d", "e"), ("e", "c"), ("d", "leaf")]
        backend = backend_for(edges)
        with patch.object(arena_provenance, "scc_order", wraps=arena_provenance.scc_order) as walk:
            for name in ("middle", "a", "c", "leaf", "b", "d", "e"):
                expected = name in {"a", "b", "c", "d", "e"}
                self.assertEqual(backend.cycle_member(name), expected)
                self.assertEqual(backend.reaches_itself(SimpleNamespace(value=name)), expected)
            walk.assert_called_once()

    def test_long_chain_to_a_cycle_does_not_consume_the_host_stack(self):
        edges = [(i, i + 1) for i in range(1500)]
        backend = backend_for(edges + [(1500, 1499)])
        self.assertFalse(backend.cycle_member(1))
        self.assertTrue(backend.cycle_member(1499))
        self.assertTrue(backend.cycle_member(1500))
