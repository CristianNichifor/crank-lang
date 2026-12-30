"""Read-only replay of Direct Wasm frame allocations and encoded module layout."""
from bisect import bisect_left

from crank_lang.backends.direct_wasm.body_verify import starts
from crank_lang.backends.direct_wasm.wasm_code import GLOBAL_SET, Unsupported, decode_structure
from crank_lang.backends.shared.wasm_reader import WasmReader
from crank_lang.ir.pass_verify import failure

from crank_lang.backends.direct_wasm.wasm_abi import ALIGNMENT
from crank_lang.backends.shared.wasm_binary import OP, const, global_get, global_set, local_get, local_tee


def _fail(fn, reason):
    failure("Wasm output layout", fn.value if fn else "<module>", fn, reason, target="direct-wasm")


def frame(emitter, code):
    fn = emitter.fn
    end, widest = 0, ALIGNMENT
    for offset, size, alignment in emitter.audit_slots:
        if (alignment <= 0 or alignment & (alignment - 1) or offset < end
                or offset % alignment or size < 0):
            _fail(fn, "overlapping or misaligned stack slot")
        end = offset + size
        widest = max(widest, alignment)
    if (end != emitter.frame_size or widest != emitter.frame_alignment
            or bool(emitter.audit_slots) != emitter.frame_used):
        _fail(fn, "stack slots disagree with the allocated frame")
    # Shared atomic intrinsics emit their body directly, with no stack setup.
    if not hasattr(emitter, "saved_sp") and fn.attrs.get("base_atomic") and not emitter.frame_used:
        return
    if emitter.frameless:
        if emitter.frame_used:
            _fail(fn, "elided stack frame has live slots")
        return
    for index in (emitter.frame, emitter.saved_sp):
        slot = index - emitter.param_count
        if not 0 <= slot < len(emitter.locals) or emitter.locals[slot] != "i32":
            _fail(fn, "invalid wasm32 stack pointer carrier")
    size = ((max(end, 1) - 1) // ALIGNMENT) * ALIGNMENT + widest
    workers = emitter.backend.worker_stacks
    pointer = workers.pointer if workers is not None else emitter.backend.stack_global
    prefix = global_get(pointer) + local_tee(emitter.saved_sp)
    reserve = local_get(emitter.saved_sp) + const(size, "i32") + OP["i32.sub"]
    if widest > ALIGNMENT:
        reserve += const(-widest, "i32") + OP["i32.and"]
    if emitter.frame_used:
        reserve += local_tee(emitter.frame)
    # Stop at the first write to this stack, before any body instructions.
    prologue = bytearray()
    try:
        for op, index, raw in decode_structure(code):
            prologue.extend(raw)
            if op == GLOBAL_SET and index == pointer:
                break
    except Unsupported as error:
        _fail(fn, f"invalid stack prologue ({error})")
    if not prologue.startswith(prefix) or not prologue.endswith(reserve + global_set(pointer)):
        _fail(fn, "stack reservation disagrees with frame extent or alignment")


_CARRIER = {"i32": 127, "i64": 126, "f32": 125, "f64": 124, "v128": 123}


def sites(code, lines):
    """Call indices can shrink during pruning. Compare instruction numbers instead of PCs."""
    if not lines:
        return []
    # Instruction offsets ascend, so each recorded one is found by bisection
    # and no table of every instruction is built for a handful of lines.
    offsets = starts(decode_structure(code))
    count = len(offsets)
    found = []
    for offset, file, line in lines:
        ordinal = bisect_left(offsets, offset)
        if ordinal == count or offsets[ordinal] != offset:
            raise KeyError(offset)
        found.append((ordinal, file, line))
    return found


def declarations(backend, expected):
    """Match the remapped bodies by source function, after dead function removal."""
    module = backend.module
    for name, index in backend.functions.items():
        fn = backend.ir.functions[name]
        if name not in expected or module._signatures[module._functions[index]] != backend.signature(fn):
            _fail(fn, "missing or mismatched concrete function signature")
        locals_, lines = expected[name]
        reader = WasmReader(module._bodies[index])
        slot = 0
        for _ in range(reader.leb()):
            count, kind = reader.leb(), reader.byte()
            if (not count or slot + count > len(locals_)
                    or any(_CARRIER[t] != kind for t in locals_[slot:slot + count])):
                _fail(fn, "encoded local carrier disagrees with the lowered local")
            slot += count
        if slot != len(locals_):
            _fail(fn, "missing local declarations")
        recorded = [(offset - reader.pos, file, line) for offset, file, line in module._lines.get(index, ())]
        if (sites(reader.data[reader.pos:-1], recorded) != lines
                or any((file, line) not in backend.line_ids for _, file, line in recorded)):
            _fail(fn, "source line has no matching statement in the lowered function")


def _text(reader):
    return bytes(reader.take(reader.leb()))


def encoded(backend, data):
    """Check absolute PCs in crank.lines against the actual code section."""
    module = backend.module
    names = {index: name for name, index in backend.functions.items()}
    fn = None
    try:
        reader = WasmReader(data)
        if reader.take(8) != b"\x00asm\x01\x00\x00\x00":
            _fail(fn, "invalid encoded Wasm header")
        expected, mapped, seen = {}, {}, set()
        sections = set()
        found = False
        while reader:
            tag, length = reader.byte(), reader.leb()
            base = reader.pos
            section = WasmReader(reader.take(length))
            if tag in (1, 3, 10):
                if tag in sections:
                    _fail(fn, "duplicate type, function or code section")
                sections.add(tag)
            if tag == 1:
                if section.leb() != len(module._signatures):
                    _fail(fn, "encoded signature count differs from declarations")
                for params, result in module._signatures:
                    if (section.byte() != 0x60 or _text(section) != bytes(_CARRIER[t] for t in params)
                            or _text(section) != (b"" if result is None else bytes([_CARRIER[result]]))):
                        _fail(fn, "encoded signature has mismatched carriers")
            elif tag == 3:
                functions = module._functions[len(module._imports):]
                if section.leb() != len(functions) or any(section.leb() != index for index in functions):
                    _fail(fn, "encoded function signature index differs from declaration")
            elif tag == 10:
                for index in range(len(module._imports), len(module._imports) + section.leb()):
                    fn = backend.ir.functions.get(names.get(index))
                    size = section.leb()
                    start = base + section.pos
                    if index in seen or section.take(size) != module._bodies.get(index):
                        _fail(fn, "encoded code differs from verified Wasm body")
                    seen.add(index)
                    expected[start] = (b"", 0)
                    for offset, file, line in module._lines.get(index, ()):
                        expected[start + offset] = (file.encode("utf-8", "replace"), line)
                fn = None
            elif tag == 0 and _text(section) == b"crank.lines":
                if found:
                    _fail(fn, "duplicate source mapping section")
                found = True
                files = [b""] + [_text(section) for _ in range(section.leb())]
                pc = 0
                for _ in range(section.leb()):
                    pc += section.leb()
                    if pc in mapped:
                        _fail(fn, "duplicate source mapping offset")
                    mapped[pc] = (files[section.leb()], section.leb())
            else:
                continue
            if section:
                _fail(fn, "unexpected trailing code or source mapping bytes")
        if (module._signatures and 1 not in sections) or (module._bodies and 3 not in sections):
            _fail(fn, "missing signature or function section")
        if seen != set(module._bodies):
            _fail(fn, "missing encoded function body")
        if found != bool(module._lines or module.emit_empty_lines) or (found and mapped != expected):
            _fail(fn, "encoded source mappings disagree with instruction locations")
    except (ValueError, IndexError) as error:
        _fail(fn, f"invalid encoded Wasm layout ({error})")
