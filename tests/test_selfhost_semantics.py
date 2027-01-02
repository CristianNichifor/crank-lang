"""The bounded worker must match Python binding identities, types and first errors."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.integer_types import INTEGER_TYPES
from crank_lang.interpreter.runtime import Interpreter
from tools.checks import selfhost_semantics as semantics
from tools.checks.conformance import checked
from tools.checks.selfhost_semantic_cases import CASES


class SemanticDriverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.driver = semantics.ROOT / "selfhost/checker-driver.crk"
        cls.program = checked(cls.driver)

    def reply(self, data):
        lines = []
        result = Interpreter(self.program, lines.append, input_reader=BytesIO(data).read, limit=500_000).run()
        self.assertIsNone(result.error)
        self.assertEqual(result.value, 0)
        return ("\n".join(lines) + "\n").encode("ascii")

    def test_interpreted_driver_matches_the_pinned_outcomes(self):
        def run_driver(path, data, check):
            self.assertEqual(path, self.driver)
            return check(self.reply(data))

        with patch.object(semantics, "run_driver", run_driver):
            report = semantics.inventory(self.driver, CASES)
        self.assertEqual(report["errors"], [])

    def test_first_error_when_a_literal_subtree_needs_context(self):
        # The reference may check the other operand first to obtain the
        # type of a literal expression. Pin the diagnostic token as well.
        for expression, code, token in (
            ("1 + 2147483648 + missing", "E101", "missing"),
            ("2147483648 + (true + a)", "E103", "a"),
            ("2147483648 and missing", "E101", "missing"),
            ("1 / 0 + (true + 1)", "E103", "1"),
            ("a + (2147483647 + 1)", "E382", "+"),
        ):
            with self.subTest(expression=expression):
                source = f"fn f(a: i32) -> i32 {{ return {expression} }}"
                data = source.encode()
                start = data.rindex(token.encode())
                report = semantics.compare(source, self.reply(data))
                self.assertEqual(report["status"], "diagnostic_match", report)
                self.assertEqual(report["worker"], dict(code=code, span=[start, start + len(token)]))

    def test_operand_sources_survive_contextual_literal_checks(self):
        for expression in ("1 + 2 + a", "1 + (a + a)", "a / 0", "a % (1 - 1)"):
            with self.subTest(expression=expression):
                source = f"fn f(a: i32) -> i32 {{ return {expression} }}"
                report = semantics.compare(source, self.reply(source.encode()))
                self.assertEqual(report["status"], "match", report)

    def test_else_if_chain_does_not_consume_one_scope_per_arm(self):
        # A chain can be longer than the nesting budget. Each condition
        # refers to the same parameter and every path returns.
        arms = " else ".join(f"if gate {{ return {i} }}" for i in range(25))
        source = "fn choose(gate:bool) -> i32 { " + arms + " else { return 25 } }"
        report = semantics.compare(source, self.reply(source.encode()))
        self.assertEqual(report["status"], "match", report)
        self.assertEqual(len(report["worker"]["flow"]), 51)
        self.assertEqual(len(report["worker"]["uses"]), 25)

    def test_unsupported_statement_after_a_bad_branch_suppresses_partial_results(self):
        source = b"fn f(flag:bool) -> i32 { if flag { return missing } mut value = 0 value &= 1 return value }"
        reply = self.reply(source)
        self.assertEqual(reply.split()[0], b"UNSUPPORTED")
        self.assertEqual(len(reply.splitlines()), 1)

    def test_calls_resolve_before_shadowing_and_after_scope_exit(self):
        source = ("fn run(x:i32, flag:bool) -> i32 { "
                  "if flag { let next = next(x) return next } return next(x) }\n"
                  "fn // π\n next(n:i32) -> i32 { return n + 1 }")
        data = source.encode()
        report = semantics.compare(source, self.reply(data))
        self.assertEqual(report["status"], "match", report)
        declaration = data.rindex(b"next")
        self.assertEqual([call["declaration"] for call in report["worker"]["calls"]],
                         [[declaration, declaration + 4]] * 2)
        local = data.index(b"next")
        self.assertIn([local, local + 4], [use["declaration"] for use in report["worker"]["uses"]])

    def test_nested_calls_do_not_mix_sibling_arguments(self):
        source = ("fn f(x:i32) -> i32 { return choose(next(x), valid(next(x))) } "
                  "fn choose(n:i32,b:bool) -> i32 { if b {return n} return 0 } "
                  "fn next(n:i32) -> i32 {return n + 1} fn valid(n:i32) -> bool {return n > 0}")
        report = semantics.compare(source, self.reply(source.encode()))
        self.assertEqual(report["status"], "match", report)
        first, second, valid, choose = report["worker"]["calls"]
        self.assertEqual(valid["arguments"], [dict(span=second["call"], type="i32")])
        self.assertEqual(choose["arguments"], [dict(span=first["call"], type="i32"),
                                                dict(span=valid["call"], type="bool")])

    def test_array_call_assignment_and_return_require_all_shapes_and_sources(self):
        source = ("fn f(a:[2]i32)->[2]i32{mut b=a b=echo(a) return b} "
                  "fn echo(c:[2]i32)->[2]i32{return c}")
        rows = self.reply(source.encode()).decode().splitlines()
        report = semantics.compare(source, ("\n".join(rows) + "\n").encode())
        self.assertEqual(report["status"], "match", report)
        facts = report["worker"]
        first, arg, update, ret, other = facts["arrays"]
        call, = facts["calls"]
        assignment, = facts["assignments"]
        self.assertEqual(first["source"], arg["source"])
        self.assertEqual(arg["declaration"], call["call"])
        self.assertEqual(update["initializer"], "call")
        self.assertEqual(update["declaration"], assignment["operator"])
        self.assertEqual(update["expression"], call["call"])
        self.assertEqual(assignment["declaration"], first["declaration"])
        self.assertEqual(ret["source"], first["declaration"])
        self.assertEqual(other["source"], facts["signatures"][1]["parameters"][0]["span"])
        for i, row in enumerate(rows):
            if "i32" in row:
                with self.subTest(row=i):
                    changed = rows.copy()
                    changed[i] = row.replace("i32", "bool")
                    self.assertEqual(semantics.compare(source, "\n".join(changed).encode())["status"], "mismatch")

    def test_loop_local_shadowing_resolves_before_and_after_the_write(self):
        source = ("fn count(stop:i32) -> i32 { mut n = 0 while n < stop { "
                  "n += 1 mut n = n n = n + 1 } n += 2 return n }")
        data = source.encode()
        report = semantics.compare(source, self.reply(data))
        self.assertEqual(report["status"], "match", report)
        facts = report["worker"]
        outer, inner = (item["declaration"] for item in facts["mutables"])
        self.assertEqual([item["declaration"] for item in facts["assignments"]], [outer, inner, outer])
        self.assertEqual([item["declaration"] for item in facts["uses"]
                          if data[slice(*item["use"])] == b"n"],
                         [outer, outer, outer, inner, inner, outer, outer])

    def test_literal_endless_loop_prevents_fallthrough_but_still_checks_later_code(self):
        source = "fn f(flag:bool) -> i32 { if flag { while true {} } else { return 1 } }"
        self.assertEqual(semantics.compare(source, self.reply(source.encode()))["status"], "match")
        for tail, code in (("return absent", "E101"), ("return false", "E103")):
            with self.subTest(tail=tail):
                source = f"fn f() -> i32 {{ while true {{}} {tail} }}"
                report = semantics.compare(source, self.reply(source.encode()))
                self.assertEqual(report["status"], "diagnostic_match", report)
                self.assertEqual(report["worker"]["code"], code)

    def test_bounds_remain_runtime_checks_for_well_typed_indices(self):
        for index in ("2", "-1"):
            with self.subTest(index=index):
                source = f"fn f() -> i32 {{ let x = [2]i32 {{ 1, 2 }} return x[{index}] }}"
                report = semantics.compare(source, self.reply(source.encode()))
                self.assertEqual(report["status"], "match", report)
                self.assertEqual(report["worker"]["indices"][0]["length"], 2)

    def test_integer_type_names_are_never_unresolved_locals(self):
        for name in INTEGER_TYPES:
            with self.subTest(name=name):
                prefix = b"fn f() -> i32 { return "
                data = prefix + name.encode("ascii") + b" }"
                start = len(prefix)
                self.assertEqual(self.reply(data), f"UNSUPPORTED {start} {start + len(name)}\n".encode())

    def test_syntax_errors_do_not_become_semantic_diagnostics(self):
        # Both lexer failures with direct byte coordinates and token-indexed
        # parser failures must skip resolution, even after an unknown name.
        prefix = b"fn f() -> i32 { return missing "
        for suffix in (b"\xff", b")"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.reply(prefix + suffix),
                                 f"UNSUPPORTED {len(prefix)} {len(prefix) + 1}\n".encode())



class SemanticComparisonTests(unittest.TestCase):
    def test_inference_and_separate_bindings_use_utf8_byte_offsets(self):
        source = ("// π🙂\r\nfn one(p:i32) -> i32 { let n = p return n }\n"
                  "fn two(p:i32) -> i32 { let n:i32 = p return n }")
        data = source.encode()
        facts, rows, returns, signatures = [], [], [], []
        for start in (data.index(b"fn one"), data.index(b"fn two")):
            parameter = data.index(b"p:", start)
            signatures.extend([f"{start+3} {start+6} i32 1", f"{parameter} {parameter+1} i32"])
            local = data.index(b"let n", start) + 4
            argument = data.index(b"= p", start) + 2
            result = data.index(b"return n", start) + 7
            returns.append(f"return {result - 7} {result - 1} {result} {result + 1} i32")
            for use, declaration in ((argument, parameter), (result, local)):
                rows.append(f"{use} {use + 1} {declaration} {declaration + 1} i32")
                facts.append(dict(use=[use, use + 1], declaration=[declaration, declaration + 1], type="i32"))
        self.assertEqual(semantics.reference(source)["uses"], facts)

        def reply(items):
            return (f"OK {len(items)} 0 2 2 0 0 0 0 0 0\n" + "\n".join(items + returns + signatures)).encode()

        self.assertEqual(semantics.compare(source, reply(rows))["status"], "match")
        for changed in (rows[:-1], rows[::-1], rows + rows[:1], [rows[0].replace("i32", "u32"), *rows[1:]],
                        [*rows[:3], " ".join(rows[3].split()[:2] + rows[1].split()[2:])]):
            with self.subTest(rows=changed):
                self.assertEqual(semantics.compare(source, reply(changed))["status"], "mismatch")

    def test_typed_literals_and_binary_operand_roots_in_postorder(self):
        source = "// π\nfn f() -> bool { return 1 + 2 * 3 <= 4 }"
        data = source.encode()

        def span(token):
            start = data.index(token.encode(), data.index(b"return"))
            return f"{start} {start + len(token)}"

        rows = [f"{span(number)} i32" for number in ("1", "2", "3")]
        rows.extend([
            f"{span('*')} {span('2')} {span('3')} i32",
            f"{span('+')} {span('1')} {span('*')} i32",
            f"{span('4')} i32",
            f"{span('<=')} {span('+')} {span('4')} bool",
        ])

        def check(lines):
            flow = f"return {span('return')} {span('<=')} bool"
            reply = (f"OK 0 {len(lines)} 1 1 0 0 0 0 0 0\n" + "\n".join(lines + [flow, "9 10 bool 0"])).encode()
            return semantics.compare(source, reply)["status"]

        self.assertEqual(check(rows), "match")
        wrong_right = rows[4].replace(span("*"), span("2"))
        for bad in (rows[1:], rows[::-1], [rows[0].replace("i32", "bool"), *rows[1:]],
                    [*rows[:4], wrong_right, *rows[5:]], [*rows[:-1], rows[-1].replace("bool", "i32")]):
            with self.subTest(rows=bad):
                self.assertEqual(check(bad), "mismatch")

    def test_branch_local_shadowing_resolves_outer_initializer_and_sibling(self):
        source = ("// é\nfn f(x:i32, flag:bool) -> i32 { if flag { let x = x + 1 "
                  "if x == 2 { return x } } else { return x } return x }")
        data = source.encode()
        facts = semantics.reference(source)
        outer, inner = data.index(b"x:"), data.index(b"x =")
        targets = [use["declaration"][0] for use in facts["uses"] if use["type"] == "i32"]
        self.assertEqual(targets, [outer, inner, inner, outer, outer])
        self.assertEqual([data[slice(*entry["expression"])] for entry in facts["flow"]],
                         [b"flag", b"==", b"x", b"x", b"x"])
        self.assertEqual([entry["type"] for entry in facts["flow"]], ["bool", "bool", "i32", "i32", "i32"])
        self.assertEqual([entry["type"] for entry in facts["expressions"]], ["i32", "i32", "i32", "bool"])

    def test_flow_comparison_requires_exact_keywords_roots_types_and_order(self):
        source = "fn f() -> i32 { if true { return 1 } else { return 2 } }"
        literals = ["19 23 bool", "33 34 i32", "51 52 i32"]
        flow = ["if 16 18 19 23 bool", "return 26 32 33 34 i32", "return 44 50 51 52 i32"]

        def check(rows):
            reply = (f"OK 0 3 {len(rows)} 1 0 0 0 0 0 0\n" + "\n".join(literals + rows + ["3 4 i32 0"])).encode()
            return semantics.compare(source, reply)["status"]

        self.assertEqual(check(flow), "match")
        for changed in (flow[1:], flow[::-1], [flow[0].replace("bool", "i32"), *flow[1:]],
                        [flow[0].replace("if", "return"), *flow[1:]], [*flow[:2], "return 44 50 33 34 i32"],
                        [*flow[:2], "return 26 32 51 52 i32"], [*flow[:2], "other 44 50 51 52 i32"]):
            with self.subTest(rows=changed):
                self.assertEqual(check(changed), "mismatch")

    def test_forward_call_requires_complete_ordered_argument_and_parameter_rows(self):
        source = "fn f() -> i32 { return g(1,true) } fn g(x:i32, b:bool) -> i32 { return x }"
        rows = [
            "OK 1 2 2 2 1 0 0 0 0 0", "71 72 40 41 i32", "25 26 i32", "27 31 bool",
            "return 16 22 24 25 i32", "return 64 70 71 72 i32",
            "3 4 i32 0", "38 39 i32 2", "40 41 i32", "47 48 bool",
            "24 25 23 24 38 39 i32 2", "25 26 i32", "27 31 bool",
        ]

        def check(lines):
            return semantics.compare(source, "\n".join(lines).encode())["status"]

        self.assertEqual(check(rows), "match")
        for changed in (rows[:-1], rows + rows[-1:], rows[:-2] + rows[-2:][::-1],
                        rows[:8] + rows[8:10][::-1] + rows[10:]):
            with self.subTest(rows=changed):
                self.assertEqual(check(changed), "mismatch")
        for index, replacement in ((0, "OK 1 2 2 2 0 0 0 0 0 0"), (7, "38 39 i32 1"), (8, "40 41 bool"),
                                   (10, "24 25 23 24 3 4 i32 2"), (10, "24 25 23 24 38 39 bool 2"),
                                   (10, "24 25 23 24 38 39 i32 1"), (11, "25 26 bool")):
            with self.subTest(index=index, replacement=replacement):
                self.assertEqual(check(rows[:index] + [replacement] + rows[index + 1:]), "mismatch")

    def test_recursive_call_sites_are_postorder_with_utf8_declaration_spans(self):
        source = "fn // π\n repeat(x:i32) -> i32 { return repeat(repeat(x)) }"
        data = source.encode()
        facts = semantics.reference(source)
        name = data.index(b"repeat")
        inner, outer = facts["calls"]
        self.assertEqual(inner["declaration"], [name, name + 6])
        self.assertEqual(outer["declaration"], inner["declaration"])
        self.assertEqual(inner["call"][0], data.rindex(b"("))
        self.assertEqual(outer["arguments"], [dict(span=inner["call"], type="i32")])
        self.assertEqual(facts["flow"][0]["expression"], outer["call"])

    def test_call_diagnostics_use_the_open_paren_or_the_bad_argument(self):
        for call, code, token in (("missing(1)", "E101", "("), ("g(missing,1)", "E108", "("),
                                  ("g(true)", "E103", "true"), ("g(1)", "E103", "(")):
            with self.subTest(call=call):
                source = f"fn g(x:i32) -> i32 {{ return x }} fn f() -> bool {{ return {call} }}"
                start = source.rindex(token)
                reply = f"ERR {code} {start} {start + len(token)}".encode()
                self.assertEqual(semantics.compare(source, reply)["status"], "diagnostic_match")

    def test_assignment_rows_preserve_target_declarations_operator_and_rhs(self):
        source = "fn f() -> i32 { mut x = 1 while false { x += 2 } return x }"
        rows = [
            "OK 2 3 2 1 0 1 1 0 0 0", "40 41 20 21 i32", "56 57 20 21 i32",
            "24 25 i32", "32 37 bool", "45 46 i32",
            "while 26 31 32 37 bool", "return 49 55 56 57 i32", "3 4 i32 0",
            "mut 20 21 24 25 i32", "assignment 42 44 40 41 20 21 45 46 i32",
        ]

        def check(lines):
            return semantics.compare(source, "\n".join(lines).encode())["status"]

        self.assertEqual(check(rows), "match")
        self.assertEqual(check(rows[:-1]), "mismatch")
        self.assertEqual(check(rows + rows[-1:]), "mismatch")
        for index, replacement in ((0, "OK 2 3 2 1 0 0 1 0 0 0"), (6, "if 26 31 32 37 bool"),
                                   (9, "let 20 21 24 25 i32"), (9, "mut 20 21 45 46 i32"),
                                   (10, "assignment 42 43 40 41 20 21 45 46 i32"),
                                   (10, "assignment 42 44 56 57 20 21 45 46 i32"),
                                   (10, "assignment 42 44 40 41 40 41 45 46 i32"),
                                   (10, "assignment 42 44 40 41 20 21 24 25 i32"),
                                   (10, "assignment 42 44 40 41 20 21 45 46 bool")):
            with self.subTest(replacement=replacement):
                self.assertEqual(check(rows[:index] + [replacement] + rows[index + 1:]), "mismatch")

    def test_assignment_error_priority_and_while_fallthrough(self):
        for body, code, token in (
            ("let count = 0 count = missing return 1", "E110", "count"),
            ("unknown += missing return 1", "E101", "unknown"),
            ("mut x = true x += false return 1", "E103", "+="),
            ("mut x = true x += 2 return 1", "E103", "2"),
            ("while false {return 1}", "E105", "fn"),
        ):
            with self.subTest(body=body):
                source = "fn f() -> i32 { " + body + " }"
                start = source.rindex(token)
                reply = f"ERR {code} {start} {start + len(token)}".encode()
                self.assertEqual(semantics.compare(source, reply)["status"], "diagnostic_match")
        facts = semantics.reference("fn f() -> i32 { while true {} }")
        self.assertEqual([row["kind"] for row in facts["flow"]], ["while"])

    def test_unary_operands_and_loop_jumps_require_exact_spans(self):
        source = "fn f() -> i32 { while true { break } return -1 }"
        rows = [
            "OK 0 3 2 1 0 0 0 1 0 0", "22 26 bool", "45 46 i32", "44 45 45 46 i32",
            "while 16 21 22 26 bool", "return 37 43 44 45 i32", "3 4 i32 0", "break 29 34 16 21",
        ]

        def check(lines):
            return semantics.compare(source, "\n".join(lines).encode())["status"]

        self.assertEqual(check(rows), "match")
        self.assertEqual(check(rows[:-1]), "mismatch")
        self.assertEqual(check(rows + rows[-1:]), "mismatch")
        for index, replacement in ((0, "OK 0 3 2 1 0 0 0 0 0 0"), (3, "44 45 22 26 i32"),
                                   (3, "44 45 45 46 bool"), (3, "44 45 i32"), (7, "break 29 34 22 26"),
                                   (7, "continue 29 34 16 21"), (7, "jump 29 34 16 21")):
            with self.subTest(replacement=replacement):
                self.assertEqual(check(rows[:index] + [replacement] + rows[index + 1:]), "mismatch")

    def test_unary_source_facts_survive_complement_folding_and_xor_lowering(self):
        source = ("// π\nfn f(n:i32) -> i32 { let a = ~n let b = ~(-1) let c = ~(1 - 2) "
                  "return ~-2147483648 } fn g(x:bool) -> bool {return !!x}")
        data = source.encode()
        facts = semantics.reference(source)["expressions"]
        unary = [row for row in facts if "operand" in row]
        observed = [(data[slice(*row["operator"])], data[slice(*row["operand"])], row["type"]) for row in unary]
        self.assertEqual(observed, [(b"~", b"n", "i32"), (b"-", b"1", "i32"), (b"~", b"-", "i32"),
                                    (b"~", b"-", "i32"), (b"-", b"2147483648", "i32"), (b"~", b"-", "i32"),
                                    (b"!", b"x", "bool"), (b"!", b"!", "bool")])
        self.assertEqual([data[slice(*row["literal"])] for row in facts if "literal" in row],
                         [b"1", b"1", b"2", b"2147483648"])

    def test_unlabelled_jumps_restore_outer_target_after_nested_loop(self):
        source = ("// π\nfn f(flag:bool) -> i32 { while true { while true { if flag { continue } break } "
                  "if flag { continue } break } return 1 }")
        data = source.encode()
        jumps = semantics.reference(source)["jumps"]
        self.assertEqual([row["kind"] for row in jumps], ["continue", "break"] * 2)
        outer, inner = data.index(b"while"), data.rindex(b"while")
        self.assertEqual([row["loop"] for row in jumps], [[i, i + 5] for i in (inner, inner, outer, outer)])

    def test_jump_and_unary_diagnostic_locations(self):
        for body, code, token in (
            ("break return 0", "E106", "break"), ("continue return 0", "E106", "continue"),
            ("while true {break}", "E105", "fn"), ("return -2147483649", "E103", "-"),
            ("return -(-2147483648)", "E382", "-"), ("return !1", "E103", "!"),
            ("return ~true", "E103", "~"),
        ):
            with self.subTest(body=body):
                source = "fn f() -> i32 { " + body + " }"
                start = source.index(token, 16 if token != "fn" else 0)
                reply = f"ERR {code} {start} {start + len(token)}".encode()
                self.assertEqual(semantics.compare(source, reply)["status"], "diagnostic_match")

    def test_array_write_and_read_have_distinct_typed_spans(self):
        source = "fn f() -> i32 { mut x = [1]i32{3} x[0] = 4 return x[0] }"
        rows = [
            "OK 0 4 1 1 0 0 0 0 1 2", "31 32 i32", "36 37 i32", "41 42 i32", "52 53 i32",
            "return 43 49 51 52 i32", "3 4 i32 0", "mut 20 21 24 25 i32 1 list",
            "write 35 36 34 35 20 21 36 37 i32 1 39 40 41 42",
            "read 51 52 50 51 20 21 52 53 i32 1",
        ]

        def check(lines):
            return semantics.compare(source, "\n".join(lines).encode())["status"]

        self.assertEqual(check(rows), "match")
        self.assertEqual(check(rows[:-1]), "mismatch")
        self.assertEqual(check(rows + rows[-1:]), "mismatch")
        self.assertEqual(check(rows[:-2] + rows[-2:][::-1]), "mismatch")
        for index, replacement in ((0, "OK 0 4 1 1 0 0 0 0 1 1"), (7, "let 20 21 24 25 i32 1 list"),
                                   (7, "mut 20 21 24 25 i32 2 list"), (8, rows[8].replace("41 42", "31 32")),
                                   (8, rows[8].replace("write", "read")), (8, rows[8].rsplit(" ", 4)[0]),
                                   (9, rows[9].replace("20 21", "34 35")), (9, rows[9].replace("i32", "bool"))):
            with self.subTest(replacement=replacement):
                self.assertEqual(check(rows[:index] + [replacement] + rows[index + 1:]), "mismatch")

    def test_array_copy_target_and_compound_operator_cannot_be_omitted(self):
        source = "fn f() -> i32 { let x = [2]i32{repeat 1} mut y = x y[0] += 4 return y[1] }"
        rows = [
            "OK 0 4 1 1 0 0 0 0 2 2", "38 39 i32", "53 54 i32", "59 60 i32", "70 71 i32",
            "return 61 67 69 70 i32", "3 4 i32 0",
            "let 20 21 24 25 i32 2 repeat", "mut 45 46 49 50 i32 2 copy 20 21",
            "write 52 53 51 52 45 46 53 54 i32 2 56 58 59 60",
            "read 69 70 68 69 45 46 70 71 i32 2",
        ]

        def check(lines):
            return semantics.compare(source, "\n".join(lines).encode())["status"]

        self.assertEqual(check(rows), "match")
        for index, replacement in ((7, rows[7].replace("repeat", "list")), (7, rows[7] + " 20 21"),
                                   (8, rows[8].replace("20 21", "45 46")), (8, rows[8].rsplit(" ", 2)[0]),
                                   (8, rows[8].replace("copy", "alias")), (9, rows[9].replace("56 58", "57 58"))):
            with self.subTest(replacement=replacement):
                self.assertEqual(check(rows[:index] + [replacement] + rows[index + 1:]), "mismatch")

    def test_repeat_visits_one_source_expression_except_for_zero_length(self):
        for size in (0, 1, 2, 21, 22, 2730):
            with self.subTest(size=size):
                source = (f"fn f(n:i32) -> i32 {{ let a = [1]i32 {{ 3 }} "
                          f"let b = [{size}]i32 {{ repeat a[n] + 1 }} return 0 }}")
                facts = semantics.reference(source)
                self.assertEqual([a["initializer"] for a in facts["arrays"]], ["list", "repeat"])
                self.assertEqual(len(facts["uses"]), int(size > 0))
                self.assertEqual(len(facts["indices"]), int(size > 0))
                self.assertEqual(len(facts["expressions"]), 4 if size else 2)

    def test_array_copy_uses_lexical_source_before_shadowing(self):
        source = ("// λ\nfn f(flag:bool) -> i32 { let x = [1]i32 {3} if flag { mut x:[1]i32 = x "
                  "x[0] *= 2 let y = x return y[0] } return x[0] }")
        facts = semantics.reference(source)
        outer, inner, copy = facts["arrays"]
        self.assertEqual(inner["source"], outer["declaration"])
        self.assertEqual(copy["source"], inner["declaration"])
        self.assertEqual([i["declaration"] for i in facts["indices"]],
                         [inner["declaration"], copy["declaration"], outer["declaration"]])

    def test_index_operands_precede_the_write_and_rhs_reads_follow_it(self):
        source = ("// λ\nfn f(i:i32) -> bool { let order = [1]i32 {0} mut flags = [2]bool {true, false} "
                  "flags[order[i]] = !flags[1] return flags[i] }")
        facts = semantics.reference(source)
        first, second = [row["declaration"] for row in facts["arrays"]]
        self.assertEqual([(i["kind"], i["declaration"]) for i in facts["indices"]],
                         [("read", first), ("write", second), ("read", second), ("read", second)])
        index, write = facts["indices"][:2]
        self.assertEqual(write["expression"], index["operator"])
        self.assertEqual(source.encode()[slice(*write["value"])], b"!")
        self.assertEqual(facts["mutables"], [])
        self.assertEqual(facts["assignments"], [])
        self.assertEqual([source.encode()[slice(*row["use"])] for row in facts["uses"]], [b"i", b"i"])

    def test_array_diagnostics_pin_the_initializer_access_or_element(self):
        for body, code, token in (
            ("let x = [2]i32 {1}", "E103", "["),
            ("let x = [1]i32 {true}", "E103", "true"),
            ("let x = [1]i32 {1} x[true] = 1", "E103", "["),
            ("let x = [1]i32 {1} x[0] = 1", "E110", "["),
            ("mut x = [1]i32 {1} x[0] = false", "E103", "false"),
            ("let x = [1]i32 {1} let y:[2]i32 = x", "E103", "x"),
            ("mut x = [1]bool {true} x[0] += false", "E103", "+="),
            ("let x = [1]i32 {1} x[0] += false", "E110", "["),
            ("let x = [8193]i32 {repeat 1}", "E181", "["),
        ):
            with self.subTest(body=body):
                source = "fn f() -> i32 { " + body + " return 0 }"
                start = source.rindex(token)
                reply = f"ERR {code} {start} {start + len(token)}".encode()
                self.assertEqual(semantics.compare(source, reply)["status"], "diagnostic_match")

    def test_duplicate_and_missing_return_spans(self):
        for body, code, token in (("if true { return 1 }", "E105", "fn"),
                                  ("let x = 1 let x = 2 return 0", "E104", "x"),
                                  ("if 2 { return 1 } return 0", "E103", "2")):
            with self.subTest(body=body):
                source = "// π\nfn f() -> i32 { " + body + " }"
                start = source.encode().rindex(token.encode())
                reply = f"ERR {code} {start} {start + len(token)}".encode()
                self.assertEqual(semantics.compare(source, reply)["status"], "diagnostic_match")

    def test_type_and_constant_diagnostics_are_at_the_reference_token(self):
        for expression, code, token in (("4 + true", "E103", "true"), ("1 == 2", "E103", "=="),
                                        ("2147483648", "E103", "2147483648"), ("1 / 0", "E382", "/")):
            with self.subTest(expression=expression):
                source = "// π\nfn f() -> i32 { return " + expression + " }"
                start = source.encode().rindex(token.encode())
                reply = f"ERR {code} {start} {start + len(token)}".encode()
                self.assertEqual(semantics.compare(source, reply)["status"], "diagnostic_match")
                self.assertEqual(semantics.compare(source, b"UNSUPPORTED 6 8")["status"], "mismatch")

    def test_first_unresolved_use_and_error_location(self):
        source = "// é\nfn f() -> i32 { let x = absent return other }"
        start = source.encode().index(b"absent")
        expected = dict(code="E101", span=[start, start + 6])
        self.assertEqual(semantics.reference(source), expected)
        error = f"ERR E101 {start} {start + 6}".encode()
        self.assertEqual(semantics.compare(source, error)["status"], "diagnostic_match")
        for bad in (b"OK 0", error.replace(b"E101", b"E103"), f"ERR E101 {start-1} {start+5}".encode(),
                    error + b"\nOK 0"):
            self.assertEqual(semantics.compare(source, bad)["status"], "mismatch")

    def test_malformed_replies_never_pass_for_an_empty_use_list(self):
        source = "fn f() -> i32 { return 1 }"
        reply = b"OK 0 1 1 1 0 0 0 0 0 0\n23 24 i32\nreturn 16 22 23 24 i32\n3 4 i32 0\n"
        self.assertEqual(semantics.compare(source, reply)["status"], "match")
        for output in (b"", b" ", b"OK", b"OK -0 1 0 0 0 0 0 0 0 0\n23 24 i32", b"OK 0 1\n23 24 i32", b"OK 0 0 0 0 0 0 0 0 0 0\n23 24 i32",
                       b"OK 0 1 0 0 0 0 0 0 0 0\n23 24 u32", b"OK 1 0 0 0 0 0 0 0 0 0\n23 24 i32", b"OK 0 1 0 0 0 0 0 0 0 0\n23 24 23 24 i32",
                       f"UNSUPPORTED {len(source)} {len(source)}".encode(), b"UNSUPPORTED 0 1", b"UNSUPPORTED -1 0", b"ERR E101 0", b"\xff"):
            with self.subTest(output=output):
                self.assertEqual(semantics.compare(source, output)["status"], "mismatch")

    def test_unprojectable_programs_cannot_match_an_empty_or_partial_success(self):
        for source in (
            "type A {}", "enum X { A }", 'test "yes" {}', "const N:i32 = 1",
            'export extern "C" fn total() -> i32 { return 1 }',
            "trait T { fn f(x:Self) -> i32 } impl T for i32 {fn f(x:i32) -> i32 {return x}}",
            "pub fn f() -> i32 {return 1}", "export fn f() -> i32 {return 1}",
            "fn f(p:ref i32) -> i32 {return p}", "fn f(p:mut i32) -> i32 {return p}",
            "fn f() -> i32 {mut n:u32=2 n=1 return 0}", "fn f() -> i32 {outer: while true {break outer} return 1}",
            "fn f() -> i32 {mut n=2 n &= 1 return n}", "fn f() -> i32 {outer: while true {return 1}}",
            "fn f() -> i32 {let x = [1]u32 {repeat 1} return 0}",
            "fn f() -> i32 {let x = [1+1]i32 {1,2} return x[0]}",
            "fn f() -> i32 {mut x = [1]i32 {1} x[0] &= 1 return x[0]}",
            "fn f() -> [1 + 1]i32 { return [2]i32 { 1, 2 } }",
            "fn f(x: mut [1]i32) -> i32 { x[0] = 3 return x[0] }",
            "fn f() -> i32 {return 1 & 2}", "fn f() -> i32 {let unused = f return 1}",
        ):
            with self.subTest(source=source):
                self.assertEqual(semantics.reference(source), dict(outside_protocol=True))
                self.assertEqual(semantics.compare(source, b"OK 0 0 0 0 0 0 0 0 0 0")["status"], "mismatch")
                end = len(source.split()[0])
                refusal = f"UNSUPPORTED 0 {end}".encode()
                self.assertEqual(semantics.compare(source, refusal)["status"], "unsupported")
                self.assertEqual(semantics.compare(source, b"UNSUPPORTED 0 1")["status"], "mismatch")

        source = "fn f() -> i32 { return 1 }"
        reply = b"OK 0 1 1 1 0 0 0 0 0 0\n23 24 i32\nreturn 16 22 23 24 i32\n3 4 i32 0"
        self.assertEqual(semantics.compare(source, reply)["status"], "match")
        self.assertEqual(semantics.compare(source + " type A {}", reply)["status"], "mismatch")
        self.assertEqual(semantics.compare("", b"OK 0 0 0 0 0 0 0 0 0 0")["status"], "mismatch")

    def test_projection_guard_preserves_authoritative_errors(self):
        source = "pub fn f() -> i32 { return missing }"
        self.assertEqual(semantics.reference(source)["code"], "E101")
        self.assertEqual(semantics.compare(source, b"UNSUPPORTED 0 3")["status"], "mismatch")

    def test_only_explicitly_pinned_refusals_are_allowed(self):
        with tempfile.TemporaryDirectory() as work, patch.object(semantics, "ROOT", Path(work)):
            (Path(work) / "sample.crk").write_bytes(b"fn f() -> i32 { return 1 }")
            with patch.object(semantics, "run_driver", side_effect=lambda exe, data, check: check(b"UNSUPPORTED 0 2")):
                pinned = semantics.inventory("driver", {"sample.crk": "unsupported"})
                self.assertEqual(pinned["counts"], {"unsupported": 1})
                self.assertEqual(pinned["errors"], [])
                self.assertTrue(semantics.inventory("driver", {"sample.crk": "match"})["errors"])
                self.assertTrue(semantics.inventory("driver", {"sample.crk": "E101"})["errors"])
                for data in (b"fn f() -> i32 { return missing }", b"fn f("):
                    with self.subTest(data=data):
                        (Path(work) / "sample.crk").write_bytes(data)
                        self.assertTrue(semantics.inventory("driver", {"sample.crk": "unsupported"})["errors"])
