"""Read-only replay of Direct Wasm element addresses at instruction emission."""
from crank_lang.backends.shared.wasm_binary import (
    BLOCK_VOID, OP, call, const, local_get, local_set, local_tee, memory_op,
)
from crank_lang.ir import pass_verify


def _require(emitter, node, condition, reason):
    if not condition:
        pass_verify.failure("index emission", emitter.fn.value, node, reason, target="direct-wasm")


def proven(emitter, source, index, size=None):
    """Match the consumed bytes to a successful proof for this exact access.

    Nested index emission can run another proof, so give each invocation
    its own evidence slot. Never re-evaluate an index to reconstruct bytes.
    """
    outer = getattr(emitter, "index_evidence", None)
    emitter.index_evidence = None
    try:
        if size is None:
            code = emitter.proven_index(source, index)
        else:
            code = emitter.proven_array_index(index, size)
        if code is not None:
            evidence = emitter.index_evidence
            _require(emitter, index, evidence and evidence[0] is index and evidence[1] == size
                     and evidence[2] is (source if size is None else None) and evidence[3] == code, "unchecked index lacks matching proof bytes")
        return code
    finally:
        emitter.index_evidence = outer


def evidence(emitter, index, raw, offset=0, *, source=None, size=None):
    if offset:
        raw += const(abs(offset), "i64") + OP["i64.add" if offset > 0 else "i64.sub"]
    emitter.index_evidence = index, size, source, raw


def address(emitter, node, base, index, code, fields=None):
    ty = node.children[0].attrs["resolved"]
    if fields is not None:
        data = local_get(fields[0])
    elif ty.name == "array":
        data = base
    else:
        data = base + memory_op("i32.load", offset=emitter.layout(ty).offset("data"))
    size = emitter.layout(ty.elem).size
    offset = index + OP["i32.wrap_i64"]
    if size != 1:
        offset += const(size, "i32") + OP["i32.mul"]
    _require(emitter, node, code == data + offset + OP["i32.add"], "element address differs from verified index")


def literal_address(emitter, node, fields, index, code):
    """Check the final address against the IR literal and its proven operand."""
    source, literal = node.children
    value = literal.value
    reason = "folded address differs from verified literal"
    _require(emitter, node, literal.kind == "literal" and type(value) is int and value > 0, reason)
    size = emitter.layout(source.attrs["resolved"].elem).size
    offset = value * size
    _require(emitter, node, 0 < offset < 1024, reason)
    forms = (const(value, "i64"), const(value, "i32") + OP["i64.extend_i32_s"],
             const(value, "i32") + OP["i64.extend_i32_u"])
    expected = local_get(fields[0]) + const(offset, "i32") + OP["i32.add"]
    _require(emitter, node, index in forms and code == expected, reason)


def retained(emitter, node, raw, idx, checked, base=None, fields=None):
    """An unsigned upper bound also rejects negative indices after extension."""
    ty = node.children[0].attrs["resolved"]
    _require(emitter, node, emitter.param_count <= idx < emitter.param_count + len(emitter.locals)
             and emitter.locals[idx - emitter.param_count] == "i64", "invalid checked index local")
    if fields is not None:
        length = local_get(fields[1])
    elif ty.name == "array":
        length = const(ty.size, "i64")
    else:
        length = base + memory_op("i64.load", offset=emitter.layout(ty).offset("len"))
    backend = emitter.backend
    trap = OP["unreachable"]
    if backend.trap_reports:
        from crank_lang.backends.direct_wasm.direct_wasm import TRAP_TEXT_BYTES
        token = node.token
        text = (f"{backend.report_path(token.file)}:{token.line}:{token.col}: "
                "error[R004]: Index is outside its bounds\n")
        data = text.encode("utf-8", "replace")[:TRAP_TEXT_BYTES - 1] + b"\0"
        start = backend.trap_texts.get(data)
        _require(emitter, node, start is not None and backend.trap_pool[start:start + len(data)] == data,
                 "missing index trap at source location")
        trap = const(start, "i32") + const(len(data), "i32") + call(backend.trap_function) + trap
    expected = raw + local_tee(idx) + length + OP["i64.ge_u"] + OP["if"] + BLOCK_VOID + trap + OP["end"]
    _require(emitter, node, checked == expected, "retained index guard or trap differs from source")


def cache(emitter, binding, address, code):
    """Check the descriptor loads while their exact setup bytes are available."""
    key = binding.attrs["binding"]
    if binding.kind != "bind" and binding.attrs["type"].name == "buffer":
        _require(emitter, binding, key not in emitter.slice_fields and key not in emitter.address_taken
                 and address == emitter.env[binding.value], "buffer cache needs the borrowed descriptor")
        fields = emitter.buffer_fields[key]
    else:
        fields = emitter.slice_fields[key]
    if binding.kind == "bind":
        _require(emitter, binding, not binding.attrs.get("mutable") and not binding.attrs.get("borrow_alias")
                 and key not in emitter.address_taken and not emitter.owns(binding.attrs["resolved"])
                 and address == emitter.env[binding.value],
                 "slice cache needs an immutable local descriptor")
        layout = emitter.layout(binding.attrs["resolved"])
    else:
        layout = emitter.layout(binding.attrs["type"])
    data, length = fields
    expected = (address + memory_op("i32.load", offset=layout.offset("data")) + local_set(data)
                + address + memory_op("i64.load", offset=layout.offset("len")) + local_set(length))
    _require(emitter, binding, code == expected
             and emitter.locals[-2:] == ["i32", "i64"]
             and data == emitter.param_count + len(emitter.locals) - 2 and length == data + 1,
             "slice cache does not load descriptor data and length")
    emitter.checked_slice_fields[binding.attrs["binding"]] = fields


def descriptor(emitter, source, fields):
    expected = emitter.checked_slice_fields.get(source.attrs.get("binding")) if source.kind == "name" else None
    _require(emitter, source, fields == expected, "slice read uses another descriptor's cached data or length")
