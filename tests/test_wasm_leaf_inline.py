import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasm_binary import OP, call_indirect, const, local_get, local_set, uleb
from crank_lang.backends.direct_wasm.wasm_code import CALL, decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """pub error Error { Big = "big" }

fn space(byte: u8) -> bool { return byte == 32 or byte == 9 }

fn narrow(value: i64) -> Error!i32 {
    if value > 1000 { fail Error.Big }
    return value as i32
}

fn count(limit: u8) -> u64 {
    mut total: u64 = 0
    mut byte: u8 = 0
    while byte < limit {
        if space(byte) { total += 1 }
        byte += 1
    }
    return total
}

fn down(value: u64) -> u64 {
    if value == 0 { return 0 }
    return down(value - 1) + 1
}

export extern "C" fn run(value: i64) -> i64 {
    let small = narrow(value * 3) catch -1
    let spaces = count(40)
    return (small as i64) * 10 + (spaces as i64) + (down(4) as i64)
}

export extern "C" fn trap(value: i64) -> i32 {
    let small = narrow(value / (value - 7)) catch -1
    return small
}
"""


def calls(code):
    return [immediate for op, immediate, _ in decode(code) if op == CALL]


class InlineLeavesUnit(unittest.TestCase):
    def test_return_becomes_branch_and_arguments_keep_order(self):
        leaf = Function(("i32", "i64"), "i32", ["i32"],
                        local_get(0) + OP["if"] + b"\x40" + const(7, "i32") + OP["return"] + OP["end"]
                        + local_get(1) + OP["i32.wrap_i64"] + local_set(2) + local_get(2))
        # Computed arguments, so neither is forwarded.
        first = local_get(0) + const(1, "i32") + OP["i32.add"] + local_get(0) + OP["i64.extend_i32_s"]
        caller = Function(("i32",), "i32", [],
                          first + OP["call"] + uleb(0) + first + OP["call"] + uleb(0) + OP["i32.add"])
        functions = {0: leaf, 1: caller}
        self.assertEqual(inline_calls(functions, {1}), ({0}, {0}))
        self.assertEqual(calls(caller.code), [])
        # Both expansions share one set of locals.
        self.assertEqual(caller.locals, ["i32", "i64", "i32"])
        site = local_set(2) + local_set(1) + OP["block"] + b"\x7f" + local_get(1) + OP["if"] + b"\x40"
        site += const(7, "i32") + OP["br"] + uleb(1) + OP["end"]
        self.assertEqual(caller.code.count(site), 2)
        self.assertEqual(leaf.locals, ["i32"])

    def test_local_read_before_write_is_cleared(self):
        leaf = Function((), "i32", ["i32"], local_get(0) + const(1, "i32") + OP["i32.add"] + local_set(0) + local_get(0))
        caller = Function((), "i32", [], OP["call"] + uleb(0))
        inline_calls({0: leaf, 1: caller}, {0, 1})
        self.assertTrue(caller.code.startswith(const(0, "i32") + local_set(0) + local_get(0)))

    def test_write_in_one_arm_does_not_cover_the_other(self):
        leaf = Function(("i32",), "i32", ["i32"],
                        local_get(0) + OP["if"] + b"\x40" + const(1, "i32") + local_set(1) + OP["end"] + local_get(1))
        caller = Function(("i32",), "i32", [], local_get(0) + OP["i32.eqz"] + OP["call"] + uleb(0))
        inline_calls({0: leaf, 1: caller}, {0, 1})
        self.assertIn(local_set(1) + const(0, "i32") + local_set(2) + local_get(1), caller.code)

    def test_unwritten_parameters_read_arguments_directly(self):
        # Parameter 0 is a caller local, 1 a constant read once, 2 is written.
        leaf = Function(("i32", "i32", "i32"), "i32", [],
                        local_get(0) + local_get(1) + OP["i32.add"] + local_get(2) + OP["i32.add"]
                        + local_set(2) + local_get(2))
        caller = Function(("i32",), "i32", [],
                          local_get(0) + const(9, "i32") + const(4, "i32") + OP["call"] + uleb(0))
        inline_calls({0: leaf, 1: caller}, {1})
        self.assertEqual(caller.code, const(4, "i32") + local_set(3)
                         + local_get(0) + const(9, "i32") + OP["i32.add"] + local_get(3) + OP["i32.add"]
                         + local_set(3) + local_get(3))

    def test_constant_read_twice_is_copied(self):
        leaf = Function(("i32",), "i32", [], local_get(0) + local_get(0) + OP["i32.add"])
        caller = Function((), "i32", [], const(9, "i32") + OP["call"] + uleb(0))
        inline_calls({0: leaf, 1: caller}, {1})
        self.assertTrue(caller.code.startswith(const(9, "i32") + local_set(0) + local_get(0)))

    def test_body_ending_in_return_needs_no_block(self):
        leaf = Function(("i32",), "i32", [], local_get(0) + OP["i32.eqz"] + OP["return"] + OP["unreachable"])
        branching = Function(("i32",), "i32", [], OP["block"] + b"\x40" + const(0, "i32") + local_get(0) + OP["br_if"]
                             + uleb(1) + OP["drop"] + OP["end"] + const(1, "i32"))
        caller = Function(("i32",), "i32", [], local_get(0) + OP["call"] + uleb(0)
                          + OP["call"] + uleb(1))
        inline_calls({0: leaf, 1: branching, 2: caller}, {2})
        # The leaf drops its return and the dead code after it; a branch to
        # the function level keeps its block.
        self.assertTrue(caller.code.startswith(local_get(0) + OP["i32.eqz"] + local_set(2) + OP["block"] + b"\x7f"))
        self.assertEqual(calls(caller.code), [])

    def test_small_loop_expands_only_at_hot_sites(self):
        loop = Function(("i32",), None, [], OP["loop"] + b"\x40" + local_get(0) + OP["br_if"] + uleb(0) + OP["end"])
        cold = Function(("i32",), None, [], local_get(0) + OP["call"] + uleb(0))
        looping = Function(("i32",), None, [], OP["loop"] + b"\x40" + local_get(0) + OP["call"] + uleb(0) + OP["end"])
        recursive = Function(("i32",), None, [], local_get(0) + OP["call"] + uleb(0)
                             + local_get(0) + OP["if"] + b"\x40" + const(0, "i32") + OP["call"] + uleb(3) + OP["end"])
        large = Function(("i32",), None, [], OP["loop"] + b"\x40" + OP["nop"] * 200 + OP["end"])
        hot_large = Function(("i32",), None, [], OP["loop"] + b"\x40" + local_get(0) + OP["call"] + uleb(4) + OP["end"])
        # Called inside a loop, so entered again often; too large to expand itself.
        entered = Function(("i32",), None, [], local_get(0) + OP["call"] + uleb(0) + OP["nop"] * 300)
        entering = Function(("i32",), None, [], OP["loop"] + b"\x40" + local_get(0) + OP["call"] + uleb(6) + OP["end"])
        functions = {0: loop, 1: cold, 2: looping, 3: recursive, 4: large, 5: hot_large, 6: entered, 7: entering}
        self.assertEqual(inline_calls(functions, {1, 2, 3, 5, 6, 7}), ({0}, set()))
        self.assertEqual(calls(cold.code), [0])
        self.assertEqual(calls(entered.code), [])
        self.assertEqual(calls(looping.code), [])
        self.assertEqual(calls(recursive.code), [3])
        self.assertEqual(calls(hot_large.code), [4])

    def test_loop_heat_reaches_one_private_single_site_caller(self):
        def loop(code):
            return OP["loop"] + b"\x40" + code + OP["end"]

        def call(index):
            return OP["call"] + uleb(index)

        # The parser and handler have loops of their own, so neither
        # can disappear by the ordinary single-call-site expansion.
        def parser_calls(handler, root, *, keep=(), extra=None):
            code = {0: loop(b""), 1: loop(b"") + call(0) * 2,
                    2: loop(b"") + handler, 3: root}
            if extra is not None:
                code[4] = loop(b"") + extra
            functions = {index: Function((), None, [], raw) for index, raw in code.items()}
            inline_calls(functions, {3, *keep})
            return calls(functions[1].code)

        hot = loop(call(2))
        self.assertEqual(parser_calls(call(1), loop(loop(b"") + call(2))), [])
        self.assertEqual(parser_calls(call(1), loop(loop(b"")) + call(2)), [0, 0])
        self.assertEqual(parser_calls(call(1), hot), [])
        self.assertEqual(parser_calls(call(1), call(2)), [0, 0])
        self.assertEqual(parser_calls(call(1), hot, keep=(1,)), [0, 0])
        self.assertEqual(parser_calls(call(1), hot + call(1)), [0, 0])
        self.assertEqual(parser_calls(call(1) + call(2), hot), [0, 0])
        self.assertEqual(parser_calls(call(1) + const(0, "i32") + call_indirect(0), hot), [0, 0])
        self.assertEqual(parser_calls(call(4), hot, extra=call(1)), [0, 0])

    def test_larger_loop_moves_only_into_a_repeated_caller_with_one_known_site(self):
        def loop(code):
            return OP["loop"] + b"\x40" + code + OP["end"]

        def scan(size, *, keep=(), extra=b"", hot_limit=192, hidden=False):
            # A record handler called in a loop delegates to a parser with
            # its own loop. The parser calls the scanner once per record.
            call = OP["call"]
            code = [loop(OP["nop"] * (size - 3)), loop(b"") + call + uleb(0),
                    loop(b"") + call + uleb(1), loop(call + uleb(2)) + extra]
            functions = {index: Function((), None, [], raw) for index, raw in enumerate(code)}
            if hidden:
                # The indirect call prevents decoding this entire caller,
                # including its own direct call to the scanner.
                code = call + uleb(0) + const(0, "i32") + call_indirect(0)
                functions[4] = Function((), None, [], code)
                keep = (*keep, 4)
            expanded, dead = inline_calls(functions, {3, *keep}, hot_limit=hot_limit)
            return 0 in expanded, 0 in dead, calls(functions[1].code)

        self.assertEqual(scan(230), (True, True, []))
        self.assertEqual(scan(576), (True, True, []))
        retained = (False, False, [0])
        self.assertEqual(scan(577), retained)
        self.assertEqual(scan(230, hot_limit=64), retained)
        self.assertEqual(scan(230, keep=(0,)), retained)
        self.assertEqual(scan(230, hidden=True), retained)
        self.assertEqual(scan(230, extra=OP["call"] + uleb(0)), retained)

    def test_loops_calls_and_large_functions_stay_calls(self):
        loop = Function((), None, [], OP["loop"] + b"\x40" + OP["end"])
        calling = Function((), None, [], OP["call"] + uleb(0))
        large = Function((), None, [], OP["nop"] * 300)
        recursive = Function((), None, [], OP["call"] + uleb(3))
        caller = Function((), None, [], b"".join(OP["call"] + uleb(i) for i in range(4)) * 2)
        functions = {0: loop, 1: calling, 2: large, 3: recursive, 4: caller}
        self.assertEqual(inline_calls(functions, {4}), (set(), set()))
        self.assertEqual(calls(caller.code), [0, 1, 2, 3] * 2)

    def test_single_call_site_moves_and_is_unreferenced(self):
        large = Function(("i32",), "i32", [], local_get(0) + OP["nop"] * 300 + OP["call"] + uleb(2))
        loop = Function((), None, [], OP["loop"] + b"\x40" + OP["end"])
        caller = Function(("i32",), "i32", [], local_get(0) + OP["call"] + uleb(0))
        exported = Function(("i32",), "i32", [], OP["nop"] * 300 + local_get(0))
        functions = {0: large, 1: caller, 2: loop, 3: exported}
        # exported is kept, so its one call site does not make it movable.
        large.code += OP["drop"] + local_get(0) + OP["call"] + uleb(3)
        self.assertEqual(inline_calls(functions, {1, 3}), ({0}, {0}))
        self.assertEqual(calls(caller.code), [2, 3])

    def test_unreachable_functions_are_reported(self):
        dead = Function((), None, [], OP["call"] + uleb(1))
        leaf = Function((), None, [], OP["nop"])
        root = Function((), None, [], OP["nop"])
        self.assertEqual(inline_calls({0: dead, 1: leaf, 2: root}, {2}), (set(), {0, 1}))

    def test_caller_becomes_a_leaf_after_expansion(self):
        inner = Function(("i32",), "i32", [], local_get(0) + OP["i32.eqz"])
        middle = Function(("i32",), "i32", [], local_get(0) + OP["call"] + uleb(0) + OP["i32.eqz"])
        outer = Function(("i32",), "i32", [], OP["loop"] + b"\x40" + OP["end"] + local_get(0) + OP["call"] + uleb(1))
        self.assertEqual(inline_calls({0: inner, 1: middle, 2: outer}, {2}), ({0, 1}, {0, 1}))
        self.assertEqual(calls(outer.code), [])


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class InlineLeavesModule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "main.crk"
            path.write_text(SOURCE)
            cls.ir = DirectWasmBackend(checked(path)).ir

    def test_switch_is_validated(self):
        with self.assertRaisesRegex(ValueError, "inline_calls must be a bool"):
            DirectWasmBackend(self.ir, inline_calls=1)

    def test_selection(self):
        backend = DirectWasmBackend(self.ir)
        backend.generate()
        self.assertEqual(backend.inlined, {"space", "narrow"})
        self.assertEqual(backend.removed, {"space", "narrow"})
        self.assertNotIn("space", backend.functions)
        self.assertEqual(DirectWasmBackend(self.ir).generate(), (backend.module.encode(), backend.manifest))

    def test_rewriting_removed_bodies_changes_no_module_or_manifest_bytes(self):
        from crank_lang.backends.direct_wasm import direct_wasm

        def emit(traps, lines):
            backend = DirectWasmBackend(self.ir)
            backend.trap_reports, backend.line_table = traps, lines
            with patch.object(direct_wasm, "_rewritten", wraps=direct_wasm._rewritten) as rewrite:
                output = backend.generate()
            return output, rewrite.call_count, backend.removed

        for traps, lines in ((False, False), (True, False), (True, True)):
            with self.subTest(trap_reports=traps, lines=lines):
                with patch.object(DirectWasmBackend, "_rewrite_targets",
                                  lambda backend, emitted, dead: emitted.items()):
                    control, before, removed = emit(traps, lines)
                output, after, actual = emit(traps, lines)
                self.assertEqual(output, control)
                self.assertEqual(actual, removed)
                self.assertTrue(removed)
                self.assertEqual(before - after, 0 if lines else len(removed))

    def test_results_and_traps_match_calls(self):
        script = ("const m=new WebAssembly.Module(require('fs').readFileSync(process.argv[1]));"
                  "const e=new WebAssembly.Instance(m,{}).exports;const out=[];"
                  "for(const [f,v] of [['run',5n],['run',400n],['run',-9n],['trap',3n],['trap',7n],['trap',-8000n]])"
                  "{try{out.push(String(e[f](v)))}catch(error){out.push('trap:'+error.message)}}"
                  "console.log(JSON.stringify(out))")
        seen = []
        for inline in (False, True):
            with tempfile.TemporaryDirectory() as temp:
                binary, _ = DirectWasmBackend(self.ir, inline_calls=inline).generate()
                path = Path(temp) / "module.wasm"
                path.write_bytes(binary)
                done = subprocess.run(["node", "-e", script, str(path)], capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                seen.append(json.loads(done.stdout))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[1][0], "156")
        self.assertEqual(seen[1][1], "-4")
        self.assertTrue(seen[1][4].startswith("trap:"))


if __name__ == "__main__":
    unittest.main()
