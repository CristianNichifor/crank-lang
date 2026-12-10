"""Verify resource effects and memory configuration of emitted Wasm."""
from dataclasses import replace
from hashlib import sha256
import json

from frontend import (
    BUFFER_INDEXED_MUTATION_INTRINSICS, BUFFER_MUTATION_INTRINSICS,
    BYTEBUF_INTRINSICS, Fault, Ty, expression_children,
)


PROFILES = ("hosted", "bounded", "freestanding")
_PURE_INTRINSICS = {"assert", "assert_eq", "fail", "sqrt", "wrapping_add", "wrapping_mul", 'load_u64_le', 'load_u32_le', "view"}
_ALLOCATION_INTRINSICS = {
    "buffer", "buffer_fill", "buffer_reserve", "clone", "live_allocations",
    "slab_reserve", "slab_push", "slab_clear",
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
    if profile == "bounded" and target != "wasm":
        # The native live-byte limit is not built yet; never build as hosted.
        raise ValueError("The bounded profile requires --target wasm: no native memory bound exists yet")


def validate_memory_bound(profile, wasm_memory_pages):
    if profile == "bounded" and wasm_memory_pages is None:
        raise ValueError("The bounded profile requires --memory-limit")


MEMORY_UNITS = {"": 1, "B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30,
                "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3}


def parse_memory_limit(text):
    """Parse --memory-limit: a byte count with an optional unit, e.g. 64MiB."""
    import re
    match = re.fullmatch(r"\s*(\d+)\s*([A-Za-z]*)\s*", text)
    if not match or match.group(2) not in MEMORY_UNITS:
        raise ValueError(f"--memory-limit expects bytes with an optional unit "
                         f"({', '.join(unit for unit in MEMORY_UNITS if unit)}), got {text!r}")
    limit = int(match.group(1)) * MEMORY_UNITS[match.group(2)]
    if not 1 <= limit < 1 << 63:
        raise ValueError("--memory-limit must be a positive byte count below 2^63")
    return limit


def memory_limit_to_wasm_pages(limit, pages, target):
    """Fixed Wasm page count for --memory-limit, with --wasm-memory-pages as its alias."""
    if limit is None:
        return pages
    if target != "wasm":
        raise ValueError("--memory-limit requires --target wasm: no native memory bound exists yet")
    derived = -(-limit // WASM_PAGE_BYTES)
    if pages is not None and pages != derived:
        raise ValueError(f"--memory-limit ({derived} pages) and --wasm-memory-pages ({pages}) disagree")
    if not 2 <= derived <= 65536:
        raise ValueError("--memory-limit on Wasm must be from 128KiB to 4GiB")
    return derived


def _call_chain(parents, name, callee=None):
    chain = [name]
    while parents.get(chain[-1]) is not None:
        chain.append(parents[chain[-1]])
    chain.reverse()
    if callee is not None:
        chain.append(callee)
    return " -> ".join(chain)


# Collection membership of the bundled files, from docs/COLLECTIONS.md. A file
# joins BASE_MODULES once it reaches no OS or libc-backed function; the
# pending ones still allocate from the system heap.
BASE_MODULES = {"base:slice": "core/views.uni"}
BASE_MODULES_PENDING = {"base:pool": "core/pool.uni", "base:fixed_buffer": "core/fixed_buffers.uni"}
_REGION_INTRINSICS = {"arena_reserve", "arena_remaining", "arena_reset"}


def hosted_intrinsics():
    """Intrinsics backed by the OS, libc or the system heap: what base: may not reach."""
    return ((_ALLOCATION_INTRINSICS - _REGION_INTRINSICS) | BUFFER_INDEXED_MUTATION_INTRINSICS
            | BYTEBUF_INTRINSICS | _HOST_INTRINSICS | {"buffer_capacity"})


def check_base_modules(ir, base_modules=None):
    """Reject a base: function whose call graph reaches a hosted intrinsic.

    W701 is a temporary code: the memory design assigns no diagnostic block."""
    from pathlib import Path
    root = Path(__file__).parent
    names = {str(root / path): name for name, path in (BASE_MODULES if base_modules is None else base_modules).items()}
    starts = [name for name, fn in ir.functions.items() if str(getattr(fn.token, "file", "")) in names]
    if not starts:
        return
    hosted = hosted_intrinsics()
    # A visit is (function, base module it runs on behalf of); the program
    # roots come first so a chain starts at the entry point when one calls in.
    def owner(name):
        return names.get(str(getattr(ir.functions[name].token, "file", "")))
    roots = dict.fromkeys([*(["main"] if "main" in ir.functions else []),
                           *(fn.value for fn in ir.tests), *ir.exports.values()])
    pending = [(name, owner(name)) for name in roots]
    unrooted = [(name, owner(name)) for name in reversed(starts)]
    parents = dict.fromkeys(pending)
    index = 0
    while index < len(pending) or unrooted:
        if index == len(pending):
            # A base function no entry point calls is still checked.
            visit = unrooted.pop()
            if visit in parents:
                continue
            parents[visit] = None
            pending.append(visit)
        visit = pending[index]
        index += 1
        name, module = visit
        nodes = list(reversed(ir.functions[name].children))
        while nodes:
            node = nodes.pop()
            if node.kind == "call":
                callee, _ = ir.call_parts(node)
                if callee in ir.functions:
                    target = (callee, module or names.get(str(getattr(ir.functions[callee].token, "file", ""))))
                    if target not in parents:
                        parents[target] = visit
                        pending.append(target)
                elif module is not None and callee in hosted:
                    chain = [callee]
                    while visit is not None:
                        chain.append(visit[0])
                        visit = parents[visit]
                    raise Fault("W701", f"{module} must stay freestanding but reaches hosted intrinsic "
                                f"{callee}; call chain: {' -> '.join(reversed(chain))}", node.token)
            nodes.extend(reversed([
                *expression_children(node), *node.attrs.get("body", ()), *node.attrs.get("else", ()),
            ]))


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
    from frontend import reject_foreign_features
    reject_foreign_features(ir, "freestanding")
    region = _prepare_fixed_regions(ir)
    if region is not None: return region
    roots = dict.fromkeys([
        *(["main"] if "main" in ir.functions else []),
        *(fn.value for fn in ir.tests),
        *ir.exports.values(),
    ])
    pending = list(roots)
    reachable = set(roots)
    parents = dict.fromkeys(roots)
    checked_types = set()
    used_records = set()

    def reject(node, detail, callee=None):
        raise Fault("P001", f"Freestanding profile: {detail} in reachable function {fn.value}"
                    f"; call chain: {_call_chain(parents, name, callee)}", node.token)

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
                        parents[callee] = name
                        pending.append(callee)
                elif callee in _ALLOCATION_INTRINSICS:
                    reject(node, f"allocation intrinsic {callee} is unavailable", callee)
                elif callee in BUFFER_INDEXED_MUTATION_INTRINSICS:
                    reject(node, f"buffer mutation intrinsic {callee} is unavailable", callee)
                elif callee in BYTEBUF_INTRINSICS:
                    reject(node, f"ByteBuf intrinsic {callee} is unavailable", callee)
                elif callee == "buffer_capacity":
                    reject(node, "buffer capacity inspection is unavailable", callee)
                elif callee in _HOST_INTRINSICS:
                    reject(node, f"host intrinsic {callee} is unavailable", callee)
                elif callee not in _PURE_INTRINSICS:
                    reject(node, f"intrinsic {callee} has no freestanding effect contract", callee)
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


def _prepare_fixed_regions(ir):
    """Closed-world region-allocation proof, distinct from hosted allocation."""
    from frontend import NUMBERS
    roots = dict.fromkeys([*(["main"] if "main" in ir.functions else []),
                           *(fn.value for fn in ir.tests), *ir.exports.values()])
    pending, reachable, nodes_by_function = list(roots), set(roots), {}
    parents = dict.fromkeys(roots)
    found = False
    for name in pending:
        nodes, stack = [], list(reversed(ir.functions[name].children))
        while stack:
            node = stack.pop(); nodes.append(node)
            if node.kind == "call":
                callee, _ = ir.call_parts(node)
                found |= callee == "arena_from_slice"
                if callee in ir.functions and callee not in reachable:
                    reachable.add(callee); parents[callee] = name; pending.append(callee)
            stack.extend(reversed([*expression_children(node), *node.attrs.get("body", ()), *node.attrs.get("else", ())]))
        nodes_by_function[name] = nodes
    if not found: return None
    used_records, checked = set(), set()
    current = None
    def reject(node, detail):
        raise Fault("P001", f"Freestanding fixed-region profile: {detail} in reachable function {current.value}"
                    f"; call chain: {_call_chain(parents, current.value)}", node.token)
    def check_type(ty, node):
        stack = [ty]
        while stack:
            item = stack.pop()
            if item in checked: continue
            checked.add(item)
            if item.name == "IO": reject(node, "IO storage is unavailable")
            declaration = ir.records.get(item.name)
            if declaration is not None:
                used_records.add(item.name)
                stack.extend(field.attrs['type'] for field in declaration.children)
            if item.elem is not None: stack.append(item.elem)
    def arena_source(argument, node):
        if argument.kind != "prefix" or argument.value != "mut" or argument.children[0].kind != "name":
            reject(node, "Arena authority must be a direct mutable local or parameter")
        identity = argument.children[0].attrs.get("binding")
        info = ir.binding_info.get(identity, {})
        if info.get('type') not in {Ty('Arena'), Ty('Allocator')}: reject(node, "unknown or System allocation authority")
        if info.get('kind') == 'parameter':
            if not info.get('mutable'): reject(node, "Arena authority parameter is not mutable")
        elif info.get('kind') != 'local' or 'arena_backing_binding' not in info:
            reject(node, "Arena authority is not proven to use fixed backing")
    allowed = _PURE_INTRINSICS | BUFFER_MUTATION_INTRINSICS | {
        "arena_from_slice", "arena_reserve", "arena_remaining", "arena_reset", "buffer_capacity", "live_allocations",
        "allocator_reserve", "allocator_bytebuf_with_capacity"}
    allowed |= BYTEBUF_INTRINSICS - {"bytebuf_with_capacity"}
    for name in pending:
        current = ir.functions[name]
        if name in roots:
            for parameter in current.attrs['params']:
                if parameter.attrs['mutable'] or parameter.attrs['type'].name not in NUMBERS | {'bool'}:
                    reject(parameter, "external owner/capability inputs are unavailable")
            if current.attrs.get('using'): reject(current, "external using capabilities are unavailable")
            result = current.attrs['return']
            if result.name == 'error' and name == 'main': result = result.elem
            if result.name not in NUMBERS | {'bool', 'void'}:
                reject(current, "external owner results are unavailable")
        check_type(current.attrs['return'], current)
        for parameter in current.attrs['params']: check_type(parameter.attrs['type'], parameter)
        if current.attrs.get('using'): check_type(Ty(current.attrs['using']), current)
        for node in nodes_by_function[name]:
            if node.kind == 'call':
                callee, arguments = ir.call_parts(node)
                if callee in ir.functions:
                    for parameter, argument in zip(ir.functions[callee].attrs['params'], arguments):
                        if parameter.attrs['type'] in {Ty('Arena'), Ty('Allocator')}: arena_source(argument, node)
                elif callee not in allowed:
                    reject(node, f"hosted or unproven intrinsic {callee} is unavailable")
                if callee in {'arena_reserve', 'arena_remaining', 'arena_reset', 'bytebuf_with_capacity_in', 'allocator_reserve', 'allocator_bytebuf_with_capacity'}: arena_source(arguments[0], node)
                if callee == 'arena_from_slice':
                    operand = arguments[0]
                    if operand.kind != 'prefix' or operand.value != 'mut' or operand.children[0].kind != 'name':
                        reject(node, "fixed backing must name a direct local byte array")
                    info = ir.binding_info.get(operand.children[0].attrs.get('binding'), {})
                    ty = info.get('type')
                    if (info.get('kind') != 'local' or not info.get('mutable') or ty is None
                            or ty.name != 'array' or ty.elem != Ty('u8')):
                        reject(node, "fixed backing is not a mutable local byte array")
            for key in ('resolved', 'type'):
                ty = node.attrs.get(key)
                if isinstance(ty, Ty): check_type(ty, node)
    functions = {name: fn for name, fn in ir.functions.items() if name in reachable}
    filtered = replace(ir, functions=functions,
        records={name: node for name, node in ir.records.items() if name in used_records},
        contexts={name: node for name, node in ir.contexts.items() if name in used_records},
        analysis_stats={**ir.analysis_stats, 'region_only': True})
    return filtered, {'roots': list(roots), 'reachable_functions': list(functions),
        'excluded_functions': [name for name in ir.functions if name not in reachable],
        'runtime': 'fixed-region', 'region_only': True}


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


def verify_freestanding_wasm(binary, *, fixed_memory=False):
    """Require no imports/grow; region-only output also fixes memory limits."""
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
        limits = {}
        if fixed_memory:
            memory = _Reader(sections.get(5, b"\0"))
            if memory.leb() != 1 or memory.leb() != 1:
                raise ValueError("region-only Wasm requires one local unshared memory with a maximum")
            initial, maximum = memory.leb(), memory.leb()
            if memory or initial != maximum:
                raise ValueError("region-only Wasm requires equal initial and maximum memory")
            limits = {"initial_pages": initial, "max_pages": maximum,
                      "initial_bytes": initial * WASM_PAGE_BYTES, "max_bytes": maximum * WASM_PAGE_BYTES}
    except ValueError as error:
        raise ValueError(f"Freestanding profile verification failed: {error}") from error
    return {"imports": 0, "memory_grow": 0, **limits}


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


def _memory_bound(pages):
    if pages is None:
        return None
    return {"bytes": pages * WASM_PAGE_BYTES, "wasm_pages": pages,
            "covers": "linear memory: static data, stack and heap"}


def write_profile_evidence(output, backend, reachability, binary, verified, wasm_memory_pages=None):
    artifact = output / PROFILE_ARTIFACT
    runtime = ({"allocator": True, "hosted_allocator": False, "region_allocator": True}
               if reachability.get("region_only") else {"allocator": False})
    evidence = {
        "format": "unified.resource-profile.v1", "profile": "freestanding",
        "target": "wasm", "wasm_backend": backend,
        "providers": ["fixed-region"] if reachability.get("region_only") else [],
        "memory_bound": _memory_bound(wasm_memory_pages), **reachability,
        "wasm": {**verified, **runtime, "sha256": sha256(binary).hexdigest()},
    }
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact


def write_bounded_evidence(output, backend, binary, verified, wasm_memory_pages):
    """Profile evidence of a bounded build: the system allocator under a fixed total."""
    artifact = output / PROFILE_ARTIFACT
    evidence = {
        "format": "unified.resource-profile.v1", "profile": "bounded",
        "target": "wasm", "wasm_backend": backend, "providers": ["system"],
        "memory_bound": _memory_bound(wasm_memory_pages),
        "wasm": {**verified, "sha256": sha256(binary).hexdigest()},
    }
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact


def write_memory_evidence(output, binary, verified):
    artifact = output / MEMORY_ARTIFACT
    evidence = {"format": "unified.wasm-memory.v1", **verified, "sha256": sha256(binary).hexdigest()}
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact
