"""The C emitter's one linkage walk per function changes no signature, linkage fact or emitted byte."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from crank_lang.semantics import arena_provenance
from crank_lang.semantics.arena_provenance import walk
from crank_lang.semantics.interface_facts import calls_growth

PROGRAM = """import "base:mem"

error Bad { Empty = "empty", Range = "range" }
error Load { include mem.Error, include Bad }

type Point { x: i32, y: i64 }

fn is_digit(byte: u8) -> bool { return byte >= '0' and byte <= '9' }

fn digit(bytes: []u8, at: usize) -> Bad!u32 {
    if at >= bytes.len { fail Bad.Empty }
    if is_digit(bytes[at]) { return (bytes[at] - '0') as u32 }
    fail Bad.Range
}

fn depth(bytes: []u8, at: usize) -> Bad!u32 {
    if at >= bytes.len { return 0 }
    let here = try digit(bytes, at)
    return here + try depth(bytes, at + 1)
}

fn positive(p: ref Point) -> bool { return p.x > 0 and p.y > 0 }
fn both(a: ref Point, b: ref Point) -> bool { return positive(ref a) and positive(ref b) }

fn tail(items: []i32) -> []i32 { return items[1..items.len] }

fn total(items: ref Buffer(i32)) -> i64 {
    mut sum: i64 = 0
    for k in 0..items.len { sum += items[k] as i64 }
    return sum
}

fn fill(heap: mut Allocator, n: usize) -> Load!Buffer(i32) {
    mut out = try buffer.reserve(i32, mut heap, 1)
    for k in 0..n { try buffer.push(mut out, k as i32) }
    try widen(mut out)
    return move out
}

fn widen(out: mut Buffer(i32)) -> mem.Error!void { try buffer.grow(mut out, 8) }

fn mix(x: i32) -> i32 { return (x * 31 + 7) % 1000003 }
fn through(step: fn(i32) -> i32, x: i32) -> i32 { return step(step(x)) }
fn double(x: i32) -> i32 { return 2 * x }
fn once(x: i32) -> i32 { return double(x) + 1 }
fn even(n: u32) -> bool { if n == 0 { return true } return odd(n - 1) }
fn odd(n: u32) -> bool { if n == 0 { return false } return even(n - 1) }

fn main() -> Load!void {
    mut heap = system_allocator()
    let values = try fill(mut heap, 4)
    let table = [3]i32 { 1, 2, 3 }
    let rest = tail(view(table))
    let p = Point { x: 1, y: 2 }
    if both(ref p, ref p) and even(4) { print(1) }
    print(try depth(view("123"), 0), rest.len, total(ref values), through(mix, 2), once(4), mix(1))
}
"""


class Unshared(CBackend):
    """Each linkage question with the walk of its own that it made before the shared record."""
    def function_shape(self, fn):
        nodes = list(walk(fn))
        return len(nodes), frozenset(self.ir.call_parts(n)[0] for n in nodes if n.kind == "call")

    def grows_storage(self, fn):
        return calls_growth(self.ir, fn)

    def small_predicate(self, fn):
        def leaf(callee):
            return not any(n.kind in {"while", "for"} or n.kind == "call" and self.ir.call_parts(n)[0] in self.ir.functions
                           for n in walk(callee))
        if fn.attrs["return"].name != "bool" or not any(p.attrs.get("readonly") for p in fn.attrs["params"]): return False
        nodes = list(walk(fn))
        if len(nodes) > self.PREDICATE_NODES or any(n.kind in {"while", "for"} for n in nodes): return False
        callees = [self.ir.call_parts(n)[0] for n in nodes if n.kind == "call"]
        return all(leaf(self.ir.functions[name]) for name in callees if name in self.ir.functions)

    def reaches_itself(self, fn):
        seen, stack = set(), [fn.value]
        while stack:
            for n in walk(self.ir.functions[stack.pop()]):
                if n.kind != "call": continue
                callee = self.ir.call_parts(n)[0]
                if callee == fn.value: return True
                if callee in self.ir.functions and callee not in seen:
                    seen.add(callee); stack.append(callee)
        return False

    def recursion_leaf(self, fn):
        if fn.attrs["return"].name != "error": return False
        callers = self.function_callers().get(fn.value)
        if not callers or not all(self.cycle_member(name) for name in callers): return False
        nodes = list(walk(fn))
        return len(nodes) <= self.RECURSION_LEAF_NODES and not any(
            n.kind == "call" and self.ir.call_parts(n)[0] in self.ir.functions
            and not self.loop_free_leaf(self.ir.call_parts(n)[0]) for n in nodes)

    def loop_free_leaf(self, name):
        return not any(item.kind in {"while", "for"} or item.kind == "call"
                       and self.ir.call_parts(item)[0] in self.ir.functions
                       for item in walk(self.ir.functions[name]))

    def call_graph(self):
        if "_call_graph" not in self.__dict__:
            callers, callees = {}, {}
            for caller in self.ir.functions.values():
                for n in walk(caller):
                    if n.kind == "call" and self.ir.call_parts(n)[0] in self.ir.functions:
                        callers.setdefault(self.ir.call_parts(n)[0], set()).add(caller.value)
                        callees.setdefault(caller.value, set()).add(self.ir.call_parts(n)[0])
            self._call_graph = callers, callees
        return self._call_graph


def independent_facts(backend, fn):
    """linkage_facts() from arena_provenance.walk and the sentences of its docstring."""
    functions, nodes = backend.ir.functions, list(walk(fn))
    calls = [backend.ir.call_parts(n)[0] for n in nodes if n.kind == "call"]
    named = [n.value for n in nodes if n.kind != "call" and n is not fn and isinstance(n.value, str) and n.value in functions]
    return (fn, len(nodes), frozenset(calls), tuple(name for name in calls if name in functions),
            tuple(dict.fromkeys(named)), frozenset(n.value for n in nodes if n.kind == "function_ref"),
            any(n.kind in {"while", "for"} for n in nodes))


class LinkageWalk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.entry = Path(folder.name) / "main.crk"
        cls.entry.write_text(PROGRAM, encoding="utf-8")

    def backend(self, kind=CBackend, debug=False):
        _, checker, diagnostics, _ = ModuleLoader().load(self.entry)
        self.assertEqual(diagnostics, [])
        backend = kind(lower(checker), profile="hosted")
        if debug:
            backend.report_traps()
            backend.debug_lines = True
        return backend

    def test_facts_match_an_independent_walk(self):
        backend = self.backend()
        seen = {"calls": 0, "named": 0, "references": 0, "loops": 0}
        for fn in backend.ir.functions.values():
            facts = backend.linkage_facts(fn)
            self.assertEqual(facts, independent_facts(backend, fn), fn.value)
            self.assertIs(backend.linkage_facts(fn), facts)
            self.assertEqual(backend.function_shape(fn), facts[1:3])
            seen["calls"] += len(facts[3]); seen["named"] += len(facts[4])
            seen["references"] += len(facts[5]); seen["loops"] += facts[6]
        # The program exercises every field of the record.
        for name, count in seen.items(): self.assertGreater(count, 0, name)

    def test_every_linkage_answer_matches_its_own_walk(self):
        shared, plain = self.backend(), self.backend(Unshared)
        answers = {"grows": 0, "predicate": 0, "lookup": 0, "leaf": 0, "cycle": 0, "recursion": 0}
        self.assertEqual(list(shared.ir.functions), list(plain.ir.functions))
        for name, fn in shared.ir.functions.items():
            other = plain.ir.functions[name]
            self.assertEqual(shared.signature(fn), plain.signature(other), name)
            for question in ("grows_storage", "small_predicate", "borrowed_lookup", "recursion_leaf",
                             "reaches_itself", "small_fallible_leaf", "loop_after_fast_path"):
                self.assertEqual(getattr(shared, question)(fn), getattr(plain, question)(other), (question, name))
            self.assertEqual(shared.loop_free_leaf(name), plain.loop_free_leaf(name), name)
            self.assertEqual(shared.cycle_member(name), plain.cycle_member(name), name)
            self.assertEqual(shared.cycle_member(name), shared.reaches_itself(fn), name)
            self.assertEqual(sorted(shared.passed_buffers(fn)), sorted(plain.passed_buffers(other)), name)
            answers["grows"] += shared.grows_storage(fn); answers["predicate"] += shared.small_predicate(fn)
            answers["lookup"] += shared.borrowed_lookup(fn); answers["leaf"] += shared.loop_free_leaf(name)
            answers["cycle"] += shared.cycle_member(name); answers["recursion"] += shared.recursion_leaf(fn)
        for question, count in answers.items(): self.assertGreater(count, 0, question)
        # Sets and dictionaries are filled in the order the separate walks filled them.
        for mine, theirs in zip(shared.call_graph(), plain.call_graph()):
            self.assertEqual(list(mine.items()), list(theirs.items()))
        self.assertEqual(shared.single_call_functions(), plain.single_call_functions())
        self.assertIn("once", shared.single_call_functions())
        self.assertNotIn("positive", shared.single_call_functions())  # two call sites
        self.assertEqual(shared.preserved_recursive_functions, plain.preserved_recursive_functions)
        self.assertEqual(shared.passed_positions(), plain.passed_positions())

    def test_emitted_c_and_line_maps_match_the_unshared_emitter(self):
        for debug in (False, True):
            with self.subTest(debug=debug):
                plain, shared = self.backend(Unshared, debug), self.backend(CBackend, debug)
                expected, expected_manifest = plain.generate()
                source, manifest = shared.generate()
                self.assertEqual(source, expected)
                self.assertEqual(manifest, expected_manifest)
                self.assertEqual(shared.native_header, plain.native_header)
                self.assertEqual(list(shared.native_modules.items()), list(plain.native_modules.items()))
                self.assertEqual(shared.native_entry, plain.native_entry)
                self.assertEqual(shared.unit_names, plain.unit_names)
                self.assertEqual(shared.debug_functions, plain.debug_functions)
                self.assertEqual("#line " in source, debug)

    def test_caller_cycle_edit_changes_unchanged_leaf_signature_and_undo_restores_bytes(self):
        from crank_lang.incremental import module_c, program_join
        from crank_lang.incremental.module_store import ModuleStore

        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder).resolve() / "main.crk"
            store = module_c.keep(ModuleStore(entry))

            def emit(source):
                entry.write_text(source, encoding="utf-8")
                program_join.check_program(store)
                result = module_c.emit(store)
                self.assertIsNone(module_c.difference(result, module_c.clean(store)))
                key, = [key for key in store.keep_lowered.c.fragments if key[0] == "digit"]
                return result, key

            first, original = emit(PROGRAM)
            # Same length keeps every other source offset fixed. Only the
            # caller changes, so digit loses its recursion-leaf inline mark.
            edited, changed = emit(PROGRAM.replace("try depth(bytes, at + 1)", "try digit(bytes, at + 1)"))
            self.assertEqual(original[2], changed[2])
            self.assertNotEqual(original[1], changed[1])
            # main reads depth. All other bodies survive the edit.
            self.assertCountEqual([name for _, name in store.keep_lowered.c.emitted], ["digit", "depth", "main"])
            self.assertEqual(edited.body_hits, len(store.keep_lowered.c.fragments) - 3)
            restored, key = emit(PROGRAM)
            self.assertEqual(key, original)
            self.assertIsNone(module_c.difference(first, restored))

    def test_signature_only_questions_run_once_per_eligible_function(self):
        backend = self.backend()
        with (mock.patch.object(backend, "borrowed_lookup", wraps=backend.borrowed_lookup) as lookup,
              mock.patch.object(backend, "recursion_leaf", wraps=backend.recursion_leaf) as leaf):
            backend.generate()
        for question, example in ((lookup, "tail"), (leaf, "digit")):
            names = [call.args[0].value for call in question.call_args_list]
            self.assertIn(example, names)
            self.assertEqual(len(names), len(set(names)))

    def test_emission_walks_each_function_once_for_linkage(self):
        backend, roots = self.backend(), []
        def counted(node):
            roots.append(node)
            return walk(node)
        # Every linkage question imports walk when it runs, so the patch sees each of their walks.
        with mock.patch.object(arena_provenance, "walk", counted):
            backend.generate()
            for name, fn in backend.ir.functions.items():
                backend.small_predicate(fn), backend.recursion_leaf(fn), backend.loop_free_leaf(name)
                backend.reaches_itself(fn), backend.grows_storage(fn), backend.borrowed_lookup(fn)
        functions = backend.ir.functions
        self.assertEqual(sorted(backend.__dict__["_linkage_facts"]), sorted(functions))
        # What is left walks only a reader of a borrowed buffer, for the uses of its descriptor.
        readers = [fn for fn in functions.values()
                   if any(p.attrs.get("readonly") and p.attrs["type"].name == "buffer" for p in fn.attrs["params"])]
        self.assertTrue(readers)
        self.assertEqual([node.value for node in roots if node.kind == "fn" and node.value in functions],
                         [fn.value for fn in readers])

    def test_emission_leaves_the_walked_facts_current(self):
        backend = self.backend()
        backend.generate()
        kept = dict(backend.__dict__["_linkage_facts"])
        self.assertEqual(len(kept), len(backend.ir.functions))
        for name, facts in kept.items():
            self.assertEqual(facts, independent_facts(backend, backend.ir.functions[name]), name)

    def test_a_replaced_function_node_is_walked_again(self):
        backend = self.backend()
        once, double = backend.ir.functions["once"], backend.ir.functions["double"]
        first = backend.linkage_facts(once)
        backend.__dict__["_linkage_facts"]["once"] = backend.linkage_facts(double)
        self.assertEqual(backend.linkage_facts(once), first)
        self.assertIsNot(backend.linkage_facts(once), first)
        self.assertIs(backend.linkage_facts(once)[0], once)

    def test_facts_belong_to_one_emitter(self):
        first, second = self.backend(), self.backend()
        first.generate()
        self.assertNotIn("_linkage_facts", second.__dict__)
        self.assertNotIn("_linkage_facts", vars(CBackend))


if __name__ == "__main__":
    unittest.main()
