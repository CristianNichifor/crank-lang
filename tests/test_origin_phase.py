"""The origin pass reads a function once where one reading decides everything.

A reading against final callee summaries gives the summary and passes the checks together, and a
recursive group reads again only the callers of a summary that grew. Reference restates the full
schedule (summaries to a fixed point, then every check), and each program must get the same facts
or the same error from both.
"""
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics import origins
from crank_lang.semantics.arena_provenance import scc_order
from crank_lang.semantics.origins import STATIC, TEMPORARY, Origins
from crank_lang.semantics.task_loans import every as every_node
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parents[1]
MISSING = object()


class Reference(Origins):
    """Every summary round reads its whole group, and every function is checked afterwards."""

    defer_call_loans = False

    def run(self):
        functions = {name: fn for name, fn in self.ir.functions.items() if name not in self.ir.imported}
        callees = {name: {node.children[0].value for node in every_node(self.ir.functions[name].children)
                          if node.kind == "call" and "indirect" not in node.attrs
                          and node.children[0].value in self.summaries} for name in self.summaries}
        for group in scc_order(self.summaries, callees):
            if group[0] in self.ir.imported: continue
            grown = True
            while grown:
                found = {name: self.analyze_function(functions[name]) for name in group}
                grown = any(not found[name] <= self.summaries[name] for name in group)
                for name in group: self.summaries[name] |= found[name]
        self.enforce = True
        for name, roots in self.summaries.items():
            if TEMPORARY in roots and name in functions: self.analyze_function(functions[name])
        for name, function in functions.items():
            self.analyze_function(function)
            if name in self.summaries: function.attrs["return_origins"] = sorted(self.summaries[name])


def fault_facts(fault):
    found = fault.diagnostic
    place = lambda token: (Path(token.file or "").name, token.line, token.col, token.start, token.end)
    return found.code, found.message, place(found.token), found.hint, [(text, place(token)) for text, token in found.notes]


def outcome(analysis):
    """The facts or the error of one run; what the run wrote is taken back."""
    ir = analysis.ir
    before = {key: info.get("origins", MISSING) for key, info in ir.binding_info.items()}
    before = {key: held if held is MISSING else set(held) for key, held in before.items()}
    tasks = set(ir.task_functions)
    try:
        analysis.run()
        result = ({key: set(info["origins"]) for key, info in ir.binding_info.items() if "origins" in info},
                  {name: fn.attrs["return_origins"] for name, fn in ir.functions.items() if "return_origins" in fn.attrs},
                  set(ir.task_functions))
    except Fault as fault:
        result = fault_facts(fault)
    for key, held in before.items():
        if held is MISSING: ir.binding_info[key].pop("origins", None)
        else: ir.binding_info[key]["origins"] = held
    for function in ir.functions.values():
        function.attrs.pop("return_origins", None)
        for node in every_node(function.children): node.attrs.pop("task_holds", None)
    ir.task_functions.clear(); ir.task_functions.update(tasks)
    return result


class OriginSingleReadingTest(unittest.TestCase):
    def analyze(self, source):
        """The outcome of a program, equal to that of Reference, and how often each function was read."""
        reads, seen = Counter(), []

        class Counted(Origins):
            def analyze_function(self, function):
                reads[function.value] += 1
                return super().analyze_function(function)

        def compare(ir, *, _analysis_reuse=None):
            wanted = outcome(Reference(ir))
            found = outcome(Counted(ir))
            self.assertEqual(found, wanted)
            seen.append(found)
            Origins(ir).run()

        with tempfile.TemporaryDirectory() as folder, patch.object(origins, "analyze_origins", compare):
            path = source
            if isinstance(source, str):
                path = Path(folder) / "main.crk"
                path.write_text(source, encoding="utf-8")
            try: checked(path)
            except Fault as fault:
                if not seen: raise
                self.assertEqual(fault_facts(fault), seen[0])
        self.assertEqual(len(seen), 1)
        return seen[0], reads

    def test_functions_without_recursion_are_read_once(self):
        found, reads = self.analyze('''
fn outer(left: []u8, right: []u8) -> []u8 { return inner(right, left) }
fn inner(left: []u8, right: []u8) -> []u8 {
    if left.len > 2 { return left }
    return view("none")
}
fn size(bytes: []u8) -> usize { return outer(bytes, bytes).len }
''')
        self.assertEqual(found[1], {"outer": [STATIC, 1], "inner": [STATIC, 0]})
        self.assertEqual(reads, {"outer": 1, "inner": 1, "size": 1})

    def test_call_loans_only_construct_sets_and_paths_for_later_checks(self):
        count = 32
        source = ('fn length(bytes: []u8) -> usize { return bytes.len }\n'
                  'fn size(data: []u8) -> usize { return ' + ' + '.join(['length(data)'] * count) + ' }\n')
        costs = []

        def compare(ir, **options):
            for lazy in (False, True):
                analysis = Origins(ir)
                analysis.defer_call_loans = lazy
                with (patch.object(origins, 'set', wraps=set, create=True) as sets,
                      patch.object(analysis, 'places', wraps=analysis.places) as paths):
                    costs.append((outcome(analysis), sets.call_count, paths.call_count))
            Origins(ir).run()

        with tempfile.TemporaryDirectory() as folder, patch.object(origins, 'analyze_origins', compare):
            path = Path(folder) / 'main.crk'
            path.write_text(source)
            checked(path)
        eager, lazy = costs
        self.assertEqual(eager[0], lazy[0])
        self.assertEqual(eager[1] - lazy[1], 2 * count)
        self.assertEqual(eager[2] - lazy[2], count)

    def test_final_loans_match_eager_calls_across_nested_and_implicit_uses(self):
        for name in ('pass/field-borrow-call-arguments', 'pass/dyn-loan', 'pass/io-context',
                     'pass/task-arena-owners', 'fixtures/affine-subslices', 'fixtures/guarded-subslices'):
            with self.subTest(name=name):
                found, _ = self.analyze(ROOT / 'tests' / f'{name}.crk')
                self.assertIsInstance(found[0], dict)

    def test_self_recursion_checks_in_its_last_round(self):
        found, reads = self.analyze('''
fn drop(bytes: []u8, n: usize) -> []u8 {
    if n == 0 { return bytes }
    return drop(bytes[1..], n - 1)
}
''')
        self.assertEqual(found[1], {"drop": [0]})
        self.assertEqual(reads, {"drop": 2})

    CYCLE = {
        "a": "fn a(x: []u8, y: []u8, n: i32) -> []u8 { if n == 0 { return x }\n return b(x, y, n - 1) }\n",
        "b": "fn b(x: []u8, y: []u8, n: i32) -> []u8 { if n == 0 { return x }\n return c(x, y, n - 1) }\n",
        "c": "fn c(x: []u8, y: []u8, n: i32) -> []u8 { if n == 0 { return x }\n return d(x, y, n - 1) }\n",
        "d": "fn d(x: []u8, y: []u8, n: i32) -> []u8 { if n == 0 { return y }\n return a(x, y, n - 1) }\n",
    }

    def test_a_cycle_reaches_the_same_summaries_in_any_order_with_fewer_readings(self):
        for order in ("abcd", "dcba", "bdac"):
            with self.subTest(order=order):
                found, reads = self.analyze("".join(self.CYCLE[name] for name in order))
                self.assertEqual(found[1], dict.fromkeys("abcd", [0, 1]))
                # The full schedule reads all four in each of five rounds, then checks them.
                self.assertLess(sum(reads.values()), 24)

    def test_a_grown_callee_summary_takes_back_a_passed_check(self):
        # The first rounds see only x behind the result of b, so writing right looks harmless.
        caller = '''fn a(x: []u8, y: []u8, n: i32) -> []u8 {
    if n == 0 { return x }
    let left = [2]u8 { 1, 2 }
    mut right = [2]u8 { 3, 4 }
    let part = b(left, right, n - 1)
    right[0] = 9
    if part.len == 0 { return y }
    return b(x, y, n - 1)
}
'''
        passed, original = [], Origins.read_once

        def read_once(analysis, name):
            found = original(analysis, name)
            if type(analysis) is not Reference: passed.append((name, found[1]))
            return found

        with patch.object(Origins, "read_once", read_once):
            found, _ = self.analyze(caller + self.CYCLE["b"] + self.CYCLE["c"] + self.CYCLE["d"])
        self.assertIn(("a", True), passed)
        self.assertEqual(found[0], "E172")
        self.assertIn("right", found[1])
        self.assertEqual(found[2][1:3], (6, 10))

    def test_the_first_error_does_not_depend_on_which_function_is_read_first(self):
        write = '''fn {name}() -> i32 {{
    mut bytes = [2]u8 {{ 1, 2 }}
    let part: []u8 = bytes
    bytes[0] = 3
    return part.len as i32
}}
'''
        view = '''fn later(input: []u8) -> []u8 {
    mut other = [2]u8 { 1, 2 }
    let held: []u8 = other
    other[0] = 3
    if held.len == 0 { return input }
    return input
}
'''
        # later is read first, for its summary, but earlier is declared first.
        found, _ = self.analyze(write.format(name="earlier") + view)
        self.assertEqual((found[0], found[2][1]), ("E172", 4))
        found, _ = self.analyze(view + write.format(name="earlier"))
        self.assertEqual((found[0], found[2][1]), ("E172", 4))

    def test_an_escaping_local_is_reported_before_other_errors(self):
        found, _ = self.analyze('''fn early() -> i32 {
    mut bytes = [2]u8 { 1, 2 }
    let part: []u8 = bytes
    bytes[0] = 3
    return part.len as i32
}
fn uses() -> usize { return escapes().len }
fn escapes() -> []u8 {
    let bytes = [2]u8 { 1, 2 }
    return bytes[0..]
}
''')
        self.assertEqual((found[0], found[2][1]), ("E171", 10))

    def test_lifetime_errors_of_the_reject_programs_are_the_same(self):
        for name in ("field-borrow-call-push-same-buffer", "bytes-split-once-pinned", "borrowed-access-ignored-root",
                     "borrowed-access-owner-view-return", "view-drop-error-path", "view-drop-waiting-handler",
                     "view-payload-call-local", "stored-view-multiple-redirect", "spawn-allocator-twice",
                     "allocator-of-replaced-owner", "views-split-mut-lent-sub-parts"):
            with self.subTest(name=name):
                found, _ = self.analyze(ROOT / "tests/reject" / f"{name}.crk")
                self.assertIsInstance(found[0], str)

    def test_a_refused_reading_leaves_nothing_for_the_next_function(self):
        source = '''fn touch(bytes: mut []u8) { bytes[0] = 1 }
fn later(input: []u8) -> []u8 {
    mut other = [2]u8 { 1, 2 }
    let held: []u8 = other
    touch(mut other)
    if held.len == 0 { return input }
    return input
}
'''
        original, refused = Origins.read_once, []

        def read_once(analysis, name):
            state = lambda: (analysis.enforce, analysis.settled, analysis.waiting, analysis.calling,
                             analysis.rebinding, analysis.statement)
            before, read = state(), []

            def again(function):
                # The reading for the summary alone starts from the state before the refused one.
                read.append(state())
                return Origins.analyze_function(analysis, function)

            with patch.object(analysis, "analyze_function", again): found = original(analysis, name)
            if not found[1]:
                refused.append(name)
                self.assertEqual(read, [(True, *before[1:]), before])
            self.assertFalse(analysis.enforce)
            return found

        with patch.object(Origins, "read_once", read_once), tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(source, encoding="utf-8")
            with self.assertRaises(Fault) as raised: checked(path)
        self.assertEqual(refused, ["later"])
        self.assertEqual((raised.exception.diagnostic.code, raised.exception.diagnostic.token.line), ("E172", 5))


if __name__ == "__main__":
    unittest.main()
