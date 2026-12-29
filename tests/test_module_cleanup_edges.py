"""Cleanup reachability and single-call linkage across synthetic IR edits."""
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.incremental.module_c import KeptC, _Contents
from crank_lang.ir.ir import ProgramIR
from crank_lang.semantics.drop_calls import DropCalls
from crank_lang.semantics.host_uses import HostUses


def program(drop="destroy", held="Owner", *, extra=False):
    token = Token("name", "test", 0, 0, 1, 1)

    def function(name, *targets):
        calls = [Node("call", token, children=[Node("name", token, target)]) for target in targets]
        return Node("fn", token, name, calls)

    main = function("main")
    main.attrs["params"] = [Node("param", token, "item", attrs={"type": Ty(held)})]
    functions = [main, function("destroy", "one"), function("other", "two"), function("one"), function("two")]
    if extra: functions.append(function("unused"))
    field = Node("field", token, "value", attrs={"type": Ty("Handle")})
    records = {"Owner": Node("type", token, "Owner", [field]),
               "Handle": Node("type", token, "Handle", attrs={"drop": drop})}
    return ProgramIR(functions={fn.value: fn for fn in functions}, records=records)


def emitter(ir, contents=None):
    backend = object.__new__(CBackend)
    backend.ir, backend._contents, backend._host_uses = ir, contents, None
    backend.native_shared_functions = set()
    return backend


class CleanupEdgeTests(unittest.TestCase):
    def setUp(self):
        self.held = KeptC()

    def compare(self, ir, expected_scans):
        reachable = HostUses(ir).reachable(["main"])
        single = emitter(ir).single_call_functions()
        contents = _Contents(self.held.facts, self.held, ir.functions)
        backend = emitter(ir, contents)
        scanned, original = [], DropCalls._destroyed
        walked, scan = [], HostUses._scan

        def observe_graph(graph, fn):
            walked.append(fn.value)
            return scan(graph, fn)

        def observe(drops, fn):
            scanned.append(fn.value)
            return original(drops, fn)

        with patch.object(DropCalls, "_destroyed", observe), patch.object(HostUses, "_scan", observe_graph):
            self.assertEqual(backend.host_uses(setup=True).reachable(["main"]), reachable)
            self.assertEqual(backend.single_call_functions(), single)
        self.assertCountEqual(scanned, expected_scans)
        self.assertCountEqual(walked, reachable.intersection(expected_scans))
        self.held.facts, self.held.records, self.held.digests = contents.staged, contents.records, contents.digests
        return single

    def test_share_one_walk_then_replay_names_until_nested_drop_changes(self):
        first = program()
        self.assertEqual(self.compare(first, first.functions), {"one"})
        self.assertEqual(self.compare(program(), []), {"one"})
        changed = program("other")
        self.assertEqual(self.compare(changed, changed.functions), {"two"})
        self.assertEqual(self.compare(program(), first.functions), {"one"})

    def test_changed_parameter_and_program_names_invalidate_edges(self):
        first = program()
        self.compare(first, first.functions)
        self.assertEqual(self.compare(program(held="i32"), ["main"]), set())
        added = program(held="i32", extra=True)
        self.assertEqual(self.compare(added, added.functions), set())

    def test_linkage_does_not_read_an_earlier_programs_drop_calls(self):
        ir = program()
        backend = emitter(ir, _Contents(None, self.held, ir.functions))
        self.assertEqual(backend.host_uses(setup=True).reachable(["main"]), {"main", "destroy", "one"})
        backend.ir = program("other")
        self.assertEqual(backend.single_call_functions(), {"two"})

    def test_unknown_record_content_or_imports_use_fresh_graph(self):
        for unsupported in ("record", "import"):
            ir = program()
            if unsupported == "record":
                ir.records["Handle"].attrs["unknown"] = lambda: None
            else:
                ir.imported["unrelated"] = object()
            backend = emitter(ir, _Contents(None, self.held, ir.functions))
            self.assertIsInstance(backend.host_uses(), HostUses)
            self.assertEqual(backend.single_call_functions(), {"one"})
