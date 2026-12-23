"""Erasure with generic data over distinct types, alias chains, refusals and what erase() leaves alive."""
import gc
import inspect
import unittest
from unittest.mock import patch
from weakref import ref

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend import distinct_types
from crank_lang.frontend.frontend import Node, Ty, compile_source
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower

GENERIC = """type Box(comptime T: Type) { v: T }
type Pair(comptime T: Type) { left: T, right: T }
enum Opt(comptime T: Type) { None, Some(T) }
fn box(comptime T: Type, v: T) -> Box(T) { return Box(T) { v: v } }
fn unbox(comptime T: Type, b: Box(T)) -> T { return b.v }
fn some(comptime T: Type, v: T) -> Opt(T) { return Opt(T).Some(v) }
"""
NAMES = "distinct type Key = u64\ndistinct type Alt = Key\n"

# name -> (declarations and main with distinct types, the same program written with the base).
PROGRAMS = {
    "stored in a record": (
        "type R { a: Box(Key), b: Box(u64) }\nfn main() { let r = R { a: box(Key.wrap(3)), b: box(4 as u64) }\n"
        "    print(Key.unwrap(r.a.v), r.b.v) }",
        "type R { a: Box(u64), b: Box(u64) }\nfn main() { let r = R { a: box(3 as u64), b: box(4 as u64) }\n"
        "    print(r.a.v, r.b.v) }"),
    "nested": (
        "fn main() { let a = box(box(Alt.wrap(Key.wrap(3))))\n    let b = box(box(4 as u64))\n"
        "    print(Key.unwrap(Alt.unwrap(unbox(unbox(a)))), unbox(unbox(b))) }",
        "fn main() { let a = box(box(3 as u64))\n    let b = box(box(4 as u64))\n"
        "    print(unbox(unbox(a)), unbox(unbox(b))) }"),
    "enum payloads": (
        "fn main() {\n    match some(Key.wrap(3)) {\n    Opt.Some(v) { print(Key.unwrap(v)) }\n    Opt.None { }\n    }\n"
        "    match some(4 as u64) {\n    Opt.Some(v) { print(v) }\n    Opt.None { }\n    }\n}",
        "fn main() {\n    match some(3 as u64) {\n    Opt.Some(v) { print(v) }\n    Opt.None { }\n    }\n"
        "    match some(4 as u64) {\n    Opt.Some(v) { print(v) }\n    Opt.None { }\n    }\n}"),
    "elements": (
        "fn main() { let xs = [2]Box(Key) { box(Key.wrap(1)), box(Key.wrap(2)) }\n    for x in xs { print(Key.unwrap(x.v)) } }",
        "fn main() { let xs = [2]Box(u64) { box(1 as u64), box(2 as u64) }\n    for x in xs { print(x.v) } }"),
    # Box(Held) is made before the Box(Key) that Held stands for.
    "a base that is an instance": (
        "type R { h: Box(Held) }\ndistinct type Held = Box(Key)\n"
        "fn main() { let r = R { h: box(Held.wrap(box(Key.wrap(3)))) }\n    print(Key.unwrap(Held.unwrap(unbox(r.h)).v)) }",
        "type R { h: Box(Box(u64)) }\nfn main() { let r = R { h: box(box(3 as u64)) }\n    print(unbox(r.h).v) }"),
}


def compiled(source):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics: raise AssertionError([(d.code, d.message) for d in diagnostics])
    return checker


def output(source):
    lines = []
    Interpreter(lower(compiled(source)), lines.append).run()
    return "\n".join(map(str, lines))


def codes(source):
    return [(d.code, d.message) for d in compile_source(source)[3]]


class InstanceTests(unittest.TestCase):
    """Box(Key) and Box(u64) are one type once Key is u64."""

    def test_programs_run_like_their_base_program(self):
        for name, (distinct, base) in PROGRAMS.items():
            with self.subTest(name):
                self.assertEqual(output(NAMES + GENERIC + distinct), output(GENERIC + base))

    def test_programs_reach_the_other_backends(self):
        for name, (distinct, _) in PROGRAMS.items():
            with self.subTest(name):
                def artifacts():
                    ir = lower(compiled(NAMES + GENERIC + distinct))
                    return CBackend(ir, profile="hosted").generate(), repr(DirectWasmBackend(ir, profile="hosted").generate())
                self.assertEqual(artifacts(), artifacts())

    def test_equal_instances_are_filed_once(self):
        data = compiled(NAMES + GENERIC + PROGRAMS["stored in a record"][0]).data
        boxes = [name for name, (template, _) in data.applications.items() if template == "Box"]
        self.assertEqual(len(boxes), 1)
        self.assertEqual(data.instances["Box", (Ty("u64"),)], Ty(boxes[0]))
        self.assertEqual(data.concrete[boxes[0]].attrs["display_name"], "Box(u64)")
        self.assertEqual(set(data.applications), set(data.concrete))

    def test_new_instances_get_new_names(self):
        """Lowering numbers an instance by the length of the table, which a merge keeps."""
        data = compiled(NAMES + GENERIC + PROGRAMS["nested"][0]).data
        made = data.fork()
        site = next(iter(data.sites.values()))
        fresh = made.instantiate(data.templates["Box"], (Ty("i8"),), site)
        self.assertNotIn(fresh, data.instances.values())
        self.assertNotIn(fresh.name, data.concrete)

    def test_a_copy_prints_the_base(self):
        source = (NAMES + GENERIC + "type Row { b: Box(Key) }\nfn show(comptime T: Type, v: T) { print(Box(T) { v: v }) }\n"
                  "fn main() { let r = Row { b: Box(Key) { v: Key.wrap(3) } }\n    print(Key.unwrap(r.b.v))\n    show(5 as u64) }")
        self.assertEqual(output(source).splitlines(), ["3", "Box(u64) {v: 5}"])

    def test_without_generic_functions_the_tables_stay(self):
        source = (NAMES + "type Box(comptime T: Type) { v: T }\n"
                  "fn main() { let a = Box(Key) { v: Key.wrap(3) }\n    let b = Box(u64) { v: 4 }\n    print(Key.unwrap(a.v), b.v) }")
        self.assertEqual(len(compiled(source).data.applications), 2)
        self.assertEqual(output(source).split(), ["3", "4"])


class RefusalTests(unittest.TestCase):
    def test_cycles_are_reported_before_erasure(self):
        for source, code in {
            "distinct type A = B\ndistinct type B = A\n": "E709",
            "distinct type A = [2]A\n": "E121",
            "distinct type A = Buffer(A)\n": "E122",
            "type R { a: A }\ndistinct type A = R\n": "E121",
            "type Box(comptime T: Type) { v: T }\ndistinct type A = Box(A)\n": "E121",
        }.items():
            with self.subTest(source), patch.object(distinct_types, "erase", side_effect=AssertionError):
                self.assertEqual(codes(source + "fn main() {}")[0][0], code)

    def test_instances_still_differ_in_the_checker(self):
        found = codes(NAMES + GENERIC + "fn take(b: Box(Key)) {}\nfn main() { take(box(4 as u64)) }")
        self.assertEqual(len(found), 1)
        self.assertIn(found[0][0], {"E103", "E400"})

    def test_arithmetic_and_print_through_instances(self):
        double = "fn double(comptime T: Type, b: Box(T)) -> T { return b.v + b.v }\n"
        self.assertEqual(codes(NAMES + GENERIC + double + "fn main() { let d = double(box(Key.wrap(3))) }")[0][0], "E404")
        self.assertEqual(codes(NAMES + GENERIC + "fn main() { print(box(box(Key.wrap(3)))) }")[0][0], "E405")

    def test_mentions_enters_a_record_once(self):
        """Every level of Pair(Pair(...)) names the next one twice: one visit each, not 2 ** 40."""
        class Records(dict):
            reads = 0
            def get(self, key, default=None):
                self.reads += 1
                return super().get(key, default)
        def field(ty): return Node("field", None, "f", attrs={"type": ty})
        records = Records({f"P{i}": Node("type", None, f"P{i}", [field(Ty(f"P{i + 1}")), field(Ty(f"P{i + 1}"))],
                                         {"display_name": "P"}) for i in range(40)})
        checker = type("C", (), {"distinct": {"Key": None}, "records": records})
        self.assertFalse(distinct_types.mentions(checker, Ty("P0")))
        self.assertLessEqual(records.reads, 80)
        records["P40"] = Node("type", None, "P40", [field(Ty("slice", Ty("Key")))], {"display_name": "P"})
        self.assertTrue(distinct_types.mentions(checker, Ty("P0")))


class LifetimeTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        if gc.isenabled():
            gc.disable()
            self.addCleanup(gc.enable)

    def unerased(self, source):
        with patch.object(distinct_types, "erase", lambda checker: None): return compiled(source)

    def test_erased_operations_die_with_erase(self):
        checker = self.unerased(NAMES + GENERIC + PROGRAMS["nested"][0])
        operations, pending, seen = [], [checker.program], set()
        while pending:
            value = pending.pop()
            if type(value) in (Node, list, dict):
                if id(value) in seen: continue
                seen.add(id(value))
            if type(value) is Node:
                if value.attrs.get("distinct_operation"): operations.append(ref(value))
                pending += [value.children, value.attrs]
            elif type(value) is dict: pending += value.values()
            elif type(value) in (list, tuple): pending += value
        self.assertGreaterEqual(len(operations), 4)
        del value, pending
        checker.generic_calls.clear()  # its sites are the source's own call nodes
        distinct_types.erase(checker)
        self.assertEqual([o() for o in operations if o() is not None], [])

    def test_a_failed_walk_releases_the_checker(self):
        checker = self.unerased(NAMES + GENERIC + PROGRAMS["nested"][0])
        dead = ref(checker.program.children[-1])
        broken = Node("call", None, "x", [], {"distinct_operation": "wrap"})  # has no operand
        checker.program.children.append(broken)
        try: distinct_types.erase(checker)
        except IndexError: pass
        else: self.fail("the broken operation was erased")
        broken = None
        checker = None
        gc_free = dead()
        self.assertIsNone(gc_free)

    def test_no_closure_keeps_the_walk(self):
        """After erase() no function that it made is alive, without the cyclic collector."""
        code = distinct_types.erase.__code__
        inner = {c for c in code.co_consts if inspect.iscode(c)}
        distinct_types.erase(self.unerased(NAMES + GENERIC + PROGRAMS["elements"][0]))
        self.assertEqual([f.__name__ for f in gc.get_objects() if inspect.isfunction(f) and f.__code__ in inner], [])


if __name__ == "__main__":
    unittest.main()
