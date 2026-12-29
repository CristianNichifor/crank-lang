"""C setup on synthetic functions only, without lowering or emitting a program."""
from dataclasses import replace
import unittest
from unittest.mock import patch

from crank_lang.backends.c import backend
from crank_lang.backends.c.emission_fragments import _FunctionContents
from crank_lang.backends.shared import backend_arena
from crank_lang.frontend.frontend import Node, Token, Ty, VOID
from crank_lang.ir.ir import ProgramIR

TOKEN = Token("identifier", "test", 0, 4, 1, 1)


def function(name, *, call=None, parameter=None):
    params = [Node("param", TOKEN, "p", attrs={"type": Ty(parameter)})] if parameter else []
    body = [Node("call", TOKEN, children=[Node("name", TOKEN, call)])] if call else []
    return Node("function", TOKEN, name, children=body, attrs={"params": params, "return": VOID})


class SetupRegions(unittest.TestCase):
    def setup_walk(self, ir, *, owned, replacements=None):
        final = replace(ir, functions={**ir.functions, **(replacements or {})})
        expected = backend_arena.uses_regions_and_authority(final)
        walked = []
        scan = backend_arena._region_and_authority

        def observe(functions, *flags):
            walked.extend(functions)
            return scan(walked, *flags)

        emitter = object.__new__(backend.CBackend)
        with (patch("crank_lang.ir.pass_verify.enabled", return_value=False),
              patch.object(backend, "check_base_modules"),
              patch.object(backend, "with_destruction_functions", return_value=(final, {})),
              patch.object(backend_arena, "_region_and_authority", observe)):
            emitter._initialize(ir, profile="hosted", _function_emission_reuse=None, _producer_owned=owned)
        self.assertEqual((emitter.region_enabled, emitter.authority_enabled), expected)
        if any(expected): self.assertTrue(emitter.arena_enabled)
        return [fn.value for fn in walked]

    def test_skip_only_proven_plain_functions_of_owned_ir(self):
        ir = ProgramIR(functions={"plain": function("plain"), "region": function("region", call="arena_from_slice"),
                                  "storage": function("storage", parameter="Allocator")})
        self.assertEqual(self.setup_walk(ir, owned=True), ["region", "storage"])
        self.assertEqual(self.setup_walk(ir, owned=False), list(ir.functions))

    def test_replaced_and_new_functions_are_always_checked(self):
        ir = ProgramIR(functions={"plain": function("plain"), "other": function("other"),
                                  "region": function("region", call="arena_from_address")})
        changed = {"plain": function("plain", call="system_allocator"), "new": function("new")}
        self.assertEqual(self.setup_walk(ir, owned=True, replacements=changed), ["plain", "region", "new"])

    def test_all_plain_survey_does_not_cover_later_replacements(self):
        ir = ProgramIR(functions={"plain": function("plain"), "other": function("other")})
        changed = {"plain": function("plain", call="arena_from_slice"),
                   "new": function("new", parameter="Allocator")}
        self.assertEqual(self.setup_walk(ir, owned=True, replacements=changed), ["plain", "new"])

    def test_rewritten_call_does_not_inherit_the_original_negative(self):
        previous = None
        for call, flags in (("ordinary", (False, False)), ("system_allocator", (False, True)),
                            ("arena_from_address", (True, False)), ("ordinary", (False, False))):
            contents = _FunctionContents(previous)
            ir = ProgramIR(functions={"same": function("same", call=call)})
            survey = backend._Survey(contents)
            survey.add(ir.functions)
            candidates = survey.arena_candidates(ir.functions)
            self.assertEqual(backend_arena.uses_regions_and_authority(ir, contents, functions=candidates), flags)
            previous = contents.staged

    def test_session_rechecks_a_replacement_after_skipping_a_plain_function(self):
        class Contents:
            def __init__(self):
                self.rows = {}

            def kept(self, question, function):
                return self.rows.get((question, id(function)))

            def keep(self, question, function, result):
                self.rows[question, id(function)] = result

        contents = Contents()
        plain = function("plain")
        region = function("region", call="arena_from_slice")
        edited = function("plain", parameter="Allocator")
        for current, expected in ((plain, (True, False)), (edited, (True, True)), (plain, (True, False))):
            ir = ProgramIR(functions={"plain": current, "region": region})
            survey = backend._Survey(contents)
            survey.add(ir.functions)
            candidates = survey.arena_candidates(ir.functions)
            self.assertEqual(backend_arena.uses_regions_and_authority(ir, contents, functions=candidates), expected)
        self.assertNotIn(("regions", id(plain)), contents.rows)
        self.assertIn(("regions", id(edited)), contents.rows)
