"""Count matches and sum bytes using word loads within the slice."""
from crank_lang.backends.shared.wasm_binary import (
    BLOCK_VOID, OP, const, local_get, local_set, local_tee, memory_op, uleb,
)
from crank_lang.frontend.frontend import Ty


_BYTE = Ty("u8")
_BYTES = Ty("slice", _BYTE)
_COUNTS = (Ty("usize"), Ty("u64"))


def reduction(loop):
    """Recognize a wrapping byte sum or a conditional wrapping count.

    The counter may start anywhere. Combining the additions is valid modulo
    2**64. Checked addition, extra effects and alternate control flow must
    keep the original per-element execution and trap order.
    """
    body = loop.attrs["body"]
    if len(body) != 1 or loop.children[0].attrs["resolved"] != _BYTES:
        return None
    update, needle = body[0], None
    if update.kind == "if":
        branch = update
        if branch.attrs.get("else") or branch.attrs.get("match_scope") or len(branch.attrs["body"]) != 1:
            return None
        test = branch.children[0]
        if test.kind != "binary" or test.value != "==":
            return None
        byte, needle = test.children
        if byte.kind == "literal":
            byte, needle = needle, byte
        if (needle.kind != "literal" or needle.attrs["resolved"] != _BYTE
                or type(needle.value) is not int or not 0 <= needle.value <= 255):
            return None
        update = branch.attrs["body"][0]
    if update.kind != "assign" or update.value != "=":
        return None
    target, call = update.children
    if (target.kind != "name" or "binding" not in target.attrs or target.attrs["resolved"] not in _COUNTS
            or call.kind != "call" or "indirect" in call.attrs or call.attrs.get("callee") != "int.wrapping_add"
            or len(call.children) != 3):
        return None
    function, old, addend = call.children
    if (function.kind != "name" or function.value != "int.wrapping_add"
            or old.kind != "name" or old.attrs.get("binding") != target.attrs["binding"]
            or any(node.attrs["resolved"] != target.attrs["resolved"] for node in (call, old, addend))):
        return None
    if needle is None:
        if addend.kind != "cast" or len(addend.children) != 1:
            return None
        byte = addend.children[0]
    elif addend.kind != "literal" or addend.value != 1:
        return None
    if (byte.kind != "name" or byte.attrs.get("binding") != loop.attrs["binding"]
            or byte.attrs["resolved"] != _BYTE):
        return None
    return target.value, None if needle is None else needle.value


def _sum_words(count, mask, word, cursor, end, length):
    """Sum a slice of at least eight bytes, then exit the outer byte loop.

    Start with 1..8 bytes so the remainder is a multiple of eight. Read
    one full word at the original cursor, keeping only those first bytes.
    A Wasm i64 shift uses the low six bits, so -8 * length shifts out
    exactly the overlap with the next word, including zero for multiples
    of eight. Every subsequent load ends at or before the slice end.
    """
    code = local_get(cursor) + memory_op("i64.load", 0)
    code += local_get(length) + const(-8, "i64") + OP["i64.mul"] + OP["i64.shl"] + local_set(word)
    # Round length - 1 down to the remaining number of whole bytes in
    # eight-byte groups. This distance fits in i32 even for a 4 GiB view.
    # Subtract it modulo 2**32 in case the one-past address is zero.
    code += local_get(end) + local_get(length) + OP["i32.wrap_i64"]
    code += const(1, "i32") + OP["i32.sub"] + const(-8, "i32") + OP["i32.and"]
    code += OP["i32.sub"] + local_set(cursor)
    code += const(0x00ff00ff00ff00ff, "i64") + local_set(mask) + OP["loop"] + BLOCK_VOID
    # Each 16-bit lane gets two adjacent bytes, at most 510. Multiplication
    # sums the lanes into the high lane. Even 8 * 255 cannot carry.
    code += local_get(count) + local_get(word) + local_get(mask) + OP["i64.and"]
    code += local_get(word) + const(8, "i64") + OP["i64.shr_u"] + local_get(mask) + OP["i64.and"]
    code += OP["i64.add"] + const(0x0001000100010001, "i64") + OP["i64.mul"]
    code += const(48, "i64") + OP["i64.shr_u"] + OP["i64.add"] + local_set(count)
    code += local_get(cursor) + local_get(end) + OP["i32.eq"] + OP["br_if"] + uleb(2)
    code += local_get(cursor) + memory_op("i64.load", 0) + local_set(word)
    code += local_get(cursor) + const(8, "i32") + OP["i32.add"] + local_set(cursor)
    return code + OP["br"] + uleb(0) + OP["end"] + OP["end"]


def count_prefix(emitter, loop, cursor, end, length):
    """Consume a stable byte slice in words. Only counts need a scalar tail.

    Called inside the scalar loop's outer block, after its empty check.
    The cursor and exclusive end are wasm32 addresses. After the first
    word, the remaining length is strictly less than 2**32, so unsigned
    end - cursor is exact even if the one-past address wrapped to zero.
    """
    if emitter.backend.line_table or loop.children[0].attrs.get("binding") not in emitter.stable_views:
        return b""
    match = reduction(loop)
    if match is None or "int.wrapping_add" in emitter.backend.ir.functions:
        return b""
    name, byte = match
    count = emitter.env.get(name)
    if type(count) is not int or count in emitter.param_caches:
        return b""

    mask, word = emitter.local(Ty("u64")), emitter.local(Ty("u64"))
    code = local_get(length) + const(8, "i64") + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID
    if byte is None:
        emitter.word_sum = True
        return code + _sum_words(count, mask, word, cursor, end, length)
    code += const(0x7f7f7f7f7f7f7f7f, "i64") + local_set(mask) + OP["loop"] + BLOCK_VOID
    code += local_get(count) + local_get(cursor) + memory_op("i64.load", 0)
    if byte:
        code += const(byte * 0x0101010101010101, "i64") + OP["i64.xor"]
    # For each XOR byte x, (x & 127) + 127 never carries into its
    # neighbor. Its high bit detects any nonzero low seven bits. OR in
    # the original high bit and set the low seven bits before inverting.
    # This leaves exactly one bit per match, even for adjacent 0 and 1.
    code += local_tee(word) + local_get(mask) + OP["i64.and"] + local_get(mask) + OP["i64.add"]
    code += local_get(word) + OP["i64.or"] + local_get(mask) + OP["i64.or"] + const(-1, "i64")
    code += OP["i64.xor"] + OP["i64.popcnt"]
    code += OP["i64.add"] + local_set(count)
    code += local_get(end) + local_get(cursor) + const(8, "i32") + OP["i32.add"] + local_tee(cursor)
    code += OP["i32.sub"] + const(8, "i32") + OP["i32.ge_u"] + OP["br_if"] + uleb(0) + OP["end"]
    return code + local_get(cursor) + local_get(end) + OP["i32.eq"] + OP["br_if"] + uleb(1) + OP["end"]
