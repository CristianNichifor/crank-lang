"""Origin summaries visit runtime operands, and writes share their target path."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.semantics import origins


def node(kind, *children, value=None, **attrs):
    return SimpleNamespace(kind=kind, value=value, children=list(children), attrs=attrs)


def call(name, *args, **attrs):
    return node("call", node("name", value=name), *args, **attrs)


class SummaryWalkTests(unittest.TestCase):
    def test_only_calls_and_fields_need_operand_selection(self):
        analysis = origins.Origins.__new__(origins.Origins)
        analysis.summaries = dict.fromkeys(("first", "second", "third", "type_only", "indirect"))
        branch = node("if", node("name"), body=[
            node("record", fields={"part": call("first")}),
            call("buffer", call("type_only"), call("second")),
        ], **{"else": [call("indirect", call("third"), indirect=True)]})
        for _ in range(512):
            branch = node("block", branch)
        function = node("function", branch, call("outside"))
        with patch.object(origins, "expression_children", wraps=origins.expression_children) as operands:
            self.assertEqual(analysis.summary_callees(function), {"first", "second", "third"})
        # The type operand and callee names are excluded. The argument
        # of an indirect call still contributes its direct call.
        self.assertEqual(operands.call_count, 7)

    def test_name_roots_remain_independent_even_when_empty(self):
        analysis = origins.Origins.__new__(origins.Origins)
        analysis.redirects = {}
        analysis.task_loans = ()
        analysis.enforce = False
        analysis.views = {1: set(), 2: {7}}
        for identity, roots in ((1, set()), (2, {7}), (3, {3})):
            name = node("name", binding=identity)
            found = analysis.expression(name)
            self.assertEqual(found, roots)
            found.add(99)
            self.assertEqual(analysis.expression(name), roots)

    def test_write_path_resolved_once_across_views(self):
        a = origins.Origins.__new__(origins.Origins)
        a.live = a.active = set(range(1, 101))
        a.info = {i: {"mutable": False} for i in a.live}
        a.views = {i: {i} for i in a.live}
        a.view_places = {i: {i: ((0, ("left" if i % 2 else "right",)),)} for i in a.live}
        a.forced_loans = a.view_records = a.path_views = a.rebound_task_loans = set()
        a.allocator_owners = a.redirects = a.parents = a.ref_places = a.taken = a.iteration_paths = {}
        target = node("member", node("name", binding=0), value="left")
        a.view_places[100] = {100: ()}
        for place, expected in ((target, set(range(1, 101, 2))), (node("literal"), a.live),
                                (node("name", binding=0), a.live - {100})):
            holders = {}
            with patch.object(a, "access_path", wraps=a.access_path) as paths:
                self.assertEqual(a.loans(place, holders), expected)
            self.assertEqual(holders, {i: {i} for i in expected})
            paths.assert_called_once_with(place)
