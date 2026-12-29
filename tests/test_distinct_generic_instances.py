"""Erasure with generic data over distinct types, alias chains, refusals and what erase() leaves alive."""
import gc
import inspect
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from weakref import ref

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend import distinct_types
from crank_lang.frontend.frontend import Fault, Node, Ty, compile_source
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import _lower_owned_fresh, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import verification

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
    """Box(Key) and Box(u64) become one type where a copy of a generic function needs it."""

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

    def test_instances_become_one_only_when_lowering_needs_it(self):
        checker = compiled(NAMES + GENERIC + PROGRAMS["stored in a record"][0])
        data = checker.data
        def boxes(): return [name for name, (template, _) in data.applications.items() if template == "Box"]
        self.assertEqual(sorted(data.concrete[name].attrs["display_name"] for name in boxes()), ["Box(Key)", "Box(u64)"])
        first = lower(checker)
        self.assertEqual(len(boxes()), 1)
        self.assertEqual(data.instances["Box", (Ty("u64"),)], Ty(boxes()[0]))
        self.assertEqual(data.concrete[boxes()[0]].attrs["display_name"], "Box(u64)")
        self.assertEqual(set(data.applications), set(data.concrete))
        self.assertEqual(first.dump(), lower(checker).dump())

    def test_new_instances_get_new_names(self):
        """Lowering numbers an instance by the length of the table, which becoming one keeps."""
        checker = compiled(NAMES + GENERIC + PROGRAMS["nested"][0])
        lower(checker)
        data = checker.data
        made = data.fork()
        site = next(iter(data.sites.values()))
        fresh = made.instantiate(data.templates["Box"], (Ty("i8"),), site)
        self.assertNotIn(fresh, data.instances.values())
        self.assertNotIn(fresh.name, data.concrete)

    def test_owned_lowering_starts_again_too(self):
        source = NAMES + GENERIC + PROGRAMS["stored in a record"][0]
        self.assertEqual(_lower_owned_fresh(compiled(source)).dump(), lower(compiled(source)).dump())

    def test_an_error_of_the_program_itself_is_reported(self):
        """The mismatch of two instances does not hide what is wrong once they are one."""
        source = (NAMES + GENERIC + "fn twice(comptime T: Type, v: T) -> T { let a = v\n    return v }\n"
                  "type R { a: Box(Key) }\nfn main() { let r = R { a: box(Key.wrap(3)) }\n"
                  "    mut heap = system_allocator()\n    let b = buffer(u8, mut heap, 3) catch { return }\n"
                  "    let c = twice(move b)\n}")
        with self.assertRaises(Fault) as found: lower(compiled(source))
        self.assertEqual(found.exception.diagnostic.code, "E160")

    def test_without_generic_functions_the_tables_stay(self):
        source = (NAMES + "type Box(comptime T: Type) { v: T }\n"
                  "fn main() { let a = Box(Key) { v: Key.wrap(3) }\n    let b = Box(u64) { v: 4 }\n    print(Key.unwrap(a.v), b.v) }")
        self.assertEqual(len(compiled(source).data.applications), 2)
        self.assertEqual(output(source).split(), ["3", "4"])


SHOW = "fn show(comptime T: Type, v: T) { print(v) }\n"
# name -> (what follows NAMES, GENERIC and SHOW, the lines it prints)
PRINTED = {
    "one instance": ("fn main() { show(Box(Key) { v: Key.wrap(1) }) }", ["Box(Key) {v: 1}"]),
    "both instances": ("fn main() { show(Box(Key) { v: Key.wrap(1) })\n    show(Box(u64) { v: 2 }) }",
                       ["Box(Key) {v: 1}", "Box(u64) {v: 2}"]),
    "a copy that makes its own": ("fn fresh(comptime T: Type, v: T) { print(Box(T) { v: v }) }\n"
                                  "fn main() { show(Box(Key) { v: Key.wrap(1) })\n    fresh(Key.wrap(2))\n    fresh(3 as u64) }",
                                  ["Box(Key) {v: 1}", "Box(u64) {v: 2}", "Box(u64) {v: 3}"]),
    "nested": ("fn main() { show(Pair(Box(Key)) { left: Box(Key) { v: Key.wrap(1) }, right: Box(Key) { v: Key.wrap(2) } }) }",
               ["Pair(Box(Key)) {left: Box(Key) {v: 1}, right: Box(Key) {v: 2}}"]),
}


class NameTests(unittest.TestCase):
    """A program prints the name an instance was written with, unless the instance had to become another."""

    def test_accepted_programs_print_what_was_written(self):
        for name, (source, lines) in PRINTED.items():
            with self.subTest(name): self.assertEqual(output(NAMES + GENERIC + SHOW + source).splitlines(), lines)

    def test_code_that_is_not_called_changes_nothing(self):
        for name, (source, lines) in PRINTED.items():
            for unused in ("fn other(comptime T: Type, b: Box(T)) -> T { return b.v }\n",
                           "fn other(b: Box(Key)) -> Box(Key) { return b }\n",
                           "fn other(comptime T: Type, v: T) { print(Pair(T) { left: v, right: v }) }\n",
                           "fn other() { let p = R { a: box(Key.wrap(3)) } }\ntype R { a: Pair(Key) }\n"
                           .replace("box(Key.wrap(3))", "Pair(Key) { left: Key.wrap(1), right: Key.wrap(1) }")):
                with self.subTest(name, unused=unused):
                    self.assertEqual(output(NAMES + GENERIC + SHOW + unused + source).splitlines(), lines)

    def test_an_unrelated_instance_that_becomes_one_changes_nothing(self):
        """Opt(Key) has to become Opt(u64) here; Box(Key) keeps its name."""
        source = ("type R { o: Opt(Key) }\nfn main() { let r = R { o: some(Key.wrap(1)) }\n"
                  "    show(r.o)\n    show(Box(Key) { v: Key.wrap(1) }) }")
        self.assertEqual(output(NAMES + GENERIC + SHOW + source).splitlines(), ["Opt(u64).Some(1)", "Box(Key) {v: 1}"])

    def test_instances_that_became_one_print_the_base(self):
        for order in ("a: Box(Key), b: Box(Alt)", "b: Box(Alt), a: Box(Key)"):
            source = (f"type R {{ {order} }}\nfn main() {{ let r = R {{ a: box(Key.wrap(1)), b: box(Alt.wrap(Key.wrap(2))) }}\n"
                      "    show(r.a)\n    show(r.b) }")
            with self.subTest(order):
                self.assertEqual(output(NAMES + GENERIC + SHOW + source).splitlines(), ["Box(u64) {v: 1}", "Box(u64) {v: 2}"])

    def test_the_names_would_show_an_instance_made_one_too_early(self):
        """The control of the tests above: what they print depends on when instances become one."""
        source, lines = PRINTED["both instances"]
        checker = compiled(NAMES + GENERIC + SHOW + source)
        data = checker.data
        distinct_types.unify_instances(checker, {distinct_types._identity(data, Ty(name)) for name in data.applications})
        printed = []
        Interpreter(lower(checker), printed.append).run()
        self.assertNotEqual("\n".join(map(str, printed)).splitlines(), lines)


VIEWS = """distinct type Key = u64
distinct type Uid = u64
type Cell(comptime T: Type) { v: T, n: u64 }
trait Base { fn size(self: ref Self) -> u64 }
trait Show: Base { fn show(self: ref Self) -> u64
    fn twice(self: ref Self) -> u64 }
trait Bump { fn bump(self: mut Self) -> u64 }
impl(comptime T: Type) Base for Cell(T) { fn size(self: ref Self) -> u64 { return self.n + 100 } }
impl(comptime T: Type) Show for Cell(T) { fn show(self: ref Self) -> u64 { return self.n }
    fn twice(self: ref Self) -> u64 { return self.n * 2 } }
impl(comptime T: Type) Bump for Cell(T) { fn bump(self: mut Self) -> u64 { self.n += 1
    return self.n } }
fn size(v: ref dyn Base) -> u64 { return Base.size(v) }
fn show(v: ref dyn Show) -> u64 { return Show.show(v) + Show.twice(v) + Base.size(v) }
fn bump(v: mut dyn Bump) -> u64 { return Bump.bump(mut v) }
fn total() -> u64 {
    mut a = Cell(FIRST) { v: MADE, n: 1 }
    mut b = Cell(SECOND) { v: OTHER, n: 10 }
    return CALLS
}
test "views" { assert_equal(total(), WANT) }
fn main() { print(total()) }
"""
CALLS = {
    "one method": ("size(dyn(Base, ref a)) + size(dyn(Base, ref b))", 211),
    "a table and its parent": ("show(dyn(Show, ref a)) + show(dyn(Show, ref b))", 244),
    "mut dyn": ("bump(dyn(Bump, mut a)) + bump(dyn(Bump, mut b))", 13),
}
TYPES = {"a name and its base": (("Key", "Key.wrap(1)"), ("u64", "2")),
         "the base first": (("u64", "1"), ("Key", "Key.wrap(2)")),
         "two names": (("Key", "Key.wrap(1)"), ("Uid", "Uid.wrap(2)"))}


def views(types, calls):
    (first, made), (second, other) = TYPES[types]
    call, want = CALLS[calls]
    source = VIEWS.replace("FIRST", first).replace("MADE", made).replace("SECOND", second).replace("OTHER", other)
    return source.replace("CALLS", call).replace("WANT", str(want)), want


class ViewTests(unittest.TestCase):
    """The functions that dyn() makes for a receiver follow the instance that the receiver became."""

    def test_verified_views_give_the_same_value_on_each_target(self):
        for types in TYPES:
            for calls in CALLS:
                source, want = views(types, calls)
                for target in ("interpreter", "native", "wasm", "direct-wasm"):
                    with self.subTest(types, calls=calls, target=target), verification(target):
                        ir = lower(compiled(source))
                        lines = []
                        Interpreter(ir, lines.append).run()
                        self.assertEqual(lines, [str(want)] if isinstance(lines[0], str) else [want])
                        if target == "direct-wasm": DirectWasmBackend(ir, profile="hosted").generate()
                        elif target != "interpreter": CBackend(ir, profile="hosted").generate()

    def test_verified_builds_and_the_four_backends(self):
        crank = Path(__file__).resolve().parents[1] / "crank.py"
        def run(*arguments):
            result = subprocess.run([sys.executable, str(crank), *map(str, arguments)], capture_output=True, text=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "views.crk"
            for calls, types in zip(CALLS, TYPES):
                with self.subTest(types, calls=calls):
                    path.write_text(views(types, calls)[0])
                    self.assertEqual(run("test", path, "--backend", "all").count("1/1 tests passed"), 4)
                    run("build", path, "--verify-ir", "-o", Path(directory) / "c")
                    run("build", path, "--verify-ir", "--release", "--target", "wasm", "--wasm-backend", "direct",
                        "-o", Path(directory) / "direct")

    def test_the_verifier_refuses_a_maker_that_keeps_the_old_name(self):
        """The control: without the new names the program is inconsistent, and verification says so."""
        for types in TYPES:
            with self.subTest(types), patch.object(distinct_types, "_RECEIVER", re.compile("(?!)()()")), \
                    verification("native"), self.assertRaises(IRInvariantError) as found:
                lower(compiled(views(types, "one method")[0]))
            self.assertIn("wrong maker receiver", found.exception.diagnostic.message)


class SessionTests(unittest.TestCase):
    def test_edits_that_need_one_instance_match_a_fresh_compile(self):
        """A session that reuses functions starts again without them, and reuses them afterwards."""
        apart = NAMES + GENERIC + SHOW + "fn plain(x: u64) -> u64 { return x * 2 }\nfn main() { show(Box(Key) { v: Key.wrap(1) })\n    print(plain(2)) }\n"
        one = NAMES + GENERIC + SHOW + PROGRAMS["stored in a record"][0]
        client = '''
from pathlib import Path
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import _lower_owned_fresh, lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import verification
path = Path(__file__).parent / "main.crk"
session = CEmissionSession()
def fresh():
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    assert not diagnostics
    return CBackend(lower(checker, stable_bindings=True)).generate()[0]
for source in (APART, ONE, ONE + "fn more() -> u64 { return 1 }\\n", APART, ONE):
    path.write_text(source)
    assert session.compile(path).source == fresh(), source
    assert session.emit(path).source == fresh(), source
path.write_text(APART)
session.compile(path)
path.write_text(APART.replace("plain(2)", "plain(3)"))
assert session.compile(path).body_hits > 0
'''.replace("APART", repr(apart)).replace("ONE", repr(one))
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text(client)
            session = Path(__file__).resolve().parents[1] / "crank_lang/incremental/compiler_bootstrap.py"
            result = subprocess.run([sys.executable, "-I", "-S", str(session), str(script)],
                                    capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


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
        code = distinct_types._replace.__code__
        inner = {c for c in code.co_consts if inspect.iscode(c)}
        self.assertGreaterEqual(len(inner), 3)
        distinct_types.erase(self.unerased(NAMES + GENERIC + PROGRAMS["elements"][0]))
        self.assertEqual([f.__name__ for f in gc.get_objects() if inspect.isfunction(f) and f.__code__ in inner], [])


if __name__ == "__main__":
    unittest.main()
