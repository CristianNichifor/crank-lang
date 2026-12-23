"""CBackend.sequence reaches each step's own handler in plan order, without hashing step kinds."""
import cProfile
import pstats
import unittest
from types import SimpleNamespace

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.shared.backend_sequence import Gate, Step, StepKind
from crank_lang.frontend.frontend import BOOL, VOID, Ty

I32, I64, OWNER, ERROR = Ty("i32"), Ty("i64"), Ty("Owner"), Ty("error")
BYTES = Ty("slice", Ty("u8"))


class Scopes:
    def __init__(self, log):
        self.log, self.depth = log, 1
        self.current = SimpleNamespace(mark=lambda: 7)

    def __len__(self): return self.depth
    def push(self): self.depth += 1; self.log.append("push")
    def pop(self): self.depth -= 1; self.log.append("pop")
    def snapshot(self): self.log.append("snapshot"); return "saved"
    def forget(self, name): self.log.append(f"forget {name}")
    def restore(self, saved): self.log.append(f"restore {saved}")


class Probe(CBackend):
    """A backend whose every hook that a step can reach writes one line of `log`."""
    def __init__(self, facts=None, failing=()):
        self.log, self.count, self.indent = [], 0, 0
        self.facts, self.failing = dict(facts or {}), failing
        self.proven = frozenset({"entry"})
        self.scopes = Scopes(self.log)
        self.destruction = SimpleNamespace(calls_drop=lambda ty: ty == OWNER)

    def note(self, text):
        self.log.append(text)
        return f"<{text}>"

    def fresh(self, prefix="t"):
        self.count += 1
        return f"{prefix}{self.count}"

    def line(self, text): self.log.append(f"line[{self.indent}] {text}")
    def ctype(self, ty): return f"c_{ty.name}"
    def ty(self, node): return node.ty
    def operand_extra_facts(self, operand): return self.facts.pop(operand.value, None)

    def expr(self, node):
        if node.value in self.failing: raise LookupError(node.value)
        return self.note(f"expr {node.value} proven={sorted(self.proven)}")

    def place(self, node): return self.note(f"place {node.value}")
    def borrow(self, node): return self.note(f"borrow {node.value}")
    def readonly_address(self, node, ty): return self.note(f"readonly {node.value} {ty.name}")
    def adapt(self, value, source, target): return self.note(f"adapt {value} {source.name}->{target.name}")
    def clear(self, value, ty): self.log.append(f"clear {value} {ty.name}")
    def release_temporaries(self, scope, start): self.log.append(f"release {scope is self.scopes.current} {start}")
    def cleanup(self, depth, site=None, edge=None): self.log.append(f"cleanup {depth} {site} {edge}")
    def leave_function(self, result): self.log.append(f"leave {result}")

    def temporary(self, ty, value, track=True):
        name = self.fresh()
        self.log.append(f"temporary {name}: {ty.name} = {value} track={track}")
        return name

    def arithmetic(self, operator, left, right, ty, site):
        return self.note(f"arithmetic {left} {operator} {right} {ty.name} at {site.value}")


def operand(value, ty=I32, kind="name"):
    return SimpleNamespace(value=value, ty=ty, kind=kind)


def step(kind, index=None, source=None, target=None, **rest):
    return Step(StepKind[kind], index, source, target, **rest)


class StepDispatch(unittest.TestCase):
    def run_plan(self, steps, operands, **options):
        probe = Probe(options.pop("facts", None))
        result, values = probe.sequence(tuple(steps), operands, **options)
        return probe, result, values

    def test_call_steps_run_in_plan_order(self):
        operands = [operand("a"), operand("b"), operand("c"), operand("d"), operand("e", BYTES, "slice"),
                    operand("f", OWNER)]
        plan = [step("MARK_TEMPORARIES"),
                step("EVALUATE", 0, I32, I64), step("ADAPT", 0, I32, I64),
                step("READONLY_BORROW", 1, I32, I32), step("BORROW", 2, I32, BYTES),
                step("MUTABLE_PLACE", 3, I32, I32), step("CAPTURE_ADDRESS", 3, I32, I32),
                step("MUTABLE_PLACE", 4, BYTES, BYTES), step("ADAPT", 4, BYTES, BYTES),
                step("CAPTURE_VALUE", 4, BYTES, BYTES),
                step("EVALUATE", 5, OWNER, OWNER), step("ADAPT", 5, OWNER, OWNER),
                step("STAGE_OWNER", 5, OWNER, OWNER), step("CLEAR_SOURCE", 5, OWNER, OWNER),
                step("HANDOFF_OWNER", 5, OWNER, OWNER), step("INVOKE"), step("RELEASE_TEMPORARIES")]
        seen = []
        probe, result, values = self.run_plan(plan, operands, invoke=lambda actual: seen.append(actual) or "called")
        self.assertEqual(result, "called")
        self.assertEqual(seen, [["<adapt <expr a proven=['entry']> i32->i64>", "<readonly b i32>", "<borrow c>",
                                 "ptr1", "t2", "t4"]])
        self.assertEqual(values, dict(enumerate(seen[0])))
        self.assertEqual(probe.log, [
            "expr a proven=['entry']",
            "adapt <expr a proven=['entry']> i32->i64",
            "readonly b i32",
            "borrow c",
            "place d",
            "line[0] c_i32 *ptr1 = &(<place d>);",
            "expr e proven=['entry']",
            "adapt <expr e proven=['entry']> slice->slice",
            "temporary t2: slice = <adapt <expr e proven=['entry']> slice->slice> track=True",
            "expr f proven=['entry']",
            "adapt <expr f proven=['entry']> Owner->Owner",
            "temporary t3: Owner = <adapt <expr f proven=['entry']> Owner->Owner> track=True",
            "clear <expr f proven=['entry']> Owner",
            "temporary t4: Owner = t3 track=False",
            "clear t3 Owner",
            "release True 7"])

    def test_staging_and_capturing_make_the_same_tracked_temporary(self):
        logs = []
        for kind in ("CAPTURE_VALUE", "STAGE_OWNER"):
            probe, _, values = self.run_plan([step("EVALUATE", 0, I32, I32), step(kind, 0, I32, I32)], [operand("a")])
            self.assertEqual(values, {0: "t1"})
            logs.append(probe.log)
        self.assertEqual(logs[0], logs[1])
        self.assertEqual(logs[0][-1], "temporary t1: i32 = <expr a proven=['entry']> track=True")

    def test_compound_assignment_reads_the_place_once(self):
        plan = [step("MUTABLE_PLACE", 0, I32, I32), step("CAPTURE_ADDRESS", 0, I32, I32),
                step("SNAPSHOT", 0, I32, I32), step("EVALUATE", 1, I64, I32),
                step("COMBINE", 1, I64, I32, operator="+"), step("ADAPT", 1, I64, I32), step("STORE", 1, I64, I32)]
        probe, result, _ = self.run_plan(plan, [operand("x"), operand("y", I64)])
        self.assertIsNone(result)
        self.assertEqual(probe.log, [
            "place x",
            "line[0] c_i32 *ptr1 = &(<place x>);",
            "temporary t2: i32 = *ptr1 track=True",
            "expr y proven=['entry']",
            "arithmetic t2 + <expr y proven=['entry']> i32 at x",
            "adapt <arithmetic t2 + <expr y proven=['entry']> i32 at x> i64->i32",
            "line[0] *ptr1 = <adapt <arithmetic t2 + <expr y proven=['entry']> i32 at x> i64->i32>;"])

    def test_return_steps_clean_up_at_the_exit_site(self):
        plan = [step("EVALUATE", 0, I32, I64), step("ADAPT", 0, I32, I64), step("CAPTURE_RETURN", 0, I32, I64),
                step("CLEAR_SOURCE", 0, I32, I64), step("CLEANUP_ALL"), step("RETURN")]
        probe, result, _ = self.run_plan(plan, [operand("r")], exit_site="site")
        self.assertEqual(result, "t1")
        self.assertEqual(probe.log[2:], [
            "temporary t1: i64 = <adapt <expr r proven=['entry']> i32->i64> track=False",
            "clear <expr r proven=['entry']> i32",
            "cleanup 0 site return",
            "leave t1"])
        probe, result, _ = self.run_plan([step("EMPTY_RETURN", target=ERROR), step("RETURN")], [])
        self.assertEqual(probe.log, ["temporary t1: error = (c_error){0} track=False", "leave t1"])
        probe, result, _ = self.run_plan([step("EMPTY_RETURN", target=VOID), step("RETURN")], [])
        self.assertEqual((result, probe.log), ("", ["leave "]))

    def test_constructor_builds_from_every_slot_before_clearing(self):
        plan = [step("EVALUATE", 0, I32), step("EVALUATE", 1, OWNER), step("CAPTURE_RESULT", target=OWNER),
                step("CLEAR_SOURCE", 0, I32), step("CLEAR_SOURCE", 1, OWNER)]
        probe, result, _ = self.run_plan(plan, [operand("a"), operand("b", OWNER)],
                                         construct=lambda values: "{" + ", ".join(values) + "}")
        self.assertEqual(result, "{<expr a proven=['entry']>, <expr b proven=['entry']>}")
        self.assertEqual(probe.log[2:], ["clear <expr a proven=['entry']> i32", "clear <expr b proven=['entry']> Owner"])

    def test_branches_nest_and_a_caught_owner_is_unset_only_inside(self):
        handler = (step("ENTER_SCOPE"), step("EVALUATE", 1, OWNER, OWNER), step("SET_RESULT", 1, OWNER, OWNER),
                   step("CLEANUP_BRANCH"))
        plan = [step("EVALUATE", 0, OWNER, OWNER), step("INITIALIZE_RESULT", 0, OWNER, OWNER, operator="catch"),
                step("BRANCH", 0, gate=Gate.FAILED, body=handler)]
        probe, result, _ = self.run_plan(plan, [operand("tried", OWNER), operand("fallback", OWNER)])
        self.assertEqual(result, "t1")
        self.assertEqual(probe.log, [
            "expr tried proven=['entry']",
            "temporary t1: Owner = <expr tried proven=['entry']>.value track=True",
            "snapshot",
            "forget t1",
            "line[0] if (<expr tried proven=['entry']>.failed) {",
            "push",
            "expr fallback proven=['entry']",
            "adapt <expr fallback proven=['entry']> Owner->Owner",
            "line[1] t1 = <adapt <expr fallback proven=['entry']> Owner->Owner>;",
            "cleanup 1 None None",
            "pop",
            "line[0] }",
            "restore saved"])
        self.assertEqual(probe.indent, 0)

    def test_gates_and_void_results(self):
        for gate, test in ((Gate.TRUE, "<expr a proven=['entry']>"), (Gate.FALSE, "!<expr a proven=['entry']>")):
            body = (step("EVALUATE", 1, BOOL, BOOL), step("SET_RESULT", 1, BOOL, BOOL))
            plan = [step("MARK_TEMPORARIES"), step("EVALUATE", 0, BOOL, BOOL),
                    step("INITIALIZE_RESULT", 0, BOOL, BOOL, operator="and"),
                    step("BRANCH", 0, gate=gate, body=body), step("RELEASE_TEMPORARIES")]
            probe, result, _ = self.run_plan(plan, [operand("a", BOOL), operand("b", BOOL)])
            self.assertEqual(result, "t1")
            self.assertEqual(probe.log[2], f"line[0] if ({test}) {{")
            self.assertEqual(probe.log[-3:], ["line[1] t1 = <adapt <expr b proven=['entry']> bool->bool>;",
                                              "line[0] }", "release True 7"])
            self.assertNotIn("restore saved", probe.log)
        plan = [step("EVALUATE", 0, VOID, VOID), step("INITIALIZE_RESULT", 0, VOID, VOID, operator="catch"),
                step("BRANCH", 0, gate=Gate.FAILED, body=(step("EVALUATE", 1, VOID, VOID), step("SET_RESULT", 1, VOID, VOID)))]
        probe, result, _ = self.run_plan(plan, [operand("a", VOID), operand("b", VOID)])
        self.assertEqual(result, "0")
        self.assertEqual(probe.log, ["expr a proven=['entry']", "line[0] if (<expr a proven=['entry']>.failed) {",
                                     "expr b proven=['entry']", "line[0] }"])

    def test_operand_facts_hold_for_that_operand_only(self):
        plan = [step("EVALUATE", 0, I32), step("EVALUATE", 1, I32), step("EVALUATE", 2, I32)]
        probe, _, _ = self.run_plan(plan, [operand("a"), operand("b"), operand("c")], facts={"b": frozenset({"guard"})})
        self.assertEqual(probe.log, ["expr a proven=['entry']", "expr b proven=['entry', 'guard']",
                                     "expr c proven=['entry']"])
        self.assertEqual(probe.proven, frozenset({"entry"}))
        failing = Probe({"b": frozenset({"guard"})}, failing=("b",))
        with self.assertRaises(LookupError):
            failing.sequence(tuple(plan), [operand("a"), operand("b"), operand("c")])
        # The facts end with the operand even when its expression leaves early; later steps never ran.
        self.assertEqual(failing.proven, frozenset({"entry"}))
        self.assertEqual(failing.log, ["expr a proven=['entry']"])

    def test_every_kind_is_handled_and_nothing_else_is(self):
        handled = set()
        for kind in StepKind:
            probe = Probe()
            operands = [operand("a"), operand("b")]
            prefix = {StepKind.RELEASE_TEMPORARIES: [step("MARK_TEMPORARIES")]}.get(kind, [])
            if kind not in {StepKind.EVALUATE, StepKind.BORROW, StepKind.READONLY_BORROW, StepKind.MUTABLE_PLACE,
                            StepKind.MARK_TEMPORARIES, StepKind.RELEASE_TEMPORARIES}:
                prefix = [step("EVALUATE", 0, I32, I32), step("EVALUATE", 1, I32, I32)]
            under_test = Step(kind, 1, I32, I32, "+", Gate.TRUE, ())
            probe.sequence((*prefix, under_test), operands, construct=lambda values: "built",
                           invoke=lambda values: "called")
            handled.add(kind)
        self.assertEqual(handled, set(StepKind))
        for stranger in ("evaluate", None, 3):
            probe = Probe()
            with self.assertRaisesRegex(ValueError, "Unsupported sequencing step"):
                probe.sequence((SimpleNamespace(kind=stranger, index=0),), [operand("a")])
            self.assertEqual(probe.log, [])

    def test_no_step_hashes_its_kind(self):
        operands = [operand("a")]
        late = [step("EVALUATE", 0, I32, I32), step("ADAPT", 0, I32, I32), step("CLEAR_SOURCE", 0, I32, I32),
                step("INVOKE"), step("CAPTURE_RETURN", 0, I32, I32), step("CLEANUP_ALL"), step("RETURN")]
        probe = Probe()
        profiler = cProfile.Profile()
        profiler.enable()
        probe.sequence(tuple(late), operands, invoke=lambda values: "called")
        profiler.disable()
        called = {(function, file.rsplit("/", 1)[-1]) for file, _, function in pstats.Stats(profiler).stats}
        self.assertIn(("adapt", "test_a297_exprplan.py"), called)
        self.assertNotIn(("__hash__", "enum.py"), called)


if __name__ == "__main__":
    unittest.main()
