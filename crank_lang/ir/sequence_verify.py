"""Replay evaluation order and conditional regions before consuming backend recipes."""
from crank_lang.backends.shared.backend_sequence import Gate, StepKind as K
from crank_lang.ir.pass_verify import failure
from crank_lang.semantics.ownership import owns


def eager(fn, operands, steps):
    if len(steps) != len(operands):
        failure("operand sequencing", fn, operands[0] if operands else None, "lost or duplicated eager operand")
    for i, step in enumerate(steps):
        if step.kind != K.EVALUATE or step.index != i or step.body:
            failure("operand sequencing", fn, operands[i], "eager evaluation out of source order")


def call(fn, node, params, records, steps, foreign=False):
    """Each operand must finish before the next, with all transfers delayed until invoke."""
    staged = []
    position = 0

    def require(kind, index):
        nonlocal position
        if (position == len(steps) or steps[position].kind != kind
                or steps[position].index != index or steps[position].body):
            failure("call sequencing", fn, node, f"expected {kind.value} for operand {index} at step {position}")
        position += 1

    for i, param in enumerate(params):
        if param.readonly:
            require(K.READONLY_BORROW, i)
        elif param.mutable:
            require(K.MUTABLE_PLACE, i)
            if param.ty.name == "slice":
                require(K.ADAPT, i)
                require(K.CAPTURE_VALUE, i)
            else:
                require(K.CAPTURE_ADDRESS, i)
        elif param.ty.name == "slice":
            require(K.BORROW, i)
            if foreign:
                require(K.CAPTURE_VALUE, i)
        else:
            require(K.EVALUATE, i)
            require(K.ADAPT, i)
            if foreign:
                require(K.CAPTURE_VALUE, i)
            if owns(param.ty, records):
                require(K.STAGE_OWNER, i)
                require(K.CLEAR_SOURCE, i)
                staged.append(i)
    for i in staged:
        require(K.HANDOFF_OWNER, i)
    require(K.INVOKE, None)
    if position != len(steps):
        failure("call sequencing", fn, node, "work follows call handoff")


def conditional(fn, node, steps):
    gate = {"and": Gate.TRUE, "or": Gate.FALSE, "catch": Gate.FAILED}[node.value]
    outer = [(K.EVALUATE, 0), (K.INITIALIZE_RESULT, 0), (K.BRANCH, 0)]
    if node.value == "catch":
        outer.append((K.CLEAR_SOURCE, 0))
    if ([(s.kind, s.index) for s in steps] != outer or steps[1].operator != node.value
            or steps[2].gate != gate or any(s.body for s in steps if s.kind != K.BRANCH)):
        failure("conditional sequencing", fn, node, "short-circuit gate or left evaluation changed")
    body = steps[2].body
    if ([(s.kind, s.index) for s in body] != [(K.ENTER_SCOPE, None), (K.EVALUATE, 1),
                                             (K.SET_RESULT, 1), (K.CLEAR_SOURCE, 1), (K.CLEANUP_BRANCH, None)]
            or any(s.body for s in body)):
        failure("conditional sequencing", fn, node.children[1], "invalid short-circuit RHS lifetime")


def wasm_boolean(fn, node, code, left, rhs):
    # Literal binary encoding, independent of the emitter's opcode table.
    # The RHS includes the branch-local unwind in the memory emitter.
    true, false = (rhs, b"\x41\x00") if node.value == "and" else (b"\x41\x01", rhs)
    if code != left + b"\x04\x7f" + true + b"\x05" + false + b"\x0b":
        failure("Wasm conditional sequencing", fn, node, "short-circuit RHS or branch polarity changed")


def wasm_held_catch(fn, node, code, held, fallback=None):
    """Held unions use the failed and success locals, never a payload reload."""
    from crank_lang.backends.direct_wasm.wasm_binary import uleb
    from crank_lang.backends.direct_wasm.wasm_abi import value_type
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
    from crank_lang.backends.direct_wasm.wasm_binary import uleb
    from crank_lang.frontend.frontend import VOID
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


def empty_catch_cleanup(fn, node, scope):
    if any(not owner.forgotten for owner in scope.owners):
        failure("Wasm catch sequencing", fn, node, "missing fallback owner cleanup")
