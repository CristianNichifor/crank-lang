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

    def test_strip_long_tails_and_direct_calls_without_a_component_walk(self):
        edges = [(i, i + 1) for i in range(1500)] + [(400, 400), (3, 10), (1, 200)]
        backend = backend_for(edges)
        with patch.object(arena_provenance, "scc_order", wraps=arena_provenance.scc_order) as walk:
            self.assertFalse(backend.cycle_member(1))
            self.assertTrue(backend.cycle_member(400))
            walk.assert_not_called()
        self.assertEqual(backend.call_graph(), backend_for(edges).call_graph())

    def test_only_cycle_survives_its_branches_and_shared_tail(self):
        edges = [("root", "a"), ("a", "b"), ("b", "a"), ("b", "b"), ("a", "x"), ("b", "y"),
                 ("x", "z"), ("y", "z"), ("z", "z"), ("z", "leaf")]
        backend = backend_for(edges)
        with patch.object(arena_provenance, "scc_order", wraps=arena_provenance.scc_order) as walk:
            self.assertEqual(backend.mutual_recursion, {"a", "b"})
            walk.assert_called_once()
            self.assertEqual(walk.call_args.args[1], {"a": {"b"}, "b": {"a"}})
        self.assertTrue(backend.cycle_member("z"))
        self.assertEqual(backend.call_graph(), backend_for(edges).call_graph())

    def test_all_three_node_graphs_match_independent_reachability(self):
        from itertools import product

        pairs = list(product(range(3), repeat=2))
        for mask in range(1 << len(pairs)):
            backend = backend_for([edge for i, edge in enumerate(pairs) if mask & (1 << i)])
            _, targets = backend.call_graph()
            for origin in range(3):
                reached, pending = set(), list(targets.get(origin, ()))
                while pending:
                    node = pending.pop()
                    if node in reached: continue
                    reached.add(node)
                    pending.extend(targets.get(node, ()))
                self.assertEqual(backend.cycle_member(origin), origin in reached, (mask, origin))

    def test_single_call_count_visits_only_live_sites_once(self):
        class Sites(tuple):
            walks = 0

            def __iter__(self):
                self.walks += 1
                return super().__iter__()

        calls = {"main": ("left", "right", "twice", "twice", "shared"),
                 "left": ("bottom",), "right": ("bottom",), "bottom": (),
                 "twice": (), "shared": ("leaf",), "leaf": (),
                 "self": ("self",), "dead": ("left", "right", "leaf")}
        sites = {name: Sites(children) for name, children in calls.items()}
        backend = object.__new__(CBackend)
        functions = {name: SimpleNamespace(value=name) for name in calls}
        backend.ir = SimpleNamespace(functions=functions, tests=[])
        backend.native_shared_functions = {"shared", "self"}
        backend._linkage_cleanups = lambda: lambda fn: ()
        backend.linkage_facts = lambda fn: (fn, 1, frozenset(), sites[fn.value], (), frozenset(), False)
        # Shared is both a root and a callee. Its outgoing site counts only once.
        self.assertEqual(backend.single_call_functions(), {"left", "right", "shared", "leaf"})
        self.assertEqual(backend.single_call_functions(), {"left", "right", "shared", "leaf"})
        for name, edges in sites.items():
            self.assertEqual(edges.walks, 0 if name == "dead" else 1, name)
