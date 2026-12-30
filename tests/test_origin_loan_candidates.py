"""A write checks the live loan tables even when their sets overlap."""
from types import SimpleNamespace
import unittest

from crank_lang.semantics.origins import Origins


class Live(set):
    """Count the bindings surviving the initial liveness filter."""
    def __and__(self, candidates):
        overlap = set.intersection(self, candidates)
        self.count += len(overlap)
        return overlap


class LoanCandidates(unittest.TestCase):
    def setUp(self):
        analysis = self.analysis = Origins.__new__(Origins)
        analysis.live = Live(range(4096))
        analysis.live.count = 0
        analysis.active = set(range(1, 4097))
        analysis.forced_loans = {101}
        analysis.views = {}
        analysis.allocator_owners = {}
        analysis.redirects = {}
        analysis.view_records = analysis.parents = analysis.path_views = set()
        analysis.taken = analysis.ref_places = analysis.view_places = {}
        analysis.rebound_task_loans = frozenset()
        self.node = SimpleNamespace(kind="name", attrs={"binding": 4})

    def test_only_forced_loans(self):
        self.assertEqual(self.analysis.loans(self.node), {101})
        self.assertEqual(self.analysis.loans(self.node, alone=102), set())
        self.assertEqual(self.analysis.live.count, 0)

    def test_three_sources_can_share_a_holder(self):
        a = self.analysis
        # 0 is out of scope, 4096 dead, 4 the writer. 2 has finished
        # allocating and 3 holds a writable redirect, checked separately.
        a.views = {0: {10}, 1: {11}, 4096: {12}, 4: {14}}
        a.info = {1: {"mutable": False}}
        a.allocator_owners = {1: {21}, 2: {22}, 4: {24}}
        a.allocated_before = lambda identity: identity == 2
        a.redirects = {1: ({31}, False), 3: ({33}, True), 4: ({34}, False)}
        holders = {}
        self.assertEqual(a.loans(self.node, holders), {11, 21, 31, 101})
        self.assertEqual(holders, {1: {11}})
        self.assertEqual(a.live.count, 9)
        self.assertEqual(len(set(a.live) & a.active), 4095)
