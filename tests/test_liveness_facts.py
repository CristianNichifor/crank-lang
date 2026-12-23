"""Liveness facts and automatic drops equal a direct restatement of their equations.

The pass records operand bindings while it resolves names, edits ordered lists
in place and reads each root once.
Random structured programs compare all of that with the plain computation.
"""
import copy
import random
import unittest
from types import SimpleNamespace

from crank_lang.frontend.frontend import Node, Ty, expression_children
from crank_lang.semantics.liveness import analyze_liveness, effective_live, insert_last_use_drops, live_block, uses
from tests.test_arch_ownership_liveness_facts import ACCEPTED, compiled, plain_drops, plain_live_block, statements

INT = Ty("i32")
OWNER = Ty("buffer", INT)
FACTS = ("live_before", "live_after", "deferred_live")
AT = next(iter(compiled("fn main() {}\n").functions.values())).token


class Programs:
    """Random bodies of the statement forms that liveness distinguishes."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.line = 0

    def node(self, kind, value=None, children=(), **attrs):
        self.line += 1
        token = copy.copy(AT)
        token.line = self.line
        return Node(kind, token, value, list(children), attrs)

    def name(self):
        # Few names, so that shadowing, unknown names and `context` are common.
        return self.random.choice(["a", "b", "c", "d", "e", "context", "unknown"])

    def expression(self, depth=2):
        choice = self.random.random()
        if depth == 0 or choice < .45:
            return self.node("name", self.name())
        if choice < .55:
            return self.node("number", "1")
        if choice < .8:
            callee = self.random.choice(["f", "size_of", "native_allocator"])
            return self.node("call", None, [self.node("name", callee),
                                            *(self.expression(depth - 1) for _ in range(self.random.randrange(3)))])
        if choice < .9:
            return self.node("record", "R", fields={k: self.expression(depth - 1) for k in "xy"})
        return self.node("binary", "+", [self.expression(depth - 1), self.expression(depth - 1)])

    def body(self, depth, labels=()):
        return [self.statement(depth, labels) for _ in range(self.random.randrange(1, 6))]

    def statement(self, depth, labels):
        ty = self.random.choice([INT, OWNER])
        forms = ["bind", "bind", "assign", "expr", "expr", "defer", "return", "destructure"]
        if labels:
            forms += ["break", "continue"]
        if depth:
            forms += ["if", "if", "for", "while", "while", "with", "unsafe"]
        kind = self.random.choice(forms)
        if kind == "bind":
            alias = {"borrow_alias": True} if self.random.random() < .2 else {}
            return self.node(kind, self.name(), [self.expression()], resolved=ty, **alias)
        if kind == "destructure":
            parts = [self.node("bind", n, resolved=self.random.choice([INT, OWNER])) for n in ("a", "e")]
            return self.node(kind, None, [self.expression()], bindings=parts)
        if kind in {"break", "continue"}:
            return self.node(kind, self.random.choice([None, self.random.choice(labels)]))
        if kind == "if":
            other = self.body(depth - 1, labels) if self.random.random() < .5 else []
            return self.node(kind, None, [self.expression()], body=self.body(depth - 1, labels), **{"else": other})
        if kind in {"for", "while"}:
            label = self.random.choice([None, f"l{len(labels)}"])
            operand = self.expression()
            operand.attrs["resolved"] = Ty("slice", INT)
            return self.node(kind, "a", [operand], label=label, body=self.body(depth - 1, (*labels, label)))
        if kind in {"with", "unsafe"}:
            return self.node(kind, None, [self.expression()], body=self.body(depth - 1, labels))
        return self.node(kind, None, [self.expression()])

    def ir(self, functions=2):
        made = {}
        for index in range(functions):
            params = [self.node("param", n, type=self.random.choice([INT, OWNER]), mutable=False) for n in "ab"]
            made[f"f{index}"] = self.node("fn", f"f{index}", self.body(3), params=params,
                                          function_instance_id=("test", index))
        return SimpleNamespace(functions=made, records={}, analysis_stats={}, binding_info={})


def plain_bindings(ir):
    """Name resolution alone: one walk, a copied scope for every block."""
    count = 0

    def declare(node, env):
        nonlocal count
        node.attrs["binding"] = env[node.value] = count
        count += 1

    def expression(node, env):
        if node.kind == "name" and node.value != "context" and node.value in env:
            node.attrs["binding"] = env[node.value]
        for child in expression_children(node):
            expression(child, env)

    def block(body, env):
        env = dict(env)
        for node in body:
            for child in node.children:
                expression(child, env)
            if node.kind == "bind":
                declare(node, env)
            elif node.kind == "destructure":
                for part in node.attrs["bindings"]:
                    declare(part, env)
            elif node.kind == "for":
                inner = dict(env)
                declare(node, inner)
                block(node.attrs["body"], inner)
            else:
                for key in ("body", "else"):
                    block(node.attrs.get(key, ()), env)

    for function in ir.functions.values():
        env = {}
        for parameter in function.attrs["params"]:
            declare(parameter, env)
        block(function.children, env)


def plain_analysis(ir):
    plain_bindings(ir)
    for function in ir.functions.values():
        plain_live_block(function.children)


def every_node(ir):
    pending = list(ir.functions.values())
    for node in pending:
        yield node
        pending.extend(node.children)
        for key in ("params", "bindings", "body", "else"):
            pending.extend(node.attrs.get(key, ()))
        pending.extend(node.attrs.get("fields", {}).values())


def written(ir):
    return [(node.kind, node.value, node.attrs.get("binding"), *(node.attrs.get(key) for key in FACTS))
            for node in every_node(ir)]


class LivenessFactsTests(unittest.TestCase):
    def test_random_programs_get_the_plain_facts(self):
        kinds = set()
        for seed in range(250):
            ir = Programs(seed).ir()
            plain = copy.deepcopy(ir)
            analyze_liveness(ir)
            plain_analysis(plain)
            self.assertEqual(written(ir), written(plain), seed)
            kinds.update(node.kind for fn in ir.functions.values() for node in statements(fn.children))
            # Standalone, as the verifiers call it on a copy that already has bindings.
            for name, function in ir.functions.items():
                again = copy.deepcopy(function.children)
                self.assertEqual(live_block(again), plain_live_block(plain.functions[name].children), seed)
        self.assertLessEqual({"if", "for", "while", "with", "unsafe", "defer", "return", "break", "continue",
                              "bind", "destructure", "expr"}, kinds)

    def test_stable_identities_keep_the_facts_in_numeric_order(self):
        for seed in range(40):
            ir, plain = Programs(seed).ir(), Programs(seed).ir()
            analyze_liveness(ir, stable=True)
            plain_analysis(plain)
            number = {identity: index for index, identity in enumerate(ir.binding_info)}
            for mine, theirs in zip(every_node(ir), every_node(plain), strict=True):
                for key in FACTS:
                    if key in theirs.attrs:
                        self.assertEqual(mine.attrs[key], sorted(mine.attrs[key]))
                        self.assertEqual({number[i] for i in mine.attrs[key]}, set(theirs.attrs[key]))

    def test_every_fact_is_a_list_of_its_own(self):
        ir = Programs(3).ir()
        analyze_liveness(ir)
        facts = [node.attrs[key] for node in every_node(ir) for key in FACTS if key in node.attrs]
        self.assertTrue(facts)
        self.assertTrue(all(type(fact) is list for fact in facts))
        self.assertEqual(len({id(fact) for fact in facts}), len(facts))

    def test_a_node_reached_twice_uses_its_last_binding(self):
        # The recorded operands of the first statement are out of date once the
        # same name node is resolved again in another scope.
        make = Programs(0)
        def program():
            shared = make.node("name", "a")
            body = [make.node("bind", "a", [make.node("number", "1")], resolved=INT), make.node("expr", None, [shared]),
                    make.node("bind", "a", [make.node("number", "2")], resolved=INT), make.node("expr", None, [shared])]
            fn = make.node("fn", "f", body, params=[])
            return SimpleNamespace(functions={"f": fn}, records={}, analysis_stats={}, binding_info={})
        ir, plain = program(), program()
        analyze_liveness(ir)
        plain_analysis(plain)
        self.assertEqual(written(ir), written(plain))
        self.assertEqual(ir.functions["f"].children[1].attrs["live_before"], [1])

    def test_a_node_resolved_only_the_second_time_is_read_both_times(self):
        make = Programs(0)
        def program():
            shared = make.node("name", "a")
            body = [make.node("expr", None, [shared]), make.node("bind", "a", [make.node("number", "1")], resolved=INT),
                    make.node("expr", None, [shared])]
            fn = make.node("fn", "f", body, params=[])
            return SimpleNamespace(functions={"f": fn}, records={}, analysis_stats={}, binding_info={})
        ir, plain = program(), program()
        analyze_liveness(ir)
        plain_analysis(plain)
        self.assertEqual(written(ir), written(plain))
        self.assertEqual(ir.functions["f"].children[0].attrs["live_before"], [0])

    def test_a_binding_this_pass_does_not_resolve_is_still_read(self):
        for seed in range(30):
            ir = Programs(seed).ir()
            for node in every_node(ir):
                if node.kind == "name" and node.value in {"unknown", "context"}:
                    node.attrs["binding"] = 1000
            plain = copy.deepcopy(ir)
            analyze_liveness(ir)
            plain_analysis(plain)
            self.assertEqual(written(ir), written(plain), seed)

    def test_a_binding_kept_by_a_defer_survives_its_declaration(self):
        # Resolved source cannot bind an identity again; the equations still keep it.
        make = Programs(0)
        for parts in ({"binding": 0}, {"bindings": [make.node("bind", "a", binding=0), make.node("bind", "b", binding=1)]}):
            body = [make.node("defer", None, [make.node("name", "a", binding=0)]),
                    make.node("bind" if "binding" in parts else "destructure", "a", **parts),
                    make.node("expr", None, [make.node("name", "b", binding=1)])]
            plain = copy.deepcopy(body)
            self.assertEqual(live_block(body), plain_live_block(plain))
            self.assertEqual([[n.attrs[k] for k in FACTS] for n in body], [[n.attrs[k] for k in FACTS] for n in plain])
            self.assertIn(0, body[1].attrs["live_before"])

    def nested_loops(self, depth):
        make = Programs(0)
        body = [make.node("expr", None, [make.node("name", None, binding=depth)])]
        for level in reversed(range(depth)):
            read = make.node("expr", None, [make.node("name", None, binding=level)])
            body = [make.node("while", None, [make.node("number", "1")], label=None, body=[read, *body])]
        return body

    def test_nested_loops_reach_the_plain_fixed_point(self):
        for depth in range(1, 8):
            mine, plain = self.nested_loops(depth), self.nested_loops(depth)
            self.assertEqual(live_block(mine), plain_live_block(plain))
            self.assertEqual([[n.attrs[k] for k in FACTS] for n in statements(mine)],
                             [[n.attrs[k] for k in FACTS] for n in statements(plain)])
            # A read at the top of the body is live again after its last statement.
            self.assertIn(0, mine[0].attrs["body"][-1].attrs["live_after"])

    def test_random_origins_give_the_plain_closure_and_drops(self):
        dropped = 0
        for seed in range(200):
            ir = Programs(seed).ir()
            analyze_liveness(ir)
            pick = random.Random(seed)
            known = list(ir.binding_info)
            for info in ir.binding_info.values():  # cycles, self-references and sentinels included
                if pick.random() < .4:
                    info["origins"] = set(pick.sample([*known, -1, -2], min(2, len(known))))
                if pick.random() < .2:
                    info["arena_roots"] = {pick.choice(known)}
            for node in every_node(ir):
                if "live_after" in node.attrs and pick.random() < .1:
                    node.attrs["task_keeps"] = {pick.choice([*known, -1])}
            for start in known:
                reached, grown = {start}, True
                while grown:
                    more = {r for i in reached if i >= 0 for key in ("origins", "arena_roots")
                            for r in ir.binding_info[i].get(key, ())}
                    grown = not more <= reached
                    reached |= more
                self.assertEqual(effective_live(ir, [start]), reached)
            expected = []
            for function in ir.functions.values():
                owners = [p.attrs["binding"] for p in function.attrs["params"] if p.attrs["type"] == OWNER]
                expected.append(plain_drops(ir, function.children, owners))
            planned = []
            insert_last_use_drops(ir, record=lambda node, identity: planned.append(identity))
            actual = [[(n.token.line, n.token.col, n.value) for n in statements(fn.children) if n.kind == "drop"]
                      for fn in ir.functions.values()]
            self.assertEqual(actual, expected, seed)
            self.assertEqual(ir.analysis_stats["last_use_drops"], len(planned))
            dropped += len(planned)
        self.assertGreater(dropped, 200)

    def test_a_missing_binding_is_an_error_without_a_pending_owner(self):
        make = Programs(0)
        def program(info, live):
            node = make.node("expr", None, live_after=live, deferred_live=[])
            fn = make.node("fn", "f", [node], params=[])
            return SimpleNamespace(functions={"f": fn}, records={}, analysis_stats={}, binding_info=info)
        for info, live in (({}, [7]), ({0: {"origins": {7}}}, [0]), ({0: {"arena_roots": {7}}}, [0])):
            with self.subTest(live=live, info=info):
                with self.assertRaises(KeyError):
                    insert_last_use_drops(program(info, live))
                with self.assertRaises(KeyError):
                    effective_live(program(info, live), live)
        insert_last_use_drops(program({0: {"origins": {-1}}}, [0]))  # a sentinel has no entry

    def test_source_program_keeps_its_facts(self):
        ir = compiled(ACCEPTED)
        for name, function in ir.functions.items():
            mine, plain = copy.deepcopy(function.children), copy.deepcopy(function.children)
            self.assertEqual(live_block(mine), plain_live_block(plain), name)
            self.assertEqual([[n.attrs[k] for k in FACTS] for n in statements(mine)],
                             [[n.attrs[k] for k in FACTS] for n in statements(plain)], name)


if __name__ == "__main__":
    unittest.main()
