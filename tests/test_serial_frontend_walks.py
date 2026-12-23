"""Preserve traversal order and compute deadline presence before rewriting."""
import unittest
from unittest.mock import patch

from crank_lang.frontend import task_forms
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.semantics.interface_facts import TaskFacts


class FrontendWalks(unittest.TestCase):
    def setUp(self):
        self.token = Token("identifier", "x", 0, 1, 1, 1)

    def test_metadata_precedes_children_and_shared_nodes_repeat(self):
        leaf = Node("name", self.token, "shared")
        other = Node("name", self.token, "other")
        first = Node("name", self.token, "first")
        root = Node("record", self.token, children=[leaf, other], attrs={
            "resolved": Ty("i32"), "count": 42, "shared": leaf,
            "fields": {"nested": [(other, first)]},
        })
        self.assertEqual(list(map(id, nodes_of(root))),
                         list(map(id, [root, first, other, leaf, other, leaf])))

    def test_deadlines_are_scanned_only_for_rewrite(self):
        program = Node("program", self.token)
        with patch.object(task_forms, "_sets_deadline", return_value=True) as scan:
            TaskFacts(program)
            scan.assert_not_called()
            rewriter = task_forms._Rewriter(program)
            rewriter.run()
            scan.assert_not_called()  # Only the first task.check asks.
            self.assertIsNone(rewriter.live_deadlines)
            self.assertTrue(rewriter.arms_deadline())
            self.assertTrue(rewriter.arms_deadline())
            scan.assert_called_once_with(program)
            self.assertTrue(rewriter.live_deadlines)
