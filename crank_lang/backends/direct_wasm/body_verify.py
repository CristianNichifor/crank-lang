"""Read-only checks of encoded Wasm: bodies, the assembled module and what a rewrite deleted."""
from itertools import accumulate

from crank_lang.backends.direct_wasm.wasm_abi import value_type
from crank_lang.backends.shared.wasm_binary import uleb
from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, GLOBAL_GET, GLOBAL_SET, IF,
    LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP, UNREACHABLE, Unsupported, _instructions, _structure,
)
from crank_lang.backends.shared.wasm_reader import WasmReader
from crank_lang.frontend.frontend import VOID
from crank_lang.ir.pass_verify import failure


def wasm_body(stage, function, node, code, locals_count, module, *, dead=(), lines=()):
    def invalid(reason):
        failure(stage, function, node, reason, target="direct-wasm")

    try:
        instructions = _structure(code)
    except Unsupported as error:
        invalid(f"missing instruction validation evidence ({error})")
    # Each opcode belongs to one check, and most belong to none. The module is
    # not written during the walk, so its sizes are read once.
    depth = []
    globals_count, functions_count = len(module._globals), len(module._functions)
    for op, index, raw in instructions:
        if op not in _CHECKED:
            continue
        if op in _LOCAL:
            if index >= locals_count:
                invalid(f"Wasm local {index} is outside the {locals_count} declared slots")
        elif op in _OPENING:
            depth.append(op)
        elif op == END:
            if not depth:
                invalid("Wasm body has an unmatched end")
            depth.pop()
        elif op in _GLOBAL:
            if index >= globals_count:
                invalid(f"Wasm global {index} is not declared")
        elif op == CALL:
            if index >= functions_count or index in dead:
                invalid(f"Wasm call names missing function {index}")
        elif op in _BRANCH:
            if index > len(depth):
                invalid(f"Wasm branch depth {index} has no enclosing target")
        elif op == ELSE:
            if not depth or depth[-1] != IF:
                invalid("Wasm else has no unmatched if")
            depth[-1] = ELSE
        elif op == BR_TABLE:
            operand = WasmReader(raw[1:])
            if any(operand.leb() > len(depth) for _ in range(operand.leb() + 1)):
                invalid("Wasm branch table has a missing target")
        else:
            operand = WasmReader(raw[1:])
            if operand.leb() >= len(module._signatures) or operand.leb() != 0:
                invalid("Wasm indirect call has an invalid signature or table index")
    if depth:
        invalid("Wasm body has an unclosed control block")
    if lines:
        # Only the last pass before assembly and the assembled module carry
        # source ranges, so the other passes skip the instruction offsets.
        boundaries = set(starts(instructions))
        for offset, file, line in lines:
            if offset not in boundaries or not file or line < 1:
                invalid("Wasm statement source range does not start on an instruction")


_CALL_INDIRECT = 0x11
_LOCAL = frozenset((LOCAL_GET, LOCAL_SET, LOCAL_TEE))
_GLOBAL = frozenset((GLOBAL_GET, GLOBAL_SET))
_BRANCH = frozenset((BR, BR_IF))
_OPENING = frozenset((BLOCK, LOOP, IF))
_CHECKED = _LOCAL | _GLOBAL | _BRANCH | _OPENING | {CALL, _CALL_INDIRECT, BR_TABLE, ELSE, END}


def starts(instructions):
    """The code offset each instruction starts at, in order. The end of the
    code is not one of them."""
    if not instructions:
        return []
    sizes = [len(item[2]) for item in instructions]
    del sizes[-1]
    return list(accumulate(sizes, initial=0))


def wasm_module(stage, backend):
    module = backend.module
    names = {index: name for name, index in backend.functions.items()}
    for index in (*module._table, *(index for kind, index in module._exports.values() if kind == 0),
                  *module._function_names, *module._local_names, *module._places):
        if not 0 <= index < len(module._functions):
            failure(stage, names.get(index, f"Wasm index {index}"), None,
                    "table, export or debug data names a missing function", target="direct-wasm")
    for index in range(len(module._imports), len(module._functions)):
        name = names.get(index, f"Wasm index {index}")
        fn = backend.ir.functions.get(name)
        if index not in module._bodies:
            failure(stage, name, fn, "Wasm definition has no body", target="direct-wasm")
        try:
            reader = WasmReader(module._bodies[index])
            count = len(module._signatures[module._functions[index]][0])
            for _ in range(reader.leb()):
                count += reader.leb()
                if reader.byte() not in (0x7f, 0x7e, 0x7d, 0x7c, 0x7b):
                    failure(stage, name, fn, "unknown Wasm local carrier", target="direct-wasm")
        except (ValueError, IndexError) as error:
            failure(stage, name, fn, f"invalid Wasm function declaration ({error})", target="direct-wasm")
        if not reader or reader.data[-1] != 0x0b:
            failure(stage, name, fn, "Wasm function lacks its terminating end", target="direct-wasm")
        if any(not 0 <= slot < count for slot in module._local_names.get(index, ())):
            failure(stage, name, fn, "Wasm debug name refers to an undeclared local", target="direct-wasm")
        start = reader.pos
        lines = [(offset - start, file, line) for offset, file, line in module._lines.get(index, ())]
        wasm_body(stage, name, fn, reader.data[start:-1], count, module, lines=lines)


def wasm_mask_rewrite(function, node, before, after):
    """Replay the masked-range deletions from the guard back to the local write."""
    if before == after:
        return

    def constant(raw, bits):
        reader = WasmReader(raw)
        reader.byte()
        return reader.leb(bits, signed=True)

    def rejected():
        failure("Wasm masked range validation", function, node,
                "rewrite changed instructions outside a proved mask guard", target="direct-wasm")

    try:
        original = _instructions(before)
        removed = set()
        for start in range(len(original) - 5):
            window = original[start:start + 6]
            ops = tuple(item[0] for item in window)
            if ops == (LOCAL_GET, 0x41, 0x4f, IF, UNREACHABLE, END):
                const, bit_and, bits = 0x41, 0x71, 32
            elif ops == (LOCAL_GET, 0x42, 0x5a, IF, UNREACHABLE, END):
                const, bit_and, bits = 0x42, 0x83, 64
            else:
                continue
            if window[3][1] != 0x40:
                continue
            local = window[0][1]
            write = start - 1
            while write >= 0 and original[write][0] == LOCAL_SET and original[write][1] != local:
                write -= 1
            if (write < 2 or original[write][0] != LOCAL_SET or original[write][1] != local
                    or original[write - 1][0] != bit_and or original[write - 2][0] != const):
                continue
            mask = constant(original[write - 2][2], bits)
            limit = constant(window[1][2], bits)
            if 0 <= mask < limit:
                removed.update(range(start, start + 6))
        expected = b"".join(raw for position, (_, _, raw) in enumerate(original) if position not in removed)
    except (ValueError, Unsupported):
        rejected()
    if after != expected:
        rejected()


def wasm_boolean(fn, node, code, left, rhs):
    # Literal binary encoding, independent of the emitter's opcode table.
    # The RHS includes the branch-local unwind in the memory emitter.
    true, false = (rhs, b"\x41\x00") if node.value == "and" else (b"\x41\x01", rhs)
    if code != left + b"\x04\x7f" + true + b"\x05" + false + b"\x0b":
        failure("Wasm conditional sequencing", fn, node, "short-circuit RHS or branch polarity changed")


def wasm_held_catch(fn, node, code, held, fallback=None):
    """Held unions use the failed and success locals, never a payload reload."""
    expected = b"\x20" + uleb(held.code)
    if fallback is None:
        # Distinct literal fallback values make the comparison a failure test.
        left, right = node.children
        if (node.value != "!=" or left.value != "catch" or right.value != "catch"
                or left.children[0].attrs.get("binding") != right.children[0].attrs.get("binding")
                or any(side.children[1].kind != "literal" for side in (left, right))
                or left.children[1].value == right.children[1].value
                or left.attrs["resolved"].name in {"f32", "f64"}):
            failure("Wasm catch sequencing", fn, node, "invalid folded failure test")
        expected += b"\x41\x00\x47"
    else:
        width = {"i32": b"\x7f", "i64": b"\x7e", "f32": b"\x7d", "f64": b"\x7c"}[value_type(node.attrs["resolved"])]
        if node.children[1].kind != "literal" or held.value is None or held.code == held.value:
            failure("Wasm catch sequencing", fn, node, "invalid held result")
        expected += b"\x04" + width + fallback + b"\x05\x20" + uleb(held.value) + b"\x0b"
    if code != expected:
        failure("Wasm catch sequencing", fn, node, "held error code or success local changed")


def wasm_catch(fn, node, code, source, original, offset, fallback, unwind, success, clear, owns):
    """The failed arm alone runs the fallback and its temporary destructors."""
    if owns and not clear:
        failure("Wasm catch sequencing", fn, node, "missing source disarm after catch")
    expected = source + b"\x22" + uleb(original) + b"\x28\x00" + uleb(offset) + b"\x04\x40"
    expected += fallback + unwind
    if node.attrs["resolved"] != VOID:
        if not success:
            failure("Wasm catch sequencing", fn, node, "missing success transfer")
        expected += b"\x05" + success
    if code != expected + b"\x0b" + clear:
        failure("Wasm catch sequencing", fn, node, "fallback, unwind or success transfer escaped its arm")
