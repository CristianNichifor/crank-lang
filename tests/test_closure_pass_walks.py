"""The closure passes walk a body once where they walked it again, and find the same things."""
from types import SimpleNamespace
import unittest

from crank_lang.frontend import closures, closures_escaping
from crank_lang.frontend.closures_escaping import _union, _walk
from crank_lang.frontend.frontend import Node, Parser, Ty, compile_source

LITERALS = '''
enum Action { None, Run(i32), Named { amount: i32, n: i32 } }

fn fold(items: []i32, step: ref fn(i64, i32) -> i64) -> i64 {
    mut acc: i64 = 0
    for x in items { acc = step(acc, x) }
    return acc
}

fn weigh(action: ref Action, items: []i32, k: i32) -> i64 {
    let limit = k + 1
    return fold(items, fn [copy k, ref limit, ref action](acc, x) {
        mut seen = acc
        for step in 0..3 { seen += (step as i32 + x) as i64 }
        match borrow action {
            Action.None { seen += 1 }
            Action.Run(amount) { seen += amount as i64 }
            Action.Named { amount, n } { seen += (amount + n) as i64 }
        }
        let pair = Pair { left: x, right: k }
        return seen + fold(items, fn [copy x, copy limit](inner, y) {
            let product = x * y
            return inner + (product + limit) as i64
        })
    })
}
'''

TEMPLATES = '''
fn third(comptime T: Type, items: []i32, k: T) { second(T, items, k) }
fn second(comptime T: Type, items: []i32, k: T) { first(T, items, k) }
fn first(comptime T: Type, items: []i32, k: T) { each(items, fn (x) { print(x) }) }
fn sized(comptime n: usize, items: []i32) { each(items, fn (x) { print(x) }) }
fn plain(comptime T: Type, k: T) -> T { return k }
fn each(items: []i32, f: ref fn(i32)) { for x in items { f(x) } }
fn caller(items: []i32) { each(items, fn (x) { print(x) }) }
fn other(a: i32) -> i32 { return a + 1 }
'''

STORED = '''fn keep(f: ref fn(i32) -> i32, g: ref fn(i32) -> i32) -> i32 {
    let a = g
    let b = f
    return f(1) + g(2)
}
fn main() { print(keep(fn (x) { return x + 1 }, fn (x) { return x })) }
'''

FORWARDED = '''fn inner(f: ref fn(i32) -> i32) -> i32 { return f(2) }
fn outer(f: ref fn(i32) -> i32) -> i32 { return inner(f) + f(1) }
fn main() {
    let k: i32 = 2
    print(outer(fn [copy k](x) { return x + k }))
}
'''

FLOW = '''import "base:mem"
type Holder { step: own fn(i32) -> i32 }
fn make(space: mut Arena, k: i32) -> mem.ArenaError!own fn(i32) -> i32 {
    if k == 0 { return try closure_in(mut space, fn (x) { return x }) }
    return try closure_in(mut space, fn [copy k](x) { return x + k })
}
fn other(space: mut Arena, k: i32) -> mem.ArenaError!own fn(i32) -> i32 {
    return try closure_in(mut space, fn [copy k](x) { return x * k })
}
fn again(space: mut Arena, k: i32) -> mem.ArenaError!own fn(i32) -> i32 {
    let made = try make(mut space, k)
    return move made
}
fn through(step: ref own fn(i32) -> i32) -> i32 { return step(3) }
fn main() -> mem.ArenaError!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 1024)
    let first = try again(mut space, 2)
    let second = try other(mut space, 3)
    let holder = Holder { step: try closure_in(mut space, fn (x) { return x - 1 }) }
    let held = ref holder.step
    print(through(ref first), second(4), held(5), first(6))
}
'''

COPIES = '''import "base:mem"
fn main() -> mem.ArenaError!void {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let k: i32 = 2
    let f = try closure_in(mut space, fn [copy k](x: i32) -> i32 { return x + k })
    let a = f
    let b = f
    print(f(1))
}
'''


def parsed(source):
    parser = Parser(source)
    program = parser.program()
    assert not parser.diagnostics, parser.diagnostics
    return program


def free_names(roots):
    """The names a body reads as the pass found them before: a nested literal gives only its captures."""
    stack = list(roots)
    while stack:
        node = stack.pop()
        if not isinstance(node, Node):
            continue
        if node.kind == "closure":
            yield from node.attrs["captures"]
            continue
        if node.kind == "name":
            yield node
        stack.extend(node.children)
        stack.extend(node.attrs.get("fields", {}).values())
        for value in node.attrs.values():
            if isinstance(value, Node): stack.append(value)
            elif isinstance(value, list): stack.extend(v for v in value if isinstance(v, Node))


def literal_sets_by_rounds(probe):
    """literal_sets as it was: every round walks every function again."""
    records = probe.escaping_records
    creations, calls = records["creations"], records["calls"]
    fns = {fn.value: fn for fn in probe.program.children if fn.kind == "fn"}
    mentions = closures_escaping._mentions_own

    def own_param(fn, index):
        params = fn.attrs.get("params", ())
        return index < len(params) and mentions(params[index].attrs.get("type"))

    returns = {name: frozenset() for name, fn in fns.items() if mentions(fn.attrs.get("return"))}
    params = {(name, i): frozenset() for name, fn in fns.items()
              for i in range(len(fn.attrs.get("params", ()))) if own_param(fn, i)}

    def record_key(expr):
        ty = expr.attrs.get("resolved")
        while isinstance(ty, Ty) and ty.name == "ref" and ty.elem is not None:
            ty = ty.elem
        return ty.name if isinstance(ty, Ty) else None

    fields = {}
    for fn in fns.values():
        for n in _walk(fn.children, True):
            if n.kind == "record":
                for field in n.attrs.get("fields", {}):
                    fields[(n.value, field)] = frozenset()
            elif n.kind == "assign" and n.children and n.children[0].kind == "member":
                fields[(record_key(n.children[0].children[0]), n.children[0].value)] = frozenset()

    def value(expr, env):
        while expr.kind == "prefix" and expr.value in {"try", "move", "ref", "borrow"} and expr.children:
            expr = expr.children[0]
        if expr.kind == "call" and expr.attrs.get("escaping_id") in creations:
            return frozenset({expr.attrs["escaping_id"]})
        if expr.kind == "call" and expr.children and expr.children[0].kind == "name":
            return returns.get(expr.children[0].value)
        if expr.kind == "name":
            return env.get(expr.value)
        if expr.kind == "member" and expr.children:
            return fields.get((record_key(expr.children[0]), expr.value))
        return None

    def environment(name, fn):
        env = {p.value: params[(name, i)] for i, p in enumerate(fn.attrs.get("params", ())) if (name, i) in params}
        assigned = {n.children[0].value for n in _walk(fn.children, False)
                    if n.kind == "assign" and n.children and n.children[0].kind == "name"}
        for n in _walk(fn.children, False):
            if n.kind == "bind" and n.children and isinstance(n.value, str):
                got = None if n.value in assigned else value(n.children[0], env)
                env[n.value] = _union(env[n.value], got) if n.value in env else got
        return env

    for _ in range(64):
        changed = False
        for name, fn in fns.items():
            env = environment(name, fn)
            nested = {id(m) for c in _walk(fn.children, True) if c.kind == "closure"
                      for m in _walk(c.children, True)}
            if name in returns:
                ret = returns[name]
                for n in _walk(fn.children, False):
                    if n.kind == "return" and n.children:
                        ret = _union(ret, value(n.children[0], env))
                if ret != returns[name]:
                    returns[name], changed = ret, True
            for n in _walk(fn.children, True):
                stores = []
                if n.kind == "record":
                    stores = [((n.value, field), expr) for field, expr in n.attrs.get("fields", {}).items()]
                elif n.kind == "assign" and n.children and n.children[0].kind == "member":
                    target = n.children[0]
                    stores = [((record_key(target.children[0]), target.value), n.children[1])]
                for key, expr in stores:
                    got = _union(fields[key], value(expr, {} if id(n) in nested else env))
                    if got != fields[key]:
                        fields[key], changed = got, True
                if not (n.kind == "call" and n.children and n.children[0].kind == "name"
                        and n.children[0].value in fns):
                    continue
                inside = id(n) in nested
                callee = n.children[0].value
                for i, arg in enumerate(n.children[1:]):
                    if (callee, i) not in params:
                        continue
                    got = _union(params[(callee, i)], None if inside else value(arg, env))
                    if got != params[(callee, i)]:
                        params[(callee, i)], changed = got, True
        if not changed:
            break
    else:
        return {}
    sites = {}
    for name, fn in fns.items():
        env = environment(name, fn)
        for n in _walk(fn.children, False):
            if n.kind == "call" and n.attrs.get("escaping_id") in calls and n.children[0].kind == "name":
                sites[n.attrs["escaping_id"]] = env.get(n.children[0].value)
    return sites


class Patched:
    """Replace one module attribute for a with block."""
    def __init__(self, module, name, replacement):
        self.module, self.name, self.replacement = module, name, replacement

    def __enter__(self):
        self.saved = getattr(self.module, self.name)
        setattr(self.module, self.name, self.replacement)
        return self.saved

    def __exit__(self, *_):
        setattr(self.module, self.name, self.saved)


def checked(source):
    _, _, checker, diagnostics = compile_source(source)
    return checker, [(d.code, d.message, d.token.line, d.token.col) for d in diagnostics]


class BodyNames(unittest.TestCase):
    def test_one_walk_finds_what_two_found(self):
        literals = [n for n in closures._nodes(parsed(LITERALS).children) if n.kind == "closure"]
        self.assertEqual(len(literals), 2)
        outer = max(literals, key=lambda n: len(list(closures._nodes(n.children))))
        for literal in literals:
            body = literal.children
            bound, read = closures.body_names(body)
            self.assertEqual(bound, closures.bound_names(body))
            self.assertEqual([id(n) for n in read], [id(n) for n in free_names(body)])
            bound, read = closures.body_names(body, into_literals=True)
            self.assertEqual(bound, closures.bound_names(body))
            self.assertEqual([id(n) for n in read], [id(n) for n in closures._nodes(body) if n.kind == "name"])
        bound, read = closures.body_names(outer.children)
        # Locals, loop variables, a payload, pattern fields and the nested literal's local are bound.
        self.assertEqual(bound, {"seen", "step", "amount", "n", "pair", "product"})
        names = [n.value for n in read]
        # The nested literal is read as its captures only: its parameters and local are not names of this body.
        self.assertEqual([n.kind for n in read if n.kind != "name"], ["capture", "capture"])
        self.assertNotIn("inner", names)
        self.assertNotIn("product", names)
        self.assertIn("inner", [n.value for n in closures.body_names(outer.children, into_literals=True)[1]])

    def test_uncaptured_name_is_reported_where_it_was(self):
        source = LITERALS.replace("fn [copy k, ref limit, ref action](acc, x)", "fn [ref action](acc, x)")
        _, diagnostics = checked(source)
        self.assertEqual([d[0] for d in diagnostics], ["E229"])
        # The first name the walk meets is the nested literal's capture of limit.
        self.assertEqual(diagnostics[0][1], "Closure uses limit without capturing it")
        self.assertEqual(diagnostics[0][2:], (21, 52))


class Templates(unittest.TestCase):
    def checker(self, reuse=None):
        return SimpleNamespace(program=parsed(TEMPLATES), _source_body_reuse=None, _analysis_reuse=reuse)

    def test_hosts_reach_the_same_fixed_point_with_one_walk_each(self):
        checker, walked = self.checker(), []
        summary = closures._body_summary
        with Patched(closures, "_body_summary", lambda fn: walked.append(fn.value) or summary(fn)):
            closures.collect_templates(checker)
        # third reaches the literal through two other generic hosts; sized takes a comptime usize, plain passes nothing on.
        self.assertEqual(list(checker.closure_templates), ["third", "second", "first", "each"])
        self.assertEqual(sorted(walked), ["first", "plain", "second", "third"])
        for name, template in checker.closure_templates.items():
            original = next(n for n in checker.program.children if n.value == name)
            self.assertIsNot(template, original)
            self.assertEqual(template, original)

    def test_only_cycles_reaching_a_template_are_copied(self):
        checker = self.checker()
        functions = {n.value: n for n in checker.program.children}
        token = functions["third"].token

        def call(name):
            return Node("call", token, children=[Node("name", token, name)])

        # third and second form a cycle reaching first. The recursive
        # plain function and the non-type generic sized are not hosts.
        functions["second"].children.append(call("third"))
        functions["plain"].children.extend([call("plain"), call("sized")])
        closures.collect_templates(checker)
        self.assertEqual(list(checker.closure_templates), ["third", "second", "first", "each"])
        functions["first"].children = [call("third")]
        closures.collect_templates(checker)
        self.assertEqual(list(checker.closure_templates), ["each"])

    def test_literal_finishes_the_host_walk(self):
        fn = next(n for n in self.checker().program.children if n.value == "first")
        visited = []
        nodes = closures._nodes

        def record(roots):
            for node in nodes(roots):
                visited.append(node.kind)
                yield node

        with Patched(closures, "_nodes", record):
            self.assertTrue(closures._body_summary(fn)[0])
        self.assertEqual(visited[-1], "closure")

    def test_must_check_names_bodies_that_make_or_call_a_specialisation(self):
        checker = self.checker(reuse=object())
        functions = {n.value: n for n in checker.program.children}
        self.assertFalse(closures.must_check(checker, functions["caller"]))  # no templates collected yet
        closures.collect_templates(checker)
        answers = {name: closures.must_check(checker, fn) for name, fn in functions.items()}
        self.assertEqual(answers, {"third": True, "second": True, "first": True, "sized": True, "plain": False,
                                   "each": False, "caller": True, "other": False})
        for held in ("_source_body_reuse", "_analysis_reuse"):
            other = self.checker()
            closures.collect_templates(other)
            setattr(other, held, object())
            self.assertTrue(closures.must_check(other, functions["caller"]))

    def test_a_checker_with_nothing_to_reuse_is_not_searched(self):
        checker, walks = self.checker(), []
        closures.collect_templates(checker)
        nodes = closures._nodes
        with Patched(closures, "_nodes", lambda roots: walks.append(roots) or nodes(roots)):
            answers = {closures.must_check(checker, fn) for fn in checker.program.children}
        self.assertEqual(answers, {False})
        self.assertEqual(walks, [])


class Specialisations(unittest.TestCase):
    def walks(self, source):
        """Compile, counting the walks each specialise_call starts itself."""
        counts, active = [], []
        nodes, specialise = closures._nodes, closures.specialise_call

        def counting_nodes(roots):
            if active: counts[-1] += 1
            return nodes(roots)

        def counting_specialise(checker, n, expected=None):
            counts.append(0)
            active.append(n)
            try: return specialise(checker, n, expected)
            finally: active.pop()

        with Patched(closures, "_nodes", counting_nodes), Patched(closures, "specialise_call", counting_specialise):
            checker, diagnostics = checked(source)
        return checker, diagnostics, counts

    def test_a_valid_clone_is_walked_once(self):
        checker, diagnostics, counts = self.walks(FORWARDED)
        self.assertEqual(diagnostics, [])
        # inner(f) in the template is only checked; then outer for the literal and inner for the
        # literal that forwards it: one walk of each clone.
        self.assertEqual(counts, [0, 1, 1])
        self.assertEqual(sorted(n.value for n in checker.program.children if "closure" in str(n.value)),
                         ["closure1__main", "inner__closure2", "outer__closure1"])

    def test_generic_clone_reuses_its_body_walk_for_simple_type_operands(self):
        source = """fn apply(comptime T: Type, x: T, f: ref fn(T) -> T) -> T {
    let value: T = x
    return f(value)
}
fn main() { print(apply(i32, 3, fn (x) { return x + 1 })) }
"""
        checker, diagnostics, counts = self.walks(source)
        self.assertEqual(diagnostics, [])
        self.assertEqual(counts, [1])
        fn = checker.functions["apply__closure1"]
        self.assertEqual(fn.attrs["return"], Ty("i32"))
        self.assertEqual(fn.children[0].attrs["type"], Ty("i32"))
        forwarded = """fn pass(comptime T: Type, x: T) -> T { return x }
""" + source.replace("f(value)", "f(pass(T, value))")
        checker, diagnostics, counts = self.walks(forwarded)
        self.assertEqual(diagnostics, [])
        self.assertEqual(counts, [1])
        fn = checker.functions["apply__closure1"]
        self.assertNotIn("T", [node.value for node in closures._nodes(fn.children) if node.kind == "name"])

    def test_compound_and_shared_type_operands_require_a_new_walk(self):
        checker = SimpleNamespace(substitute=lambda ty, mapping: ty)
        for shared in (False, True):
            spec = parsed("fn example() { do_it(T, T) }").children[0]
            args = spec.children[0].children[0].children
            if shared: args[2] = args[1]
            concrete = Ty("i32") if shared else Ty("buffer", Ty("u8"))
            self.assertIsNone(closures._instantiate(checker, spec, {"T": concrete}))
            self.assertEqual(args[1].kind, "name" if shared else "call")

    def test_sort_by_clones_match_fresh_body_walks(self):
        source = """import "core:sort_by"
type Row { start: usize }
fn order(rows: mut []Row, names: [8]u8) {
    sort_by.unstable(Row, mut rows, fn [ref names](a, b) { return names[a.start] < names[b.start] })
}
"""
        instantiate, reused = closures._instantiate, []

        def compare(checker, spec, mapping):
            nodes = instantiate(checker, spec, mapping)
            if nodes is not None:
                reused.append(spec.value)
                self.assertEqual(list(map(id, nodes)), list(map(id, closures._nodes(spec.children))))
                # The rewrite consumes the instantiated body just once,
                # even when quick_sort forwards the captured comparator.
                return iter(nodes)

        with Patched(closures, "_instantiate", compare):
            _, diagnostics = checked(source)
        self.assertEqual(diagnostics, [])
        self.assertTrue(any("quick_sort" in name for name in reused))

    def test_imported_sort_rechecks_changed_capture_and_recovers(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.incremental.module_store import ModuleStore

        source = """import "core:sort_by"
type Row { start: usize }
fn order(rows: mut []Row, names: [8]u8) {
    sort_by.unstable(Row, mut rows, fn [ref names](a, b) { return names[a.start] < names[b.start] })
}
fn main() {}
"""
        with TemporaryDirectory() as folder:
            entry = Path(folder).resolve() / "main.crk"
            store = ModuleStore(entry)
            reverse = source.replace(" < ", " > ")
            invalid = reverse.replace("ref names", "ref missing")
            for text in (source, reverse, invalid, source):
                entry.write_text(text)
                result = store.check()
                loader = ModuleLoader()
                _, fresh = loader.check(loader.discover(entry))
                self.assertEqual(result.diagnostics, fresh)
                self.assertEqual([d.code for d in fresh], ["E235"] if text == invalid else [])
                if text == reverse:
                    self.assertEqual(result.modules, [str(entry)])

    def test_generic_field_calls_preserve_capture_names_and_overlap_diagnostics(self):
        source = """type Pair(comptime T: Type) { left: T, right: T }
fn identity(comptime T: Type, x: T) -> T { return x }
fn relay(comptime T: Type, x: T, f: ref fn(T) -> T) -> T { return f(x) }
fn apply(comptime T: Type, pair: Pair(T), f: ref fn(T) -> T) -> Pair(T) {
    let f__bias = pair.left
    return Pair(T) { left: relay(T, f__bias, f), right: f(identity(T, pair.right)) }
}
fn main() {
    let bias: i32 = 3
    mut count: i32 = 0
    let offsets = [2]i32 { 4, 5 }
    let input = Pair(i32) { left: 1, right: 2 }
    let result = apply(i32, input, fn [copy bias, mut count, ref offsets](x) {
        count += 1
        return x + bias + offsets[0]
    })
    print(result.left, result.right, count)
}
"""
        instantiate = closures._instantiate

        def fresh(checker, spec, mapping):
            # Before traversal reuse the return type was substituted again,
            # then the rewrite always started a new walk of the body.
            result = spec.attrs["return"]
            instantiate(checker, spec, mapping)
            spec.attrs["return"] = checker.substitute(result, mapping)
            return None

        def compare(checker, spec, mapping):
            nodes = instantiate(checker, spec, mapping)
            self.assertIsNotNone(nodes)
            self.assertEqual(list(map(id, nodes)), list(map(id, closures._nodes(spec.children))))
            seen.append(spec.value)
            return nodes

        for nested, codes in (("identity(T, pair.right)", []), ("f(pair.right)", ["E112"])):
            with self.subTest(nested=nested):
                text = source.replace("identity(T, pair.right)", nested)
                with Patched(closures, "_instantiate", fresh):
                    baseline, expected = checked(text)
                seen = []
                with Patched(closures, "_instantiate", compare):
                    actual, diagnostics = checked(text)
                self.assertEqual([code for code, *_ in diagnostics], codes)
                self.assertEqual(diagnostics, expected)
                self.assertEqual(actual.program.children, baseline.program.children)
                self.assertEqual(seen, ["apply__closure1", "relay__closure2"])
                params = actual.functions[seen[0]].attrs["params"]
                self.assertEqual([p.value for p in params], ["pair", "f__bias_", "f__count", "f__offsets"])

    def test_the_second_walk_changes_nothing_for_a_valid_clone(self):
        expected, _, _ = self.walks(FORWARDED)
        with Patched(closures, "_fresh_names", lambda targets: set(targets)):
            checker, diagnostics, counts = self.walks(FORWARDED)
        self.assertEqual(diagnostics, [])
        self.assertEqual(counts, [0, 2, 2])
        self.assertEqual(checker.program.children, expected.program.children)

    def test_a_stored_parameter_is_still_reported(self):
        _, diagnostics, counts = self.walks(STORED)
        self.assertEqual(diagnostics, [("E233", "ref fn parameter f can only be called", 3, 13)])
        self.assertEqual(counts, [2])

    def test_a_parameter_named_like_a_written_name_takes_the_second_walk(self):
        # As before this change, the forwarding literal's own arg0 is read as the parameter (E233).
        _, diagnostics, counts = self.walks(FORWARDED.replace("f: ref fn(i32) -> i32) -> i32 { return inner(f) + f(1)",
                                                              "arg0: ref fn(i32) -> i32) -> i32 { return inner(arg0) + arg0(1)"))
        self.assertEqual(diagnostics, [("E233", "ref fn parameter arg0 can only be called", 2, 58)])
        self.assertEqual(counts, [0, 2])

    def test_fresh_names_cover_what_a_clone_gains(self):
        want = Ty("fn", Ty("i32"), None, (Ty("i32"), Ty("i32")))
        targets = {"f": ("closure1__main", [("f__k", "copy"), ("f__total", "mut")], want), "g": ("is_even", [], want)}
        self.assertEqual(closures._fresh_names(targets),
                         {"closure1__main", "f__k", "f__total", "is_even", "arg0", "arg1"})


class Escaping(unittest.TestCase):
    def test_literal_sets_match_the_walk_per_round(self):
        seen = []
        literal_sets = closures_escaping.literal_sets

        def both(probe):
            before = literal_sets_by_rounds(probe)
            after = literal_sets(probe)
            seen.append((before, after))
            return after

        with Patched(closures_escaping, "literal_sets", both):
            checker, diagnostics = checked(FLOW)
        self.assertEqual(diagnostics, [])
        (before, after), = seen
        self.assertEqual(after, before)
        self.assertEqual(list(after), list(before))
        # A value returned through a second function, a ref parameter, a local and a field read.
        self.assertEqual(len(after), 4)
        self.assertTrue(any(found for found in after.values()))
        self.assertEqual(sorted(n.value for n in checker.program.children if "_only_" in str(n.value)),
                         ["closure_call_0_only_0", "closure_call_0_only_1", "closure_call_0_only_2_3"])

    def test_each_function_is_walked_a_fixed_number_of_times(self):
        walks = []
        walk = closures_escaping._walk

        def counting(roots, into_closures):
            walks.append(1)
            return walk(roots, into_closures)

        def top_level(source):
            del walks[:]
            literal_sets = closures_escaping.literal_sets
            started = []

            def measured(probe):
                del walks[:]
                result = literal_sets(probe)
                started.append((len(walks), sum(fn.kind == "fn" for fn in probe.program.children)))
                return result

            with Patched(closures_escaping, "_walk", counting), Patched(closures_escaping, "literal_sets", measured):
                _, diagnostics = checked(source)
            self.assertEqual(diagnostics, [])
            return started[0]

        calls, functions = top_level(FLOW)
        # _walk recurses, so a count grows with the tree; what must not grow is the count per round.
        longer = FLOW.replace("fn through(", "fn unused(space: mut Arena) -> mem.ArenaError!own fn(i32) -> i32 "
                              "{ return try again(mut space, 1) }\nfn through(")
        more_calls, more_functions = top_level(longer)
        self.assertEqual(more_functions, functions + 1)
        self.assertLess(more_calls - calls, calls)

    def test_copies_are_reported_in_the_order_of_the_walk(self):
        _, diagnostics = checked(COPIES)
        self.assertEqual(diagnostics, [("E160", "Using f would copy an owning closure", 8, 13),
                                       ("E160", "Using f would copy an owning closure", 7, 13)])

    def test_no_call_keeps_its_probe_id(self):
        checker, diagnostics = checked(FLOW)
        self.assertEqual(diagnostics, [])
        left = [n for n in closures_escaping.nodes(checker.program.children) if "escaping_id" in n.attrs]
        self.assertEqual(left, [])


if __name__ == "__main__":
    unittest.main()
