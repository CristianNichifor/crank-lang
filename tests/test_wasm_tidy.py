"""The last Direct Wasm cleanup drops only code that cannot run or has no effect."""
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasm_binary import Module, OP, call, const, local_get, local_set, local_tee, memory_op, uleb
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from tools.checks.conformance import checked

NODE = shutil.which("node")
BLOCK, BLOCK_I32, LOOP, IF, IF_I32 = b"\x02\x40", b"\x02\x7f", b"\x03\x40", b"\x04\x40", b"\x04\x7f"
ELSE, END, TRAP, RETURN, DROP = b"\x05", b"\x0b", b"\x00", b"\x0f", b"\x1a"


def br(depth):
    return b"\x0c" + uleb(depth)


def br_if(depth):
    return b"\x0d" + uleb(depth)


def table(*labels):
    return b"\x0e" + uleb(len(labels) - 1) + b"".join(map(uleb, labels))


def clean(code, params=2, results=0, locals_=(), arity=lambda index: (0, 0)):
    return tidy(code, params, results, tuple(locals_), arity)


def rejects_i32(low=-(1 << 31), high=(1 << 31) - 1, *, first=local_get(0), second=local_get(0)):
    # The short-circuit range check in expression-evaluator.checked.
    emitter = SimpleNamespace(backend=SimpleNamespace(audit_ir=False))
    left = first + const(low, "i64") + OP["i64.lt_s"]
    right = second + const(high, "i64") + OP["i64.gt_s"]
    code = direct_wasm.FunctionEmitter.boolean_branch(emitter, SimpleNamespace(value="or"), left, right)
    return direct_wasm._rewritten(code, 2, lambda _: (0, 1))[0]


class RewriteTests(unittest.TestCase):
    def same(self, code, **options):
        self.assertEqual(clean(code, **options)[0], code)

    def test_unreachable_code_ends_at_its_own_region(self):
        dead = BLOCK + local_get(0) + br_if(0) + END + call(3)
        guarded = local_get(0) + IF + RETURN
        for tail in (END, ELSE + call(1) + END):
            self.assertEqual(clean(guarded + dead + tail + call(2))[0], guarded + tail + call(2))

    def test_guards_and_faulting_operations_stay(self):
        guard = local_get(0) + local_get(1) + OP["i32.ge_u"] + IF + TRAP + END
        self.same(guard + call(1))
        self.same(local_get(0) + b"\x28\x02\x00" + DROP + call(1))
        self.same(local_get(0) + local_get(1) + OP["i32.div_s"] + DROP + call(1))
        # An unread result still runs the load and the division.
        self.assertEqual(clean(local_get(0) + b"\x28\x02\x00" + local_set(2), locals_=("i32",)),
                         (local_get(0) + b"\x28\x02\x00" + DROP, ()))

    def test_unused_field_addresses_disappear_but_accesses_and_effects_stay(self):
        offset = const(136, "i32") + OP["i32.add"]
        address = local_get(0) + offset
        # A returned slice descriptor leaves its stack address after the stores.
        store = local_get(0) + local_get(1) + memory_op("i32.store", 0, 136)
        self.assertEqual(clean(store + address + DROP)[0], store)
        self.assertEqual(clean(address + local_set(2), locals_=("i32",)), (b"", ()))
        self.same(address, results=1)
        self.same(address + memory_op("i32.load") + DROP)
        self.same(local_get(0) + memory_op("i32.load") + offset + DROP)
        self.same(call(2) + offset + DROP, arity=lambda index: (0, 1))
        self.same(local_get(0) + const(0, "i32") + OP["i32.div_u"] + DROP)

    def test_byte_sets_use_a_guarded_i32_mask_across_word_boundaries(self):
        from crank_lang.backends.direct_wasm.wasm_code import flatten_or, mask_tests

        for values in ((0, 9, 31), (9, 10, 13), (32, 9, 13), (32, 9, 10, 13), (63, 32, 55),
                       (65, 75, 96), (95, 97, 122), (255, 224, 239)):
            for first in (local_get(1), local_tee(1)):
                prefix = b"" if first == local_get(1) else local_get(0) + memory_op("i32.load8_u")
                code = prefix + first + const(values[0], "i32") + OP["i32.eq"]
                for value in values[1:]:
                    code += (IF_I32 + const(1, "i32") + ELSE + local_get(1)
                             + const(value, "i32") + OP["i32.eq"] + END)
                original = mask_tests(flatten_or(code))
                folded = clean(original, results=1)[0]
                low = min(values) if max(values) >= 32 else 0
                bits = sum(1 << (x % 32) for x in values)
                offset = const(low, "i32") + OP["i32.sub"] if low else b""
                self.assertEqual(folded, prefix + first + offset + const(32, "i32") + OP["i32.lt_u"]
                                 + const(bits, "i32") + local_get(1) + OP["i32.shr_u"] + OP["i32.and"])
                self.assertLessEqual(len(folded), len(original))
                for x in (*range(512), -1, -32, -223, 0x7fffffff, 0x80000000, 0xffffffff):
                    guard = ((x - low) & 0xffffffff) < 32
                    self.assertEqual(guard & (bits >> (x % 32)), int(x in values))

    def test_byte_sets_keep_other_locals_effects_and_modulo_collisions(self):
        from crank_lang.backends.direct_wasm.wasm_code import mask_tests

        def chain(a, b, c, read=local_get(0)):
            return (local_get(0) + const(a, "i32") + OP["i32.eq"]
                    + read + const(b, "i32") + OP["i32.eq"] + OP["i32.or"]
                    + local_get(0) + const(c, "i32") + OP["i32.eq"] + OP["i32.or"])

        self.same(chain(65, 66, 97), results=1)
        self.same(chain(254, 255, 256), results=1)
        self.same(chain(-2, -1, 1), results=1)
        for read in (local_get(1), local_get(1) + local_tee(0),
                     local_get(0) + memory_op("i32.load8_u"), call(1)):
            self.same(chain(65, 66, 74, read), results=1, arity=lambda _: (0, 1))
        self.same(mask_tests(chain(9, 10, 41)), results=1)
        wide = mask_tests(chain(9, 10, 32))
        self.same(wide.replace(local_get(0), local_get(1), 1), results=1)
        self.same(wide.replace(const(64, "i32"), const(65, "i32")), results=1)
        self.same(wide.replace(OP["i64.shr_u"], OP["i64.shl"]), results=1)

    def test_consecutive_i32_offsets_wrap_and_preserve_accesses(self):
        def add(offset):
            return const(offset, "i32") + OP["i32.add"]

        base = local_get(0)
        access = memory_op("i32.load", 0, 7)
        for left, right, total in ((232, 8, 240), (63, 1, 64), (0x7fffffff, 1, -0x80000000),
                                   (-0x80000000, -1, 0x7fffffff), (-1, 1, 0)):
            code = base + add(left) + add(right) + access
            expected = base + (add(total) if total else b"") + access
            self.assertEqual(clean(code, results=1)[0], expected)
        self.assertEqual(clean(base + add(8) + add(16) + add(24), results=1)[0], base + add(48))
        # A load can trap and an intervening write observes the first sum.
        self.same(base + add(8) + access + add(16), results=1)
        self.same(base + add(8) + local_tee(1) + add(16) + local_get(1) + OP["i32.add"], results=1)
        self.assertEqual(clean(call(2) + add(8) + add(16), results=1, arity=lambda _: (0, 1))[0],
                         call(2) + add(24))

    def test_untargeted_blocks_go_and_branches_are_renumbered(self):
        code = BLOCK + BLOCK + local_get(0) + br_if(1) + call(1) + END + call(2) + END
        self.assertEqual(clean(code)[0], BLOCK + local_get(0) + br_if(0) + call(1) + call(2) + END)
        code = BLOCK + LOOP + BLOCK + local_get(0) + table(1, 2) + END + END + END
        self.assertEqual(clean(code)[0], BLOCK + LOOP + local_get(0) + table(0, 1) + END + END)

    def test_a_loop_keeps_its_back_edge(self):
        self.same(BLOCK + LOOP + local_get(0) + br_if(1) + call(1) + br(0) + END + END)

    def test_guarded_byte_mask_only_drops_on_private_fallthrough(self):
        mask = const(255, "i32") + OP["i32.and"]
        byte = local_get(0) + memory_op("i32.load8_u", offset=500)
        def guard(low=48, span=9, load=byte):
            return (load + const(low, "i32") + OP["i32.sub"] + mask + local_tee(1)
                    + const(span, "i32") + OP["i32.gt_u"] + br_if(1))
        prefix = BLOCK + LOOP
        # The accepted digit survives a nested error check before its only use.
        tail = local_get(0) + IF + TRAP + END + local_get(1) + local_set(0) + br(0) + END + END
        for low, span in ((48, 9), (200, 55), (255, 0)):
            code = prefix + guard(low, span) + tail
            self.assertEqual(clean(code)[0], code.replace(mask, b""))
        for check in (guard(200, 56), guard(-1), guard(48, -1),
                      guard(load=local_get(0) + memory_op("i32.load8_s")), guard(load=local_get(0))):
            self.same(prefix + check + tail)
        self.same(prefix + guard() + tail + local_get(1), results=1)
        self.same(prefix + guard() + br(0) + END + END + local_get(1), results=1)

    def test_direct_byte_guard_with_a_delimiter_or_error_exit(self):
        from crank_lang.backends.direct_wasm.wasm_code import decode
        from crank_lang.backends.direct_wasm.wasm_tidy import _guarded_bytes

        # A failed digit test accepts LF as the separator and returns
        # on any other byte. Only a digit reaches the accumulator.
        mask = const(255, "i32") + OP["i32.and"]
        test = (local_get(0) + memory_op("i32.load8_u") + local_tee(2)
                + const(48, "i32") + OP["i32.sub"] + mask + local_tee(1)
                + const(9, "i32") + OP["i32.gt_u"])
        delimiter = local_get(2) + const(10, "i32") + OP["i32.ne"] + IF + RETURN + END
        use = local_get(1) + local_set(0)
        def loop(arm, read=use):
            return BLOCK + LOOP + test + IF + arm + END + read + br(0) + END + END

        code = loop(delimiter + br(2))
        adjusted = code.replace(mask, b"").replace(local_tee(2), b"")
        adjusted = adjusted.replace(local_get(2) + const(10, "i32"), local_get(1) + const(-38, "i32"))
        self.assertEqual(clean(code, params=3)[0], adjusted)
        for unsafe in (loop(delimiter), loop(delimiter + br(0)),
                       loop(local_get(2) + br_if(0) + br(2)),
                       loop(local_get(2) + IF + br(1) + END + br(2)),
                       loop(delimiter + br(2) + ELSE + call(0)),
                       loop(use + br(2), read=b""), loop(br(2), read=b"") + use):
            self.assertEqual(_guarded_bytes(decode(unsafe)), decode(unsafe))

    def test_short_circuit_byte_guard_requires_an_exiting_handler(self):
        from crank_lang.backends.direct_wasm.wasm_code import decode
        from crank_lang.backends.direct_wasm.wasm_tidy import _guarded_bytes

        # log_summary tests the digit and then the length. The rejection
        # handler reads the original byte, and only the sum uses the digit.
        mask = const(255, "i32") + OP["i32.and"]
        byte = local_get(0) + memory_op("i32.load8_u") + local_tee(2)
        test = (byte + const(48, "i32") + OP["i32.sub"] + mask + local_tee(1)
                + const(9, "i32") + OP["i32.gt_u"])
        guard = IF_I32 + const(1, "i32") + ELSE + local_get(0) + IF + TRAP + END + local_get(0) + END
        handler = local_get(2) + IF + call(0) + END + br(2)
        use = local_get(1) + local_set(0)
        def loop(arm, cond=guard, read=use):
            return BLOCK + LOOP + test + cond + IF + arm + END + read + br(0) + END + END

        code = loop(handler)
        self.assertEqual(_guarded_bytes(decode(code)), decode(code.replace(mask, b"")))
        self.assertEqual(clean(code, params=3)[0], code.replace(mask, b""))
        # A branch to a nested block still encounters the final exit. One
        # label farther out it can skip the exit and observe the rejected byte.
        for depth in (2, 128):
            def nested(target):
                return loop(BLOCK * depth + local_get(2) + br_if(target) + END * depth + br(2))
            safe = nested(depth - 1)
            self.assertEqual(_guarded_bytes(decode(safe)), decode(safe.replace(mask, b"")))
            escapes = nested(depth)
            self.assertEqual(_guarded_bytes(decode(escapes)), decode(escapes))
        # The handler may exit the loop's outer block and reach a later read.
        after = loop(handler, read=b"") + use
        self.assertEqual(_guarded_bytes(decode(after)), decode(after))
        for unsafe in (loop(call(0)), loop(br(0)), loop(local_get(2) + br_if(0) + handler),
                       loop(local_get(2) + IF + br(1) + END + br(2)),
                       loop(local_get(2) + table(0, 2)), loop(handler + ELSE + call(0)),
                       loop(use + handler, read=b""), loop(handler, read=use + use),
                       loop(handler, guard.replace(const(1, "i32"), const(0, "i32"))),
                       loop(handler).replace(byte, local_get(0) + local_tee(2))):
            self.assertEqual(_guarded_bytes(decode(unsafe)), decode(unsafe))

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_guarded_byte_range_in_wasm(self):
        code = (BLOCK + local_get(0) + memory_op("i32.load8_u") + const(48, "i32") + OP["i32.sub"]
                + const(255, "i32") + OP["i32.and"] + local_tee(1) + const(9, "i32") + OP["i32.gt_u"]
                + br_if(0) + local_get(1) + RETURN + END + const(-1, "i32"))
        folded = clean(code, params=1, locals_=("i32",), results=1)[0]
        self.assertLess(len(folded), len(code))
        module = Module()
        module.declare_memory(1, export="memory")
        index = module.declare_function(("i32",), "i32", "digit")
        module.define_function(index, ("i32",), folded)
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
const bytes = new Uint8Array(e.memory.buffer);
for (let n = 0; n < 256; n++) {
    bytes[65535] = n;
    assert.equal(e.digit(65535), n >= 48 && n <= 57 ? n - 48 : -1);
}
assert.throws(() => e.digit(65536), WebAssembly.RuntimeError);
"""
        subprocess.run([NODE, "-e", script], input=module.encode(), timeout=10, check=True)

    def test_guarded_loop_exits_keep_their_destination(self):
        # The digit guard in group-by, and the same shape targeting a continue.
        condition = local_get(0) + const(9, "i32") + OP["i32.gt_u"]
        for depth in (1, 2):
            prefix = BLOCK + LOOP + condition
            tail = local_get(1) + br_if(1) + br(0) + END + END
            code = prefix + IF + br(depth) + END + tail
            self.assertEqual(clean(code)[0], prefix + br_if(depth - 1) + tail)
        # A redundant outer block disappears first. The call stays before
        # the branch, exactly once, and the target depth crosses a LEB boundary.
        prefix = BLOCK + LOOP * 127 + BLOCK + call(0)
        suffix = call(1) + END + END * 127 + END
        result = clean(prefix + IF + br(129) + END + suffix, arity=lambda i: (0, int(i == 0)))[0]
        self.assertEqual(result, BLOCK + LOOP * 127 + call(0) + br_if(127) + call(1) + END * 128)

    def test_guarded_exit_keeps_cleanup_else_and_result_arms(self):
        prefix = BLOCK + local_get(0)
        suffix = call(1) + END
        self.same(prefix + IF + call(0) + br(1) + END + suffix)
        self.same(prefix + IF + br(1) + ELSE + call(0) + END + suffix)
        self.same(prefix + IF_I32 + br(1) + ELSE + const(9, "i32") + END + DROP + suffix)
        # A branch to the if's own end is a fallthrough, never an outer exit.
        self.assertEqual(clean(local_get(0) + IF + br(0) + END)[0], local_get(0) + IF + END)

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_guarded_loop_exit_in_wasm(self):
        # On the taken edge br_if must discard the value below its condition.
        # On fallthrough that value still feeds the addition.
        code = (BLOCK + LOOP + local_get(0) + local_get(0) + const(9, "i32") + OP["i32.gt_u"]
                + IF + br(2) + END + const(1, "i32") + OP["i32.add"] + local_set(0)
                + br(0) + END + END + local_get(0))
        result = clean(code, params=1, results=1)[0]
        self.assertEqual(result, code.replace(IF + br(2) + END, br_if(1)))
        module = Module()
        for name, body in (("original", code), ("folded", result)):
            index = module.declare_function(("i32",), "i32", name)
            module.define_function(index, (), body)
        script = """
const assert = require("node:assert/strict");
const bytes = require("node:fs").readFileSync(0);
const e = new WebAssembly.Instance(new WebAssembly.Module(bytes)).exports;
for (const n of [-1, 0, 1, 8, 9, 10, 11, 0x7fffffff]) {
    assert.equal(e.folded(n), e.original(n));
    assert.equal(e.folded(n), (n >>> 0) <= 9 ? 10 : n);
}
"""
        subprocess.run([NODE, "-e", script], input=module.encode(), timeout=10, check=True)

    def test_a_branch_that_discards_operands_stays(self):
        exact = BLOCK_I32 + local_get(0) + local_get(1) + br_if(0) + br(0) + END
        self.assertEqual(clean(exact, results=1)[0], exact.replace(br(0) + END, END))
        self.same(BLOCK_I32 + local_get(0) + local_get(1) + local_get(1) + br_if(0) + br(0) + END, results=1)
        self.assertEqual(clean(local_get(0) + RETURN, results=1)[0], local_get(0))
        self.same(local_get(0) + local_get(1) + RETURN, results=1)

    def test_a_dropped_branch_frees_its_block_and_what_stood_around_it(self):
        self.assertEqual(clean(BLOCK_I32 + const(7, "i32") + br(0) + END + b"\xad", results=1)[0], const(7, "i64"))
        # The inner block goes first, then the branch that crossed it, then the outer block.
        self.assertEqual(clean(BLOCK + BLOCK + call(1) + br(1) + END + END + call(2))[0], call(1) + call(2))
        # A return ends no block, and a block another branch needs stays.
        self.assertEqual(clean(BLOCK + local_get(0) + br_if(0) + call(1) + br(0) + END + RETURN)[0],
                         BLOCK + local_get(0) + br_if(0) + call(1) + END)

    def test_an_unknown_stack_effect_keeps_later_exits(self):
        indirect = b"\x11\x00\x00"
        self.assertEqual(clean(BLOCK + call(1) + br(0) + END + local_get(0) + indirect + RETURN)[0],
                         call(1) + local_get(0) + indirect + RETURN)

    def test_folds_keep_the_value(self):
        for code, folded in (
                (const(-5, "i32") + b"\xac", const(-5, "i64")), (const(7, "i32") + b"\xad", const(7, "i64")),
                (const((1 << 32) - 1, "i64") + b"\xa7", const(-1, "i32")),
                (const(1 << 31, "i64") + b"\xa7", const(-(1 << 31), "i32")),
                (local_get(0) + const(0, "i32") + b"\x46", local_get(0) + b"\x45"),
                (local_get(0) + const(0, "i64") + b"\x51", local_get(0) + b"\x50"),
                (local_get(0) + b"\xad\xa7", local_get(0)),
                (local_get(0) + const(1, "i32") + OP["i32.mul"], local_get(0)),
                (local_get(0) + b"\xad" + const((1 << 31) - 1, "i64") + OP["i64.le_u"],
                 local_get(0) + const((1 << 31) - 1, "i32") + OP["i32.le_u"])):
            self.assertEqual(clean(code, results=1)[0], folded)
        # -1 zero-extends to another value, and 2 != 0 is 1 when it is stored.
        self.same(const(-1, "i32") + b"\xad", results=1)
        self.same(local_get(0) + const(0, "i32") + b"\x47", results=1)
        # Both i64 operands are nonnegative, so the i32 comparison must be unsigned.
        self.assertEqual(clean(local_get(0) + b"\xad" + const(8, "i64") + OP["i64.lt_s"], results=1)[0],
                         local_get(0) + const(8, "i32") + OP["i32.lt_u"])
        # Keep out-of-range constants and sign-extended operands wide.
        for code in (b"\xad" + const(1 << 31, "i64") + OP["i64.lt_u"], b"\xac" + const(8, "i64") + OP["i64.lt_u"],
                     b"\xad" + const(-1, "i64") + OP["i64.lt_s"]):
            self.same(local_get(0) + code, results=1)

    def test_unsigned_increment_keeps_the_wrap_trap_and_sum(self):
        one = const(1, "i64")
        prefix = local_get(0) + one + OP["i64.add"] + local_tee(0)
        suffix = IF + TRAP + END + local_get(0)
        code = prefix + one + OP["i64.lt_u"] + suffix
        self.assertEqual(clean(code, results=1)[0], prefix + OP["i64.eqz"] + suffix)
        widened = local_get(0) + OP["i64.extend_i32_u"] + one + OP["i64.lt_u"]
        self.assertEqual(clean(widened, results=1)[0], local_get(0) + OP["i32.eqz"])
        for test in (one + OP["i64.lt_s"], one + OP["i64.le_u"], const(2, "i64") + OP["i64.lt_u"]):
            self.same(prefix + test + suffix, results=1)

    def test_i32_rejection_keeps_the_first_write_and_exact_signed_bounds(self):
        for first in (local_get(0), local_get(1) + local_tee(0)):
            code = rejects_i32(first=first)
            result = clean(code, results=1)[0]
            self.assertEqual(result, first + local_get(0) + OP["i64.extend32_s"] + OP["i64.ne"])
            self.assertLess(len(result), len(code))
        for code in (rejects_i32(low=-(1 << 31) + 1), rejects_i32(high=1 << 31),
                     rejects_i32(second=local_get(1)), rejects_i32(second=call(0)),
                     rejects_i32().replace(OP["i64.lt_s"], OP["i64.lt_u"]),
                     rejects_i32().replace(OP["i64.gt_s"], OP["i64.ge_s"]),
                     rejects_i32().replace(OP["i32.or"], OP["i32.and"])):
            self.same(code, results=1, arity=lambda _: (0, 1))

    def test_only_signed_widening_can_sign_extend_after_wrap(self):
        wrapped = local_get(0) + OP["i32.wrap_i64"]
        self.assertEqual(clean(wrapped + OP["i64.extend_i32_s"], results=1)[0],
                         local_get(0) + OP["i64.extend32_s"])
        self.same(wrapped + OP["i64.extend_i32_u"], results=1)

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_signed_narrowing_boundaries_in_wasm(self):
        module = Module()
        for name, result, code in (("reject", "i32", rejects_i32()),
                                   ("extend", "i64", local_get(0) + OP["i32.wrap_i64"] + OP["i64.extend_i32_s"])):
            index = module.declare_function(("i64",), result, name)
            module.define_function(index, (), clean(code, params=1, results=1)[0])
        script = """
const assert = require("node:assert/strict");
const moduleBytes = require("node:fs").readFileSync(0);
const e = new WebAssembly.Instance(new WebAssembly.Module(moduleBytes)).exports;
for (const x of [-(1n<<63n), -(1n<<32n), -2147483649n, -2147483648n, -1n, 0n,
                 1n, 2147483647n, 2147483648n, 4294967295n, 1n<<32n, (1n<<63n)-1n]) {
    assert.equal(e.reject(x), Number(x < -2147483648n || x > 2147483647n));
    assert.equal(e.extend(x), BigInt.asIntN(32, x));
}
"""
        subprocess.run([NODE, "-e", script], input=module.encode(), timeout=10, check=True)

    def test_unsigned_word_load_preserves_offset_alignment_and_intervening_uses(self):
        for align, offset in ((0, 16), (0, 20), (1, 0), (2, 500)):
            source = local_get(0)
            load = source + memory_op("i32.load", align, offset)
            extend = OP["i64.extend_i32_u"]
            wide = source + memory_op("i64.load32_u", align, offset)
            self.assertEqual(clean(load + extend, results=1)[0], wide)
            self.same(load + OP["i64.extend_i32_s"], results=1)
            self.same(load + local_tee(1) + extend + local_get(1) + extend + OP["i64.add"], results=1)

    def test_unsigned_shift_guard_uses_only_spare_bits_of_the_load(self):
        for bits, width in ((32, 8), (32, 16), (64, 8), (64, 16), (64, 32)):
            kind = f"i{bits}"
            count = const(bits - width, kind)
            source = local_get(0) + memory_op(f"{kind}.load{width}_u", 0, 500)
            shift = count + OP[kind + ".shl"]
            reverse = count + OP[kind + ".shr_u"] + local_get(1) + OP[kind + ".ne"]
            body = source + local_tee(1) + shift + local_tee(2) + reverse + IF + TRAP + END
            with self.subTest(bits=bits, width=width):
                self.assertEqual(clean(body + local_get(2), params=1, results=1, locals_=(kind, kind)),
                                 (source + shift, ()))
                # Both the shifted and unshifted values survive for other uses.
                tail = local_get(1) + local_get(2) + OP[kind + ".xor"]
                self.assertEqual(clean(body + tail, params=1, results=1, locals_=(kind, kind)),
                                 (source + local_tee(1) + shift + local_set(2) + tail, (kind, kind)))

    def test_shift_guards_stay_for_unproven_round_trips(self):
        def checked(load="i64.load32_u", count=32, back=None, result=2, read=1, reverse="i64.shr_u"):
            return (local_get(0) + memory_op(load) + local_tee(1) + const(count, "i64") + OP["i64.shl"]
                    + local_tee(result) + const(count if back is None else back, "i64") + OP[reverse]
                    + local_get(read) + OP["i64.ne"] + IF + TRAP + END + local_get(result))

        for code in (checked(count=33), checked(count=-1), checked(back=31), checked(load="i64.load32_s"),
                     checked(load="i64.load"), checked(result=1), checked(read=2), checked(reverse="i64.shr_s")):
            with self.subTest(code=code):
                self.assertIn(IF + TRAP + END, clean(code, params=3, results=1)[0])

    def test_wrapped_load_keeps_access_width_signedness_and_memarg(self):
        wrap = OP["i32.wrap_i64"]
        for width, align in ((8, 0), (16, 1), (32, 2)):
            for sign in ("s", "u"):
                wide = f"i64.load{width}_{sign}"
                narrow = "i32.load" if width == 32 else f"i32.load{width}_{sign}"
                for offset in (0, 500):
                    source = local_get(0) + memory_op(wide, align, offset)
                    expected = local_get(0) + memory_op(narrow, align, offset)
                    self.assertEqual(clean(source + wrap, results=1)[0], expected)
                    self.same(source + local_tee(1) + wrap + local_get(1) + wrap + OP["i32.add"], results=1)
        self.same(local_get(0) + memory_op("i64.load") + wrap, results=1)

    def test_widened_sum_keeps_only_live_temporaries_and_preserves_memarg(self):
        for width, align in ((8, 0), (16, 1)):
            load = local_get(0) + memory_op(f"i32.load{width}_u", align, 500)
            wide = local_get(0) + memory_op(f"i64.load{width}_u", align, 500)
            extend = OP["i64.extend_i32_u"]
            add = OP["i64.add"]
            original = load + local_set(2) + local_get(1) + local_get(2) + extend
            self.assertEqual(clean(original + add, results=1, locals_=("i32",)), (wide + local_get(1) + add, ()))
            again = local_get(2) + extend + add
            self.assertEqual(clean(original + add + again, results=1, locals_=("i32",)),
                             (load + local_tee(2) + extend + local_get(1) + add + again, ("i32",)))
            self.same(original + OP["i64.sub"], results=1, locals_=("i32",))
            self.same(load + OP["i64.extend_i32_s"], results=1)
            self.same(local_get(0) + memory_op(f"i32.load{width}_s") + extend, results=1)

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_widened_sum_in_wasm_preserves_last_byte_and_trap(self):
        module = Module()
        module.declare_memory(1, export="memory")
        original = (local_get(0) + memory_op("i32.load8_u", offset=1) + local_set(2)
                    + local_get(1) + local_get(2) + OP["i64.extend_i32_u"] + OP["i64.add"])
        for name, (code, slots) in (("before", (original, ("i32",))),
                                    ("after", clean(original, results=1, locals_=("i32",)))):
            index = module.declare_function(("i32", "i64"), "i64", name)
            module.define_function(index, slots, code)
        for sign in ("s", "u"):
            byte = local_get(0) + memory_op(f"i64.load8_{sign}", offset=1) + OP["i32.wrap_i64"]
            index = module.declare_function(("i32",), "i32", f"byte_{sign}")
            module.define_function(index, (), clean(byte, params=1, results=1)[0])
        word = local_get(0) + memory_op("i32.load", 0, 16) + OP["i64.extend_i32_u"]
        for name, body in (("word", word), ("wide", clean(word, params=1, results=1)[0])):
            index = module.declare_function(("i32",), "i64", name)
            module.define_function(index, (), body)
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
new Uint8Array(e.memory.buffer).fill(255, 65532);
assert.equal(e.byte_s(65534), -1);
assert.equal(e.byte_u(65534), 255);
assert.throws(() => e.byte_u(65535), WebAssembly.RuntimeError);
for (const read of [e.word, e.wide]) {
    assert.equal(read(65516), 4294967295n);
    assert.equal(read(65515), 4294967040n);
    assert.throws(() => read(65517), WebAssembly.RuntimeError);
}
for (const sum of [e.before, e.after]) {
    assert.equal(sum(65534, 0n), 255n);
    assert.equal(sum(65534, -1n), 254n);
    assert.throws(() => sum(65535, 0n), WebAssembly.RuntimeError);
}
"""
        subprocess.run([NODE, "-e", script], input=module.encode(), timeout=10, check=True)

    def test_a_local_read_right_behind_its_write_is_teed(self):
        write = call(2) + local_set(2)
        self.assertEqual(clean(write + local_get(2) + call(1) + local_get(2) + call(1), locals_=("i32",))[0],
                         call(2) + local_tee(2) + call(1) + local_get(2) + call(1))
        self.assertEqual(clean(write + local_get(2) + call(1), locals_=("i32",)), (call(2) + call(1), ()))
        self.same(write + LOOP + local_get(2) + br_if(0) + END, locals_=("i32",))

    def test_locals_are_grouped_and_parameters_keep_their_index(self):
        code = b"".join(local_get(0) + local_tee(slot) + DROP + call(2) + local_get(slot) + call(1)
                        for slot in (2, 3, 4, 6))
        result, locals_ = clean(code, locals_=("i64", "i32", "i64", "f64", "i32"))
        self.assertEqual(locals_, ("i32", "i32", "i64", "i64"))
        self.assertEqual(result, b"".join(local_get(0) + local_set(slot) + call(2) + local_get(slot) + call(1)
                                          for slot in (4, 2, 5, 3)))

    def test_hot_locals_take_the_short_indices(self):
        code = b"".join(local_get(slot) + call(1) for slot in range(200)) + (local_get(199) + call(1)) * 3
        result, locals_ = clean(code, params=0, locals_=("i32",) * 200)
        self.assertEqual(len(locals_), 200)
        self.assertTrue(result.endswith((local_get(127) + call(1)) * 3))

    def test_undecodable_code_is_unchanged(self):
        code = RETURN + b"\xfd\x0c" + bytes(16) + DROP
        self.assertEqual(clean(code, locals_=("i64", "i32")), (code, ("i64", "i32")))


SOURCE = """import "base:mem"

error Fault { Low = "low", High = "high" }

fn pick(items: []i32, at: i32) -> Fault!i32 {
    if at < 0 { fail Fault.Low }
    if at > 90 { fail Fault.High }
    return items[at as usize]
}

fn probe(at: i32) -> i32 {
    let items = [4]i32 { 5, 2147483647, 7, 8 }
    let value = pick(view(items), at) catch |why| {
        if why == Fault.Low { return -1 }
        return -2
    }
    return value + 1
}

fn collect(count: i32) -> mem.Error!i32 {
    mut heap = system_allocator()
    mut values = try buffer.reserve(i32, mut heap, 1)
    mut i = 0
    while i < count {
        if i == 7 { return i * 100 }
        try buffer.push(mut values, i)
        i += 1
    }
    mut total = 0
    for value in values { total += value }
    return total
}

fn gather(count: i32) -> i32 { return collect(count) catch -9 }

fn main() -> i32 { return probe(0) + gather(3) }
"""


def build(ir, passes=True, **flags):
    backend = DirectWasmBackend(ir)
    for name, value in flags.items():
        setattr(backend, name, value)
    if passes:
        return backend.generate()
    with mock.patch.object(direct_wasm, "tidy", lambda code, params, results, locals_, arity: (code, locals_)):
        return backend.generate()


class ModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        source = Path(cls.folder.name) / "tidy.crk"
        source.write_text(SOURCE)
        cls.ir = checked(source)

    def test_module_is_smaller_verified_and_deterministic(self):
        after = build(self.ir, audit_ir=True)[0]
        self.assertLess(len(after), len(build(self.ir, passes=False)[0]))
        self.assertEqual(after, build(self.ir)[0])

    def test_debug_modules_do_not_run_the_pass(self):
        with mock.patch.object(direct_wasm, "tidy", side_effect=AssertionError("debug code was rewritten")):
            build(self.ir, trap_reports=True)
            build(self.ir, trap_reports=True, line_table=True)

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_values_errors_and_traps_match(self):
        script = """const fs=require('fs');for(const f of process.argv.slice(1)){let v;
try{v=new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(f)),{}).exports.uni_run()}
catch(x){if(!(x instanceof WebAssembly.RuntimeError))throw x;v='trap: '+x.message}console.log(v)}"""
        entry = "return probe(0) + gather(3)"
        calls = [f"probe({at})" for at in (-1, 0, 1, 2, 4, 91)] + [f"gather({count})" for count in (0, 3, 7, 8)]
        folder, paths = Path(self.folder.name), {False: [], True: []}
        for number, text in enumerate(calls):
            source = folder / f"case{number}.crk"
            source.write_text(SOURCE.replace(entry, f"return {text}"))
            ir = checked(source)
            for passes, built in paths.items():
                built.append(folder / f"case{number}.{passes}.wasm")
                built[-1].write_bytes(build(ir, passes)[0])
        seen = []
        for built in paths.values():
            run = subprocess.run([NODE, "-e", script, *map(str, built)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            seen.append(run.stdout.splitlines())
        self.assertEqual(seen[0], seen[1])
        self.assertEqual([seen[1][at] for at in (0, 1, 3, 5, 6, 7, 8, 9)], ["-1", "6", "8", "-2", "0", "3", "21", "700"])
        # Signed overflow of the largest value and an index past the array.
        self.assertTrue(seen[1][2].startswith("trap: ") and seen[1][4].startswith("trap: "), seen[1])


if __name__ == "__main__":
    unittest.main()
