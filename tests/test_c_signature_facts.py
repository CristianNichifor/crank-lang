"""Incremental calling conventions and inline decisions on synthetic IR."""
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emission_fragments import _FunctionContents
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.ir.ir import ProgramIR
from crank_lang.semantics import arena_provenance


def reader(name, target=None, *, member="len", binding=1):
    token = Token("name", name, 0, 0, 1, 1)
    param = Node("param", token, "items", attrs={"binding": binding, "readonly": True, "type": Ty("buffer", Ty("u8"))})
    arg = Node("name", token, "items", attrs={"binding": binding})
    use = (Node("call", token, children=[Node("name", token, target), arg]) if target
           else Node("member", token, member, [arg]))
    return Node("fn", token, name, [use], {"params": [param], "return": Ty("i32")})


def backend(*functions, previous=None):
    emitter = object.__new__(CBackend)
    emitter.ir = ProgramIR(functions={fn.value: fn for fn in functions})
    emitter._contents = _FunctionContents(previous)
    emitter.native_shared_functions = set()
    return emitter


class SignatureFactsTests(unittest.TestCase):
    def positions(self, emitter, expected, scans):
        with patch.object(arena_provenance, "walk", wraps=arena_provenance.walk) as walk:
            self.assertEqual(emitter.passed_positions(), expected)
            self.assertCountEqual([call.args[0].value for call in walk.call_args_list], scans)
        fresh = backend(*emitter.ir.functions.values())
        fresh._contents = None
        fresh.native_shared_functions = emitter.native_shared_functions
        self.assertEqual(fresh.passed_positions(), expected)

    def test_edit_propagates_through_unchanged_forwarders(self):
        def chain(member, previous=None):
            return backend(reader("a", "b"), reader("b", "c"), reader("c", member=member, binding=4),
                           previous=previous)

        first = chain("len")
        self.positions(first, (("a", 0), ("b", 0), ("c", 0)), ["a", "b", "c"])
        edited = chain("cap", first._contents.staged)
        self.positions(edited, (), ["c"])
        self.positions(chain("cap", edited._contents.staged), (), [])

    def test_recursive_forwarding_and_address_taken_callee(self):
        first = backend(reader("a", "b"), reader("b", "a"))
        self.positions(first, (("a", 0), ("b", 0)), ["a", "b"])
        owner = reader("owner")
        owner.children.append(Node("function_ref", owner.token, "b"))
        edited = backend(reader("a", "b"), reader("b", "a"), owner, previous=first._contents.staged)
        self.positions(edited, (("owner", 0),), ["owner"])

    def test_only_the_forwarded_parameter_tracks_the_current_target(self):
        def pair(*targets, previous=None):
            fn = reader("forward", "target")
            second = reader("other", "view", binding=2)
            fn.attrs["params"].extend(second.attrs["params"])
            fn.children.extend(second.children)
            return backend(fn, *targets, previous=previous)

        first = pair()
        self.positions(first, (("forward", 1),), ["forward"])
        added = pair(reader("target", binding=3), previous=first._contents.staged)
        self.positions(added, (("forward", 0), ("forward", 1), ("target", 0)), ["target"])
        shared = pair(reader("target", binding=3), previous=added._contents.staged)
        shared.native_shared_functions.add("target")
        self.positions(shared, (("forward", 1),), [])

    def test_hidden_and_two_word_arguments_consume_registers_before_scanning(self):
        fn = reader("wide")
        fn.attrs.update({"return": Ty("error"), "using": True})
        for i in (2, 3):
            fn.attrs["params"].append(Node("param", fn.token, attrs={"binding": i, "type": Ty("slice")}))
        self.positions(backend(fn), (), [])

    def test_leaf_depends_on_program_names(self):
        previous = None
        for extra, answer, scans in [((), True, 1), ((), True, 0), ((reader("other"),), False, 1)]:
            fn = reader("caller", "other")
            fn.attrs["return"] = Ty("error")
            emitter = backend(fn, *extra, previous=previous)
            with patch.object(emitter, "_scan_small_leaf", wraps=emitter._scan_small_leaf) as scan:
                self.assertEqual(emitter.small_fallible_leaf(fn), answer)
                self.assertEqual(scan.call_count, scans)
            previous = emitter._contents.staged
