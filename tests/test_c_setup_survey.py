"""The C backend's one setup walk answers as the separate walks do, and changes no program and no emitted byte."""
import copy
from dataclasses import replace
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.c import backend
from crank_lang.backends.c.backend import CBackend, _NameScan, _Survey, referenced_names
from crank_lang.backends.c.emission_fragments import _FunctionContents
from crank_lang.backends.shared import backend_arena
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import clone_ast, static_tables
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

HEAP = """import "base:mem"
const WEIGHTS: [3]i32 = [3]i32 { 3, 5, 7 }
fn unused(n: i32) -> i32 { return n + 1 }
fn weight(at: usize) -> i32 { return WEIGHTS[at] }
fn fill(heap: mut Allocator, n: i32) -> mem.Error!Buffer(i32) {
    mut out = try buffer.reserve(i32, mut heap, 1)
    for k in 0..n { try buffer.push(mut out, k) }
    return move out
}
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let values = try fill(mut heap, 4)
    print(values[3], weight(1))
}
"""
ARENA = """import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn fill(space: mut Arena, n: i32) -> Error!Buffer(i32) {
    mut out = try buffer.reserve(i32, mut space, 4)
    for k in 0..n { try buffer.push(mut out, k) }
    return move out
}
fn main() -> Error!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let values = try fill(mut space, 4)
    print(values[3])
}
"""
PLAIN = """fn twice(n: i32) -> i32 { return 2 * n }
fn main() { print(twice(4), "\\nu_v_1 = 3 arg_n") }
"""
ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = {"heap": HEAP, "arena": ARENA, "plain": PLAIN,
            "random": (ROOT / "tests/pass/random.crk").read_text(),
            "sort": (ROOT / "tests/pass/sort.crk").read_text()}


class SeparateWalks(CBackend):
    """The backend with the walks that the survey replaced."""
    def _initialize(self, ir, **options):
        survey = mock.Mock()
        survey.uses_arena = backend_arena.uses_arena
        survey.without_unused_arena = backend_arena.without_unused_arena
        survey.without_unused_random = backend.without_unused_random
        survey.with_tables = lambda functions: functions
        with mock.patch.object(backend, "_Survey", return_value=survey):
            super()._initialize(ir, **options)


def lowered(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "main.crk"
        path.write_text(source)
        return lower(ModuleLoader().load(path)[1])


def bundle(emitter):
    source, manifest = emitter.generate()
    return source, manifest, emitter.native_header, emitter.native_modules, emitter.native_entry


class SetupSurvey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.programs = {name: lowered(source) for name, source in PROGRAMS.items()}

    def test_the_program_without_an_arena_is_that_of_the_shared_pass(self):
        outcomes = {}
        for name, ir in self.programs.items():
            before = ir.dump()
            ours, shared = _Survey().without_unused_arena(ir), backend_arena.without_unused_arena(ir)
            self.assertEqual(ours is ir, shared is ir)
            self.assertEqual(list(ours.functions), list(shared.functions))
            self.assertEqual(ours.dump(), shared.dump())
            self.assertEqual(ir.dump(), before)
            outcomes[name] = ours is ir
        self.assertTrue(outcomes["arena"])
        self.assertFalse(outcomes["heap"])

    def test_random_callers_are_pruned_as_before(self):
        def asks(ir): return any(n.kind == "call" and ir.call_parts(n)[0] == "host_random_fill"
                                 for fn in ir.functions.values() for n in nodes_of(fn))
        self.assertTrue(asks(self.programs["random"]))
        for name, ir in self.programs.items():
            # A root that asks for nothing leaves every random caller unreachable.
            quiet = replace(ir, functions={
                **{key: fn for key, fn in ir.functions.items() if key != "main"},
                "main": self.programs["plain"].functions["main"], "twice": self.programs["plain"].functions["twice"]})
            for program in (ir, quiet):
                ours, shared = _Survey().without_unused_random(program), backend.without_unused_random(program)
                self.assertEqual(list(ours.functions), list(shared.functions))
                self.assertEqual(ours is program, shared is program)
            if name == "random": self.assertFalse(asks(ours))

    def test_only_functions_with_a_table_are_searched_for_tables(self):
        for name, ir in self.programs.items():
            survey = _Survey()
            survey.add(ir.functions)
            kept = list(survey.with_tables(ir.functions.values()))
            self.assertEqual(kept, [fn for fn in ir.functions.values() if static_tables([fn])])
            self.assertEqual([t.symbol for t in static_tables(kept)],
                             [t.symbol for t in static_tables(ir.functions.values())])
            if name == "heap": self.assertEqual([fn.value for fn in kept], ["weight"])

    def test_the_arena_flag_is_that_of_the_whole_walk(self):
        answers = set()
        for name, ir in self.programs.items():
            for key in (None, *ir.functions):
                # Each function alone too, without a signature that settles the question.
                program = ir if key is None else replace(ir, functions={key: ir.functions[key]})
                found = _Survey().uses_arena(program)
                self.assertEqual(found, backend_arena.uses_arena(program), (name, key))
                if not backend_arena.signature_uses_arena(program): answers.add(found)
        self.assertEqual(answers, {True, False})

    def test_a_session_asks_a_function_for_regions_again_only_when_it_changed(self):
        fixed = lowered('''import "base:mem"
error Error { include mem.ArenaError }
fn main() -> Error!void {
    mut raw = [8]u8 { 0, 0, 0, 0, 0, 0, 0, 0 }
    mut space = try arena_from_slice(mut raw)
    return
}
''')
        programs = {**self.programs, "fixed": fixed}
        flags = {name: backend_arena.uses_regions_and_authority(ir) for name, ir in programs.items()}
        self.assertEqual(flags["fixed"], (True, False))
        self.assertEqual(flags["heap"], (False, True))
        self.assertEqual(flags["plain"], (False, False))
        walk, walked = backend_arena._region_and_authority, []

        def counted(functions, *known):
            functions = list(functions)
            walked.extend(functions)
            return walk(functions, *known)
        with mock.patch.object(backend_arena, "_region_and_authority", counted):
            kept = {}
            for name, ir in programs.items():
                first = _FunctionContents(kept)
                self.assertEqual(backend_arena.uses_regions_and_authority(ir, first), flags[name])
                walked.clear()
                second = _FunctionContents(first.staged)
                self.assertEqual(backend_arena.uses_regions_and_authority(ir, second), flags[name])
                self.assertEqual(walked, [])
                self.assertEqual(second.staged, first.staged)  # only the functions of the last request stay
                kept = second.staged
            # The control: a function that starts to use a region is another function, though its name stays.
            main = clone_ast(programs["plain"].functions["main"])
            plain = replace(programs["plain"], functions={**programs["plain"].functions, "main": main})
            first = _FunctionContents(None)
            self.assertEqual(backend_arena.uses_regions_and_authority(plain, first), (False, False))
            main.children = clone_ast(fixed.functions["main"].children)
            walked.clear()
            self.assertEqual(backend_arena.uses_regions_and_authority(plain, _FunctionContents(first.staged)), (True, False))
            self.assertEqual(walked, [main])

    def test_a_node_the_survey_does_not_know_is_searched(self):
        ir, survey = self.programs["heap"], _Survey()
        self.assertEqual(list(survey.with_tables(ir.functions.values())), list(ir.functions.values()))
        survey.add(ir.functions)
        other = copy.deepcopy(ir.functions["unused"])
        self.assertEqual(list(survey.with_tables([ir.functions["unused"], other])), [other])
        survey.add({"unused": other})
        self.assertIs(survey.functions["unused"][0], other)

    def test_emitted_c_is_that_of_the_separate_walks(self):
        for name, ir in self.programs.items():
            for options in ({}, {"whole": True}, {"profile": "freestanding"}):
                def emitted(kind):
                    try: return bundle(kind(ir, **options))
                    except Exception as error: return type(error), str(error)
                with self.subTest(options=options): self.assertEqual(emitted(CBackend), emitted(SeparateWalks))

    def test_an_emitter_keeps_its_survey_to_itself(self):
        ir = self.programs["heap"]
        first, second = CBackend(ir), CBackend(ir)
        self.assertIsNot(first._survey, second._survey)
        self.assertIsNot(first._survey.functions, second._survey.functions)
        self.assertNotIn("_survey", vars(CBackend))
        text = bundle(second)
        first._survey.functions.clear()
        self.assertEqual(bundle(first), text)
        self.assertEqual(bundle(CBackend(ir)), text)


class NameScans(unittest.TestCase):
    TEXTS = ("", "u_", "u_a u_a arg_b", "xu_a u_b _u_c", "uni_u_a u_uni_b", "3u_a", "x3u_a", "\\303u_a \\012arg_b",
             "\u00e9u_a", "x\u00e9u_a u_b", "arg_u_a u_arg_b", "0x1u<<3 uni_u64 10u uni_x", "a.u_b->arg_c(u_d);\nu_e = 1",
             "u_\u00e9 uni_\u00e9", "__uni_a uni__b", "u_u_u_ uni_uni_")

    def test_a_prefix_scan_is_the_full_scan_filtered(self):
        for prefix in ("u_", "arg_", "uni_"):
            scan = _NameScan(prefix)
            for text in self.TEXTS:
                with self.subTest(prefix=prefix, text=text):
                    self.assertEqual(scan(text), [w for w in re.findall(r"[A-Za-z_]\w*", text) if w.startswith(prefix)])

    def test_generated_references_skip_locals_but_keep_the_full_identifier_boundaries(self):
        named = {"u_function_run": "run", "uni_table_keys": "keys"}
        texts = ("u_v_1 = u_function_run(u_v_2, uni_table_keys);",
                 "u_function_run_longer x_u_function_run uni_table_keys2",
                 "3u_function_run x3uni_table_keys", "éu_function_run u_function_runé",
                 "u_function_u_function_run; /* uni_table_keys */")
        with mock.patch.object(backend, "_LOCAL_WORDS", side_effect=AssertionError("scanned locals")):
            for text in texts:
                words = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text)
                self.assertEqual(referenced_names(text, named), {named[w] for w in words if w in named})
        self.assertEqual(referenced_names("u_other u_function_run", named | {"u_other": "other"}), {"other", "run"})

    def test_references_are_those_of_a_full_scan(self):
        words = {w for text in self.TEXTS for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text)}
        generated = {w: w.upper() for w in words if w.startswith(("u_", "uni_"))}
        self.assertTrue(generated)
        # A name of any other form, such as __multi3, needs the full scan.
        for named in (generated, generated | {"xu_a": 1, "__uni_a": 2, "arg_b": 3}, {}):
            for text in self.TEXTS:
                with self.subTest(text=text, named=len(named)):
                    full = {named[w] for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text) if w in named}
                    self.assertEqual(referenced_names(text, named), full)


if __name__ == "__main__":
    unittest.main()
