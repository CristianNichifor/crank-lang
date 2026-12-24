"""Verify resource effects and memory configuration of emitted Wasm."""
from dataclasses import replace
from hashlib import sha256
import json

from crank_lang.frontend.builtin_registry import having
from crank_lang.frontend.frontend import BUFFER_INDEXED_MUTATION_INTRINSICS, BUFFER_MUTATION_INTRINSICS, ALLOCATOR_FORMS, ALLOCATOR_NAMES, ARENA_FORMS, BYTE_BUILDER_INTRINSICS, Fault, Ty, expression_children
from crank_lang.semantics.drop_calls import DropCalls


PROFILES = ("hosted", "bounded", "freestanding")
_PURE_INTRINSICS = having("profile_pure")
_ALLOCATION_INTRINSICS = having("profile_allocates")
_HOST_INTRINSICS = having("profile_host")
PROFILE_ARTIFACT = "module.profile.json"
MEMORY_ARTIFACT = "module.memory.json"
WASM_PAGE_BYTES = 65536


def validate_profile(profile, target):
    if profile not in PROFILES:
        raise ValueError(f"Unknown resource profile: {profile}")
    if profile == "freestanding" and target not in {"wasm", "native"}:
        raise ValueError("The freestanding profile requires --target wasm or --target native")


def validate_memory_bound(profile, memory_limit, wasm_memory_pages=None):
    """E810: bounded is the hosted allocator under --memory-limit, so it needs one."""
    if profile != "bounded":
        return
    if wasm_memory_pages is not None:
        raise ValueError("E810 the bounded profile takes --memory-limit, not --wasm-memory-pages, "
                         "which fixes pages with no byte accounting")
    if memory_limit is None:
        raise ValueError("E810 the bounded profile requires --memory-limit, e.g. --memory-limit 64MiB")
    validate_memory_limit(memory_limit)


def emitted_profile(profile):
    """The profile the emitters see: bounded emits the hosted runtime, and the
    --memory-limit accounting it requires is what bounds it."""
    return "hosted" if profile == "bounded" else profile


def validate_wasm_memory_pages(pages, target):
    if pages is None:
        return
    if target != "wasm":
        raise ValueError("--wasm-memory-pages requires --target wasm")
    if type(pages) is not int or not 2 <= pages <= 65536:
        raise ValueError("--wasm-memory-pages must be an integer from 2 to 65536")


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
    validate_memory_limit(limit)
    return limit


# --memory-limit on a Wasm target fixes linear memory to
#   static_pages + ceil(2 * limit / 65536) pages (at most 65536),
# where static_pages covers the module's own stack and static data as built
# (everything below the heap base, rounded up to whole pages). The heap
# reserve doubles the limit because every live block of at least 16 charged
# bytes also carries a 16-byte allocator header.
def memory_limit_pages(limit, static_pages):
    """Wasm linear-memory pages derived from a --memory-limit byte bound."""
    validate_memory_limit(limit)
    if type(static_pages) is not int or static_pages < 1:
        raise ValueError("static_pages must be a positive page count")
    return min(65536, static_pages + -(-2 * limit // WASM_PAGE_BYTES))


def static_pages(heap_base):
    """Whole pages below a heap base: the stack and static data a module occupies."""
    return -(-heap_base // WASM_PAGE_BYTES)


def resolve_wasm_memory_pages(pages, limit, target):
    """The page count fixed before emission: --wasm-memory-pages as given.

    --memory-limit pages depend on the built module's static size, so the
    backend derives them after layout with memory_limit_pages."""
    if pages is not None and limit is not None:
        raise ValueError("--wasm-memory-pages and --memory-limit cannot be combined; use --memory-limit")
    return pages


def wasm_initial_pages(binary):
    """Initial pages of the one local memory a linked module declares."""
    memory = _Reader(_sections(binary).get(5, b"\0"))
    if memory.leb() != 1:
        raise ValueError("expected one local memory")
    memory.leb()  # Limits flags.
    return memory.leb()


def validate_memory_limit(limit):
    if limit is None:
        return
    if type(limit) is not int or not 1 <= limit < 1 << 63:
        raise ValueError("--memory-limit must be a positive byte count below 2^63")


def _call_chain(parents, name, callee=None):
    """Entry point -> ... -> name (-> callee): how a rejected function is reached."""
    chain = [name]
    while parents.get(chain[-1]) is not None:
        chain.append(parents[chain[-1]])
    chain.reverse()
    if callee is not None:
        chain.append(callee)
    return " -> ".join(chain)


# base: files that must reach no OS, libc or system-heap intrinsic, by
# collection name and path from the repository root (docs/reference/collections.md).
CHECKED_BASE_MODULES = {"base:views": "core/views.crk", "base:atomic": "base/atomic.crk",
                "base:iter": "base/iter.crk",
                "base:mem": "core/mem.crk",
                "base:pool": "core/pool.crk", "base:fixed_buffers": "core/fixed_buffers.crk"}
_SYSTEM_STORAGE = {*ALLOCATOR_FORMS, "arena", "system_allocator", "native_allocator", "byte_builder.with_capacity", "live_allocations"}


def hosted_intrinsics():
    """Intrinsics backed by the OS, libc or the system heap: what base: may not reach.

    Storage from an allocator the caller gave is not, nor is growing it: a block
    grows where it was made."""
    return _SYSTEM_STORAGE | _HOST_INTRINSICS


_LEAVES = frozenset({"name", "literal"})


def check_base_modules(ir, base_modules=None):
    """E740: reject a base: function whose call graph reaches a hosted intrinsic.

    Every build runs it under every profile; a program that compiles no base:
    function pays one pass over its function table. E740 is the first code of
    the base-profile block E740-E749."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    table = CHECKED_BASE_MODULES if base_modules is None else base_modules
    names = {str((root / path).resolve()): name for name, path in table.items()}

    resolved = {"": None}

    def owner(name):
        function = ir.functions[name]
        # Generated task helpers borrow a diagnostic token from the merged
        # program. They have no module of their own, but calls from base
        # modules still carry the caller's ownership through the helper.
        if function.attrs.get("compiler_helper"):
            return None
        token_file = str(getattr(function.token, "file", "") or "")
        if token_file not in resolved:
            resolved[token_file] = names.get(str(Path(token_file).resolve()))
        return resolved[token_file]

    starts = [name for name in ir.functions if owner(name) is not None]
    if not starts:
        return
    hosted = hosted_intrinsics()
    # A visit is (function, base module it runs on behalf of); the program
    # roots come first so a chain starts at the entry point when one calls in.
    roots = dict.fromkeys([*(["main"] if "main" in ir.functions else []),
                           *(fn.value for fn in ir.tests), *ir.exports.values()])
    pending = [(name, owner(name)) for name in roots if name in ir.functions]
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
                    target = (callee, module or owner(callee))
                    if target not in parents:
                        parents[target] = visit
                        pending.append(target)
                elif module is not None and callee in hosted:
                    chain = [callee]
                    while visit is not None:
                        chain.append(visit[0])
                        visit = parents[visit]
                    raise Fault("E740", f"{module} must stay freestanding but reaches hosted intrinsic "
                                f"{callee}; call chain: {' -> '.join(reversed(chain))}", node.token)
            attrs = node.attrs
            # Only a call leaves out operands and only a record has fields (expression_children).
            children = expression_children(node) if node.kind == "call" or "fields" in attrs else node.children
            if "body" in attrs or "else" in attrs:
                children = [*children, *attrs.get("body", ()), *attrs.get("else", ())]
            # A name or a literal calls nothing.
            if children: nodes.extend([child for child in reversed(children) if child.kind not in _LEAVES])


def has_wasm_evidence(output):
    return (output / PROFILE_ARTIFACT).exists() or (output / MEMORY_ARTIFACT).exists()


def prepare_freestanding(ir):
    """Return a filtered IR and reachability evidence without changing the input."""
    from crank_lang.frontend.frontend import reject_foreign_features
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
    drops = DropCalls(ir)

    def reject(node, detail, callee=None):
        raise Fault("P001", f"Freestanding profile: {detail} in reachable function {fn.value}"
                    f"; call chain: {_call_chain(parents, fn.value, callee)}", node.token)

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
            if current.name == "ByteBuilder":
                reject(node, "ByteBuilder storage is unavailable")
            if current.name == "IO":
                reject(node, "IO context is unavailable")
            if current.elem is not None:
                types.append(current.elem)
            if current.name == "error":
                types.append(current.size)  # a builtin takes its code from the enum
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
                    name = ALLOCATOR_NAMES.get(callee, callee)
                    reject(node, f"allocation intrinsic {name} is unavailable", name)
                elif callee in BUFFER_INDEXED_MUTATION_INTRINSICS:
                    reject(node, f"buffer mutation intrinsic {callee} is unavailable", callee)
                elif callee in BYTE_BUILDER_INTRINSICS:
                    reject(node, f"ByteBuilder intrinsic {callee} is unavailable", callee)
                elif callee == "buffer.capacity":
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
        for callee in drops.of_function(fn):
            if callee not in reachable:
                reachable.add(callee)
                parents[callee] = name
                pending.append(callee)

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
    from crank_lang.frontend.frontend import NUMBERS
    roots = dict.fromkeys([*(["main"] if "main" in ir.functions else []),
                           *(fn.value for fn in ir.tests), *ir.exports.values()])
    pending, reachable, nodes_by_function = list(roots), set(roots), {}
    parents = dict.fromkeys(roots)
    found, drops = False, DropCalls(ir)
    for name in pending:
        nodes, stack = [], list(reversed(ir.functions[name].children))
        while stack:
            node = stack.pop(); nodes.append(node)
            if node.kind == "call":
                callee, _ = ir.call_parts(node)
                found |= callee in {"arena_from_slice", "arena_from_address"}
                if callee in ir.functions and callee not in reachable:
                    reachable.add(callee); parents[callee] = name; pending.append(callee)
            stack.extend(reversed([*expression_children(node), *node.attrs.get("body", ()), *node.attrs.get("else", ())]))
        for callee in drops.of_function(ir.functions[name]):
            if callee not in reachable: reachable.add(callee); parents[callee] = name; pending.append(callee)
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
            if item.name == "error": stack.append(item.size)
    def arena_source(argument, node):
        if argument.kind != "prefix" or argument.value != "mut" or argument.children[0].kind != "name":
            reject(node, "Arena authority must be a direct mutable local or parameter")
        identity = argument.children[0].attrs.get("binding")
        info = ir.binding_info.get(identity, {})
        if info.get('type') not in {Ty('Arena'), Ty('Allocator')}: reject(node, "unknown or System allocation authority")
        if info.get('kind') == 'parameter':
            if not info.get('mutable'): reject(node, "Arena authority parameter is not mutable")
        elif info.get('type') == Ty('Allocator'): pass  # allocator_of: its owner's allocator was checked where the owner was made
        elif info.get('kind') != 'local' or ('arena_backing_binding' not in info
                                             and not info.get('arena_device_region')):
            reject(node, "Arena authority is not proven to use fixed backing")
    allowed = _PURE_INTRINSICS | BUFFER_MUTATION_INTRINSICS | {
        "arena_from_slice", "arena_from_address", "arena_reserve", "arena_remaining", "arena_reset", "buffer.capacity", "live_allocations",
        "allocator_of", *ALLOCATOR_FORMS.values(), "allocator_byte_builder_with_capacity", "slab_push", "slab_clear", "id_index", "identity_token"}
    allowed |= (BYTE_BUILDER_INTRINSICS - {"byte_builder.with_capacity"}) | set(ARENA_FORMS.values())
    for name in pending:
        current = ir.functions[name]
        if name in roots:
            for parameter in current.attrs['params']:
                if parameter.attrs['mutable'] or parameter.attrs['type'].name not in NUMBERS | {'bool'}:
                    reject(parameter, "external owner/capability inputs are unavailable")
            if current.attrs.get('using'): reject(current, "external using capabilities are unavailable")
            result = current.attrs['return']
            if result.name == 'error' and name == 'main': result = result.elem
            if result.name == 'error':
                reject(current, "external results that can fail are unavailable")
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
                if callee in {'arena_reserve', 'arena_remaining', 'arena_reset', 'byte_builder.with_capacity_in', *ALLOCATOR_FORMS.values(), 'allocator_byte_builder_with_capacity', 'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'}: arena_source(arguments[0], node)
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


def _instructions(body, seen=None):
    """Walk one function body; seen, when given, counts each opcode."""
    for _ in range(body.leb()):
        body.leb()  # Count of adjacent locals with this value type.
        if body.byte() not in _VALUE_TYPES:
            raise ValueError("unsupported Wasm local type")

    depth, previous = 1, None
    while depth:
        opcode = body.byte()
        if seen is not None:
            seen[opcode] = seen.get(opcode, 0) + 1
            if opcode == 0x00 and previous == 0x0f:
                # Directly after return: a stack-typing filler no path executes.
                seen["unreachable_after_return"] = seen.get("unreachable_after_return", 0) + 1
            previous = opcode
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
            if seen is None:
                raise ValueError("Wasm contains memory.grow")
            body.leb()
        elif opcode in (0x41, 0x42):
            body.leb(32 if opcode == 0x41 else 64, signed=True)
        elif opcode in (0x43, 0x44):
            body.take(4 if opcode == 0x43 else 8)
        elif opcode == 0xfc:
            extension = body.leb()
            if seen is not None and extension in (8, 9):
                # Hosted modules may initialize memory from passive segments.
                # Decode them for counting only. Keep the profile allowlist.
                body.leb()              # data index for memory.init or data.drop
                if extension == 8 and body.leb() != 0:
                    raise ValueError("unsupported Wasm memory index")
            elif extension in (10, 11):  # memory.copy, memory.fill
                if body.leb() != 0 or (extension == 10 and body.leb() != 0):
                    raise ValueError("unsupported Wasm memory index")
            elif extension > 7:         # only numeric saturating conversions
                raise ValueError(f"unsupported Wasm 0xfc opcode {extension}")
        elif opcode not in (0x00, 0x01, 0x05, 0x0f, 0x1a, 0x1b) and not 0x45 <= opcode <= 0xc4:
            raise ValueError(f"unsupported Wasm opcode 0x{opcode:02x}")
    if body:
        raise ValueError("unexpected bytes after Wasm function end")


def wasm_opcode_counts(binary):
    """Executable opcode counts over every function body of a core Wasm module."""
    code, seen = _Reader(_sections(binary).get(10, b"\0")), {}
    for _ in range(code.leb()):
        _instructions(_Reader(code.take(code.leb())), seen)
    return seen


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


def write_profile_evidence(output, backend, reachability, binary, verified):
    artifact = output / PROFILE_ARTIFACT
    runtime = ({"allocator": True, "hosted_allocator": False, "region_allocator": True}
               if reachability.get("region_only") else {"allocator": False})
    evidence = {
        "format": "unified.resource-profile.v1", "profile": "freestanding",
        "target": "wasm", "wasm_backend": backend, **reachability,
        "wasm": {**verified, **runtime, "sha256": sha256(binary).hexdigest()},
    }
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact


# What --memory-limit bounds on each target, recorded so the native bound,
# which is weaker, is never read as equal to the Wasm one.
BOUND_SCOPE = {
    "native": "live heap bytes, each block rounded up to 16; stack and static data are outside the bound",
    "wasm": "live heap bytes, each block rounded up to 16, inside fixed linear memory "
            "(static data, stack and heap) of the recorded page count",
}


def write_bounded_evidence(output, *, target, memory_limit, artifacts, wasm_backend=None):
    """module.profile.json of a bounded build: profile, providers, bound and artifact hashes."""
    from pathlib import Path
    output = Path(output)
    hashes = {}
    for path in artifacts:
        path = Path(path)
        if path.name not in {PROFILE_ARTIFACT, MEMORY_ARTIFACT} and path.is_file():
            hashes[path.name] = sha256(path.read_bytes()).hexdigest()
    targets = ["native", "wasm"] if target == "both" else [target]
    bound = {"bytes": memory_limit, "covers": {name: BOUND_SCOPE[name] for name in targets}}
    wasm = output / "module.wasm"
    if "wasm" in targets and wasm.is_file():
        bound["wasm_pages"] = wasm_initial_pages(wasm.read_bytes())
    evidence = {
        "format": "unified.resource-profile.v1", "profile": "bounded", "targets": targets,
        **({"wasm_backend": wasm_backend} if wasm_backend is not None else {}),
        "providers": ["system"], "memory_bound": bound, "artifacts": dict(sorted(hashes.items())),
    }
    artifact = output / PROFILE_ARTIFACT
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact


def write_memory_evidence(output, binary, verified):
    artifact = output / MEMORY_ARTIFACT
    evidence = {"format": "unified.wasm-memory.v1", **verified, "sha256": sha256(binary).hexdigest()}
    artifact.write_text(json.dumps(evidence, indent=2) + "\n")
    return artifact
