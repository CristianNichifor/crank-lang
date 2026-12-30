"""The Direct Wasm frame passes do less work and emit the same bytes."""
import random
import unittest
from collections import Counter
from unittest import mock

from crank_lang.backends.shared.wasm_binary import OP, const, global_get, global_set, local_get, local_set, local_tee, memory_op
from crank_lang.backends.direct_wasm import wasm_code, wasm_frame
from crank_lang.backends.direct_wasm.wasm_code import Unsupported, _decode, decode

VOID = b"\x40"
# Local 1 is the frame of 32 bytes, local 0 the stack pointer to restore.
FRAME = (global_get(0) + local_tee(0) + const(32, "i32") + OP["i32.sub"] + local_tee(1) + global_set(0))
LEAVE = local_get(0) + global_set(0)
SINK = OP["drop"]
ADD = OP["i32.add"]


def store(offset, value, base=1, kind="i32"):
    return local_get(base) + const(value, kind) + memory_op(kind + ".store", offset=offset)


def load(offset, base=1, kind="i32"):
    return local_get(base) + memory_op(kind + ".load", offset=offset)


def raw(instructions):
    return b"".join(item[2] for item in instructions)


def forward_decoding_each_round(code):
    """forward_frame_cells as it was: every round decodes the joined bytes."""
    if not code or code[0] != wasm_frame.GLOBAL_GET:
        return code
    try:
        for _ in range(wasm_frame._ROUNDS):
            instructions = decode(code)
            frame = wasm_frame._frame(instructions)
            if frame is None:
                return code
            root, offsets, single = frame
            kept, changed = wasm_frame._forward(instructions, root, offsets, single)
            removed = wasm_frame._dead_stores(kept, offsets, single)
            if not changed and not removed:
                return code
            code = raw(kept)
    except Unsupported:
        pass
    return code


def dead_locals_counting_each_time(kept, offsets, single):
    """_dead_locals as it was: uses counted and the scan restarted per removal."""
    get, put, tee = wasm_frame.LOCAL_GET, wasm_frame.LOCAL_SET, wasm_frame.LOCAL_TEE
    removed, again = False, True
    while again:
        again = False
        uses = Counter(item[1] for item in kept if item[0] in (get, put, tee))
        for at, (op, immediate, _) in enumerate(kept):
            if op != put or uses[immediate] != 1:
                continue
            if immediate in single and at and kept[at - 1][0] in wasm_frame._CONST_BLOCK:
                del kept[at - 1:at + 1]
                removed = again = True
                break
            if immediate not in offsets:
                continue
            start = at - 1
            if at >= 3 and kept[at - 1][0] == wasm_frame._I32_ADD and kept[at - 2][0] == wasm_frame._I32_CONST:
                start = at - 3
            if start >= 0 and kept[start][0] == get and kept[start][1] in offsets:
                del kept[start:at + 1]
                removed = again = True
                break
    return removed


DERIVE_4 = local_get(1) + const(8, "i32") + ADD + local_set(4)
DERIVE_5 = local_get(4) + const(4, "i32") + ADD + local_set(5)
CONSTANT_IF = load(4) + OP["if"] + VOID + store(8, 1) + OP["end"]
BODIES = (
    store(4, 7) + load(4) + SINK,
    store(12, 5) + DERIVE_4 + load(4, base=4) + SINK,
    store(12, 5) + DERIVE_4 + DERIVE_5 + load(0, base=5) + SINK,
    store(4, 7) + CONSTANT_IF,
    store(4, 0) + CONSTANT_IF + load(8) + SINK,
    const(3, "i32") + local_set(6) + store(4, 7) + local_get(6) + SINK + load(4) + SINK,
    store(0, 9, kind="i64") + load(0, kind="i64") + SINK + store(8, 2) + load(8) + SINK,
    store(4, 7) + local_get(3) + OP["if"] + VOID + store(4, 9) + OP["end"] + load(4) + SINK,
    store(4, 7) + local_get(1) + local_get(3) + memory_op("i32.store", offset=4) + load(4) + SINK,
    store(32, 7) + load(32) + SINK,
    store(4, 7) + local_get(1) + OP["call"] + b"\x00" + load(4) + SINK,
)


class ForwardFrameCellsRounds(unittest.TestCase):
    def test_rounds_on_kept_instructions_emit_the_bytes_of_decoding_each_round(self):
        changed = 0
        for body in BODIES:
            code = FRAME + body + LEAVE
            expected = forward_decoding_each_round(code)
            self.assertEqual(wasm_frame.forward_frame_cells(code), expected, code.hex())
            changed += expected != code
        self.assertGreaterEqual(changed, 5)

    def test_known_results(self):
        self.assertEqual(wasm_frame.forward_frame_cells(FRAME + BODIES[0] + LEAVE),
                         FRAME + const(7, "i32") + SINK + LEAVE)
        self.assertEqual(wasm_frame.forward_frame_cells(FRAME + BODIES[1] + LEAVE),
                         FRAME + const(5, "i32") + SINK + LEAVE)
        kept = FRAME + BODIES[9] + LEAVE
        self.assertIs(wasm_frame.forward_frame_cells(kept), kept)

    def test_code_is_decoded_once_however_many_rounds_change_it(self):
        for body in BODIES[:5]:
            code = FRAME + body + LEAVE
            wasm_code._DECODED.clear()
            with mock.patch.object(wasm_code, "_decode", wraps=_decode) as decoded:
                result = wasm_frame.forward_frame_cells(code)
                self.assertNotEqual(result, code)
                self.assertEqual(decode(result), _decode(result))
            decoded.assert_called_once_with(code)

    def test_a_round_that_stops_keeps_the_rounds_before_it(self):
        code = FRAME + BODIES[0] + LEAVE
        real, calls = wasm_frame._frame, []

        def second_round_fails(instructions):
            calls.append(len(instructions))
            if len(calls) == 2:
                raise Unsupported("second round")
            return real(instructions)

        with mock.patch.object(wasm_frame, "_frame", side_effect=second_round_fails):
            result = wasm_frame.forward_frame_cells(code)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result, FRAME + const(7, "i32") + SINK + LEAVE)


class FrameStoreAddresses(unittest.TestCase):
    def test_each_store_address_is_looked_up_once(self):
        code = FRAME + store(4, 7) + store(8, 1) + store(16, 2, kind="i64") + load(4) + SINK + LEAVE
        instructions = decode(code)
        with mock.patch.object(wasm_frame, "_address_at", side_effect=wasm_frame._address_at) as looked:
            frame = wasm_frame._frame(instructions)
        self.assertEqual(looked.call_count, 3)
        self.assertIsNotNone(frame)
        self.assertEqual(frame[0], 1)
        self.assertEqual(frame[1], {1: 0})

    def test_store_outside_the_frame_is_still_refused(self):
        self.assertIsNone(wasm_frame._frame(decode(FRAME + store(28, 1, kind="i64") + LEAVE)))
        self.assertIsNotNone(wasm_frame._frame(decode(FRAME + store(24, 1, kind="i64") + LEAVE)))

    def test_address_stored_as_a_value_is_still_refused(self):
        leak = local_get(3) + local_get(1) + memory_op("i32.store")
        self.assertIsNone(wasm_frame._frame(decode(FRAME + leak + LEAVE)))


class DeadLocals(unittest.TestCase):
    OFFSETS = {1: 0, 4: 8, 5: 12}
    SINGLE = {6, 7}

    def both(self, code):
        new, old = decode(code), decode(code)
        self.assertEqual(wasm_frame._dead_locals(new, self.OFFSETS, self.SINGLE),
                         dead_locals_counting_each_time(old, self.OFFSETS, self.SINGLE), code.hex())
        self.assertEqual(raw(new), raw(old), code.hex())
        return raw(new)

    def test_chain_of_definitions_goes_from_the_last_back(self):
        self.assertEqual(self.both(SINK + DERIVE_4 + DERIVE_5 + SINK), SINK + SINK)

    def test_definition_still_read_stays(self):
        code = DERIVE_4 + DERIVE_5 + local_get(5) + SINK
        self.assertEqual(self.both(code), code)
        self.assertEqual(self.both(DERIVE_4 + local_get(4) + SINK + DERIVE_5), DERIVE_4 + local_get(4) + SINK)

    def test_constant_uncovered_by_a_removal_lets_the_next_definition_go(self):
        code = const(1, "i32") + const(2, "i32") + local_set(6) + local_set(7)
        self.assertEqual(self.both(code), b"")

    def test_definition_in_front_goes_after_its_last_reader(self):
        code = DERIVE_4 + SINK + local_get(4) + local_set(5) + const(3, "i64") + local_set(6)
        self.assertEqual(self.both(code), SINK)

    def test_same_removals_as_counting_uses_per_removal(self):
        chance = random.Random(488)
        pieces = ([const(value, "i32") for value in (0, 8)] + [const(1, "i64"), ADD, SINK]
                  + [local_get(local) for local in (1, 4, 5, 6, 7, 9)]
                  + [local_set(local) for local in (4, 5, 6, 7, 9)] * 2
                  + [DERIVE_4, DERIVE_5, const(2, "i32") + local_set(6), local_get(5) + local_set(4)])
        removals = 0
        for _ in range(400):
            code = b"".join(chance.choice(pieces) for _ in range(chance.randint(1, 14)))
            removals += self.both(code) != code
        self.assertGreater(removals, 20)


if __name__ == "__main__":
    unittest.main()
