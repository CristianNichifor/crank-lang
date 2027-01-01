"""Private byte searches whose callers agree on one separator."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_inline
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls
from crank_lang.backends.shared.wasm_binary import OP, call, call_indirect, const, local_get, local_set
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import pass_verify
import test_wasm_binary


def i32(value):
    return const(value, "i32")


COPY = local_get(0) + local_set(1)
SPLAT = OP["i64.extend_i32_u"] + const(0x0101010101010101, "i64") + OP["i64.mul"]
WORK = local_get(1) + SPLAT
LOOP = OP["loop"] + b"\x40"
END = OP["end"]
DROP = OP["drop"]
BODY = COPY + LOOP + WORK + DROP + local_get(1) + DROP + END


class ByteSplats(unittest.TestCase):
    def rewrite(self, body=BODY, *, values=(61,), keep=(), hidden=False, plain=True):
        caller = b"".join((i32(v) if type(v) is int else v) + call(0) for v in values)
        functions = {0: Function(("i32",), None, ["i32"], body),
                     1: Function(("i32",), None, [], caller)}
        if hidden:
            functions[2] = Function((), None, [], i32(0) + call_indirect(0))
            keep = (*keep, 2)
        inline_calls(functions, {1, *keep}, shift_bounds={} if plain else None)
        self.assertEqual(functions[1].code, caller)
        self.assertEqual(list(functions[0].decoded), decode(functions[0].code))
        return functions[0].code

    def test_byte_before_a_search_offset_needs_an_unambiguous_call_suffix(self):
        body = LOOP + local_get(0) + SPLAT + DROP + END

        def specialize(*sites):
            functions = {0: Function(("i32", "i64"), None, (), body),
                         1: Function(("i64",), None, (), b"".join(site + call(0) for site in sites))}
            inline_calls(functions, {1}, shift_bounds={})
            self.assertEqual(list(functions[0].decoded), decode(functions[0].code))
            return functions[0].code

        dynamic = i32(10) + local_get(0)
        fixed = i32(10) + const(7, "i64")
        self.assertEqual(specialize(dynamic, fixed), LOOP + const(0x0a0a0a0a0a0a0a0a, "i64") + DROP + END)
        for unknown in (i32(13) + local_get(0), fixed + local_get(0) + OP["i64.add"],
                        i32(13) + i32(10) + OP["i64.extend_i32_u"]):
            self.assertEqual(specialize(dynamic, unknown), body)

    def test_newline_with_a_variable_start(self):
        from test_wasm_search_descriptor import emit
        source = """
import "core:bytes"
import "core:option"

export extern "C" fn entry(at: usize) -> usize {
    match bytes.index_of_from("ab\\ncdefghijk\\nl", 10, at) {
        option.Option.Some(end) { return end }
        option.Option.None { return 99 }
    }
}
"""
        with patch.object(wasm_inline, "_specialize_splat", return_value=None):
            original = emit(source).encode()
        candidate = emit(source)
        self.assertIn(SPLAT, original)
        self.assertNotIn(SPLAT, candidate.encode())
        self.assertLess(len(candidate.encode()), len(original))
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(candidate, """
assert.equal(e.entry(0n), 2n);
assert.equal(e.entry(3n), 12n);
assert.equal(e.entry(12n), 12n);
assert.equal(e.entry(-1n), 99n);
""")

    def test_literal_word_and_scalar_tail_share_one_value(self):
        for byte in (0, 61, 127, 128, 255):
            word = const(byte * 0x0101010101010101, "i64")
            got = self.rewrite(values=(byte, byte))
            self.assertEqual(got, COPY + LOOP + word + DROP + local_get(0) + DROP + END)

    def test_every_call_must_pass_the_same_literal_byte(self):
        for value in (0, 62, -1, 256, local_get(0), i32(60) + i32(1) + OP["i32.add"]):
            self.assertEqual(self.rewrite(values=(61, value)), BODY)
        self.assertEqual(self.rewrite(keep=(0,)), BODY)
        self.assertEqual(self.rewrite(hidden=True), BODY)
        self.assertEqual(self.rewrite(plain=False), BODY)

    def test_changed_parameter_or_conditional_snapshot_keeps_multiply(self):
        for body in (BODY + i32(7) + local_set(0), BODY + i32(7) + local_set(1),
                     BODY.replace(COPY, i32(1) + OP["if"] + b"\x40" + COPY + END),
                     BODY.replace(COPY, b"") + COPY,
                     BODY.replace(COPY + LOOP, LOOP + COPY)):
            self.assertEqual(self.rewrite(body), body)

    def test_earlier_reads_do_not_see_the_copy(self):
        prefix = local_get(1) + DROP
        self.assertEqual(self.rewrite(prefix + BODY), prefix + self.rewrite())

    def test_private_split_in_a_loop(self):
        # Keep a stored option so the immediate-match shortcut cannot
        # bypass the private function whose separator we want to inspect.
        source = """
import "core:bytes"
import "core:option"

export extern "C" fn entry() -> usize {
    let rows = bytes.split("abc|a/b|c/d|e|long/path/with/slashes", '|')
    mut total: usize = 0
    for row in rows {
        let found = bytes.split_once(row, '/')
        match found {
            option.Option.Some(parts) { total += parts.right.len }
            option.Option.None { total += 1 }
        }
    }
    return total
}
"""
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        with pass_verify.verification("direct-wasm"):
            with patch.object(wasm_inline, "_specialize_splat", return_value=None):
                old, _ = DirectWasmBackend(checker).generate()
            backend = DirectWasmBackend(checker)
            new, _ = backend.generate()
        self.assertLess(len(new), len(old))
        if shutil.which("node"):
            test_wasm_binary.EngineTests().run_module(backend.module, "assert.equal(e.entry(), 21n);")
