"""Verify resource effects and memory configuration of emitted Wasm."""
from dataclasses import replace
from hashlib import sha256
import json

from frontend import (
    BUFFER_INDEXED_MUTATION_INTRINSICS, BUFFER_MUTATION_INTRINSICS,
    BYTEBUF_INTRINSICS, Fault, Ty, expression_children,
)


PROFILES = ("hosted", "freestanding")
_PURE_INTRINSICS = {"assert", "assert_eq", "fail", "sqrt", "view"}
_ALLOCATION_INTRINSICS = {
    "buffer", "buffer_fill", "buffer_reserve", "clone", "live_allocations",
    "arena", "arena_reserve", "arena_remaining", "arena_reset",
} | (BUFFER_MUTATION_INTRINSICS - BUFFER_INDEXED_MUTATION_INTRINSICS)
_HOST_INTRINSICS = {"print", "read_stdin", "write_stdout"}
PROFILE_ARTIFACT = "module.profile.json"
MEMORY_ARTIFACT = "module.memory.json"
WASM_PAGE_BYTES = 65536


def validate_profile(profile, target):
    if profile not in PROFILES:
        raise ValueError(f"Unknown resource profile: {profile}")
    if profile == "freestanding" and target != "wasm":
        raise ValueError("The freestanding profile requires --target wasm")


def validate_wasm_memory_pages(pages, target):
    if pages is None:
        return
    if target != "wasm":
        raise ValueError("--wasm-memory-pages requires --target wasm")
    if type(pages) is not int or not 2 <= pages <= 65536:
        raise ValueError("--wasm-memory-pages must be an integer from 2 to 65536")


def has_wasm_evidence(output):
    return (output / PROFILE_ARTIFACT).exists() or (output / MEMORY_ARTIFACT).exists()


def prepare_freestanding(ir):
    """Return a filtered IR and reachability evidence without changing the input."""
    roots = dict.fromkeys([
        *(["main"] if "main" in ir.functions else []),
        *(fn.value for fn in ir.tests),
        *ir.exports.values(),
    ])
    pending = list(roots)
    reachable = set(roots)
    checked_types = set()
    used_records = set()

    def reject(node, detail):
        raise Fault("P001", f"Freestanding profile: {detail} in reachable function {fn.value}", node.token)

    def check_type(ty, node):
        types = [ty]
        while types:
            current = types.pop()
            if current in checked_types:
                continue
            checked_types.add(current)
            if current.name == "buffer":
                reject(node, f"Buffer storage ({current}) is unavailable")
            if current.name == "Arena":
                reject(node, "Arena storage is unavailable")
            if current.name == "ByteBuf":
                reject(node, "ByteBuf storage is unavailable")
            if current.name == "IO":
                reject(node, "IO context is unavailable")
            if current.elem is not None:
                types.append(current.elem)
            if current.name in ir.records:
                used_records.add(current.name)
                types.extend(field.attrs["type"] for field in ir.records[current.name].children)

    for name in pending:
        fn = ir.functions[name]
        check_type(fn.attrs["return"], fn)
        if fn.attrs.get("using"):
            check_type(Ty(fn.attrs["using"]), fn)
        for param in fn.attrs["params"]:
            check_type(param.attrs["type"], param)
        nodes = list(reversed(fn.children))
        while nodes:
            node = nodes.pop()
            if node.kind == "call":
                callee, _ = ir.call_parts(node)
                if callee in ir.functions:
                    if callee not in reachable:
                        reachable.add(callee)
                        pending.append(callee)
                elif callee in _ALLOCATION_INTRINSICS:
                    reject(node, f"allocation intrinsic {callee} is unavailable")
                elif callee in BUFFER_INDEXED_MUTATION_INTRINSICS:
                    reject(node, f"buffer mutation intrinsic {callee} is unavailable")
                elif callee in BYTEBUF_INTRINSICS:
                    reject(node, f"ByteBuf intrinsic {callee} is unavailable")
                elif callee == "buffer_capacity":
                    reject(node, "buffer capacity inspection is unavailable")
                elif callee in _HOST_INTRINSICS:
                    reject(node, f"host intrinsic {callee} is unavailable")
                elif callee not in _PURE_INTRINSICS:
                    reject(node, f"intrinsic {callee} has no freestanding effect contract")
            for key in ("type", "resolved"):
                ty = node.attrs.get(key)
                if isinstance(ty, Ty):
                    check_type(ty, node)
            nodes.extend(reversed([
                *expression_children(node), *node.attrs.get("body", ()), *node.attrs.get("else", ()),
            ]))

    functions = {name: fn for name, fn in ir.functions.items() if name in reachable}
    filtered = replace(ir, functions=functions,
                       records={name: node for name, node in ir.records.items() if name in used_records},
                       contexts={name: node for name, node in ir.contexts.items() if name in used_records})
    return filtered, {
        "roots": list(roots),
        "reachable_functions": list(functions),
        "excluded_functions": [name for name in ir.functions if name not in reachable],
    }


class _Reader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.pos = 0

    def __bool__(self):
        return self.pos < len(self.data)

    def take(self, length):
        end = self.pos + length
        if end > len(self.data):
            raise ValueError("truncated Wasm")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def byte(self):
        return self.take(1)[0]

    def leb(self, bits=32, *, signed=False):
        value = 0
        for shift in range(0, bits, 7):
            byte = self.byte()
            value |= (byte & 0x7f) << shift
            if not byte & 0x80:
                if signed and byte & 0x40:
                    value -= 1 << (shift + 7)
                bound = 1 << (bits - signed)
                if (-bound if signed else 0) <= value < bound:
                    return value
                break
        raise ValueError("invalid Wasm LEB integer")


_VALUE_TYPES = {0x7f, 0x7e, 0x7d, 0x7c}


def _instructions(body):
    for _ in range(body.leb()):
        body.leb()  # Count of adjacent locals with this value type.
        if body.byte() not in _VALUE_TYPES:
            raise ValueError("unsupported Wasm local type")

    depth = 1
    while depth:
        opcode = body.byte()
        if opcode in (0x02, 0x03, 0x04):  # block, loop, if
            body.leb(33, signed=True)      # block type (including 0x40)
            depth += 1
        elif opcode == 0x0b:
            depth -= 1
        elif opcode in (0x0c, 0x0d, 0x10, 0x20, 0x21, 0x22, 0x23, 0x24):
            body.leb()                   # branch, call, local or global index
        elif opcode == 0x0e:             # br_table
            for _ in range(body.leb() + 1):
                body.leb()
        elif opcode == 0x1c:             # typed select
            if body.leb() != 1 or body.byte() not in _VALUE_TYPES:
                raise ValueError("unsupported Wasm select type")
        elif 0x28 <= opcode <= 0x3e:     # loads and stores
            if body.leb() > 3:
                raise ValueError("unsupported Wasm memory addressing")
            body.leb()                   # offset
        elif opcode == 0x3f:
            if body.leb() != 0:
                raise ValueError("unsupported Wasm memory index")
        elif opcode == 0x40:
            raise ValueError("Wasm contains memory.grow")
        elif opcode in (0x41, 0x42):
            body.leb(32 if opcode == 0x41 else 64, signed=True)
        elif opcode in (0x43, 0x44):
            body.take(4 if opcode == 0x43 else 8)
        elif opcode == 0xfc:
            extension = body.leb()
            if extension in (10, 11):   # memory.copy, memory.fill
                if body.leb() != 0 or (extension == 10 and body.leb() != 0):
                    raise ValueError("unsupported Wasm memory index")
            elif extension > 7:         # only numeric saturating conversions
                raise ValueError(f"unsupported Wasm 0xfc opcode {extension}")
        elif opcode not in (0x00, 0x01, 0x05, 0x0f, 0x1a, 0x1b) and not 0x45 <= opcode <= 0xc4:
            raise ValueError(f"unsupported Wasm opcode 0x{opcode:02x}")
    if body:
        raise ValueError("unexpected bytes after Wasm function end")


def _sections(binary):
    reader = _Reader(binary)
    if reader.take(8) != b"\0asm\x01\0\0\0":
        raise ValueError("expected a core Wasm module")
    sections = {}
    while reader:
        kind = reader.byte()
        payload = reader.take(reader.leb())
        if kind:
            if kind in sections or kind > 12:
                raise ValueError(f"unsupported or repeated Wasm section {kind}")
            sections[kind] = payload
    return sections


def verify_freestanding_wasm(binary):
    """Require zero imports and no memory.grow in any emitted function."""
    try:
        sections = _sections(binary)
        if 2 in sections:
            imports = _Reader(sections[2])
            if imports.leb():
                raise ValueError("Wasm contains imports")
            if imports:
                raise ValueError("invalid Wasm import section")
        declarations = _Reader(sections.get(3, b"\0"))
        count = declarations.leb()
        for _ in range(count):
            declarations.leb()
        code = _Reader(sections.get(10, b"\0"))
        if declarations or code.leb() != count:
            raise ValueError("Wasm function and code sections disagree")
        for _ in range(count):
            _instructions(_Reader(code.take(code.leb())))
        if code:
            raise ValueError("unexpected bytes after Wasm code section")
    except ValueError as error:
        raise ValueError(f"Freestanding profile verification failed: {error}") from error
    return {"imports": 0, "memory_grow": 0}


def verify_wasm_memory(binary, expected_pages):
    """Verify one local, unshared memory32 with exactly the requested limits."""
    try:
        sections = _sections(binary)
        imports = _Reader(sections.get(2, b"\0"))
        for _ in range(imports.leb()):
            imports.take(imports.leb())  # Module name.
            imports.take(imports.leb())  # Import name.
            kind = imports.byte()
            if kind == 2:
                raise ValueError("Wasm contains imported memory")
            if kind != 0:
                raise ValueError(f"unsupported Wasm import kind {kind}")
            imports.leb()  # Function type index.
        if imports:
            raise ValueError("invalid Wasm import section")

        memory = _Reader(sections.get(5, b"\0"))
        if memory.leb() != 1 or memory.leb() != 1:
            raise ValueError("expected one local, unshared memory32 with a maximum")
        initial, maximum = memory.leb(), memory.leb()
        if memory:
            raise ValueError("invalid Wasm memory section")
        if initial != expected_pages or maximum != expected_pages:
            raise ValueError(f"expected {expected_pages} pages, found initial {initial} and maximum {maximum}")
    except ValueError as error:
        raise ValueError(f"Wasm memory budget verification failed: {error}") from error
    return {
        "initial_pages": initial, "max_pages": maximum,
        "initial_bytes": initial * WASM_PAGE_BYTES, "max_bytes": maximum * WASM_PAGE_BYTES,
    }


def write_profile_evidence(output, backend, reachability, binary, verified):
    artifact = output / PROFILE_ARTIFACT
    evidence = {
        "format": "unified.resource-profile.v1", "profile": "freestanding",
        "target": "wasm", "wasm_backend": backend, **reachability,
        "wasm": {**verified, "allocator": False, "sha256": sha256(binary).hexdigest()},
    }
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact


def write_memory_evidence(output, binary, verified):
    artifact = output / MEMORY_ARTIFACT
    evidence = {"format": "unified.wasm-memory.v1", **verified, "sha256": sha256(binary).hexdigest()}
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact
