"""Native freestanding objects and the no-trap build rule (kernel slice K0).

A native freestanding build emits one relocatable object with no libc calls.
The object is checked by artifact: `nm -u` may list only the four memory
routines a freestanding C compiler may call itself (C11 5.1.2.1, GCC and Clang
document the same contract). A no-trap build rejects at compile time every
operation whose emitted check would trap (E720), so the object also holds no
trap instruction.
"""

import json
import re
import platform
import subprocess
from pathlib import Path

from crank_lang.frontend.frontend import Fault
from crank_lang.integer_types import INTEGER_TYPES

FREESTANDING_NATIVE_ARTIFACT = "module.freestanding.json"
NO_TRAP_ARTIFACT = "module.no-trap.json"
# Symbols the C compiler may emit calls to even under -ffreestanding -fno-builtin.
COMPILER_ENVIRONMENT_SYMBOLS = frozenset({"memcpy", "memset", "memmove", "memcmp"})
HOSTED_MAIN = "#ifndef __wasm__\nint main(void) { return uni_run(); }\n#endif"
TRAP_SITE = re.compile(r"\buni_trap\(|\buni_index\(|\buni_range\(|\buni_checked_(\w+?)_(\w+)\(")


def _integer_literal(right):
    negative = right.kind == "prefix" and right.value == "-"
    literal = right.children[0] if negative else right
    if literal.kind != "literal" or type(literal.value) is not int:
        return None
    return -literal.value if negative else literal.value


def proven_operator(node, type_name):
    """True when a literal right operand proves a shift or division cannot trap.

    Shared by no-trap builds and Direct Wasm debug division checks."""
    right = node.children[1]
    if type_name not in INTEGER_TYPES:
        return False
    value = _integer_literal(right)
    if value is None:
        return False
    integer = INTEGER_TYPES[type_name]
    if node.value == ">>":
        return 0 <= value < integer.bits
    if node.value in {"/", "%"}:
        # Exclude zero and signed MIN / -1 (also undefined for C remainder).
        return integer.low <= value <= integer.high and value not in (0, -1)
    return False


def _mask_bound(node):
    """AND with a nonnegative literal bounds the result regardless of the other bits."""
    if node.kind == "binary" and node.value == "&":
        return min((arg.value for arg in node.children
                    if arg.kind == "literal" and type(arg.value) is int and arg.value >= 0), default=None)
    return None


def _masked_below(node, limit):
    bound = _mask_bound(node)
    return bound is not None and bound < limit


def _nonnegative_bound(node):
    value = _integer_literal(node)
    if value is None:
        return _mask_bound(node)
    return value if value >= 0 else None


def _checked_range(node, integer):
    """Inclusive bounds for arithmetic built from literal and masked operands.

    Require each intermediate result to fit before using its bounds. The
    emitter separately checks expressions evaluated inside the masks.
    """
    value = _integer_literal(node)
    if value is not None:
        return (value, value) if integer.low <= value <= integer.high else None
    mask = _mask_bound(node)
    if mask is not None:
        return (0, mask) if mask <= integer.high else None
    if node.kind != "binary" or node.value not in {"+", "-", "*"}:
        return None
    a, b = (_checked_range(child, integer) for child in node.children)
    if a is None or b is None:
        return None
    if node.value == "+":
        low, high = a[0] + b[0], a[1] + b[1]
    elif node.value == "-":
        low, high = a[0] - b[1], a[1] - b[0]
    else:
        products = [x * y for x in a for y in b]
        low, high = min(products), max(products)
    return (low, high) if integer.low <= low and high <= integer.high else None


def proven_no_trap_index(index, size):
    """Prove both bounds against a fixed array size or a stable slice length floor."""
    if size <= 0:
        return False
    integer = INTEGER_TYPES.get(index.attrs["resolved"].name)
    if integer is None:
        return False
    bounds = _checked_range(index, integer)
    return bounds is not None and 0 <= bounds[0] and bounds[1] < size


def proven_no_trap_operator(node, type_name):
    """Extend literal proofs to masks without changing ordinary debug checks."""
    if proven_operator(node, type_name):
        return True
    if type_name not in INTEGER_TYPES:
        return False
    integer = INTEGER_TYPES[type_name]
    if node.value in {"+", "-", "*"}:
        return _checked_range(node, integer) is not None
    right = node.children[1]
    if node.value == ">>":
        return _masked_below(right, integer.bits)
    if node.value == "<<":
        # C requires a nonnegative signed lhs even for a shift by zero.
        # Bound the count before using it, then check the largest possible product.
        count = _nonnegative_bound(right)
        value = _nonnegative_bound(node.children[0])
        return (count is not None and count < integer.bits and value is not None
                and value <= integer.high >> count)
    return node.value in {"/", "%"} and _positive_masked_divisor(right, integer)


def _positive_masked_divisor(right, integer):
    if right.kind == "binary" and right.value == "|":
        # A set bit rules out zero. Signed divisors must also exclude -1,
        # so require both sides of the OR to have a clear sign bit.
        for i, arg in enumerate(right.children):
            if arg.kind == "literal" and type(arg.value) is int and 0 < arg.value <= integer.high:
                if not integer.signed or _masked_below(right.children[1 - i], integer.high + 1):
                    return True
    return False


def proven_floor_divisor(name, divisor, type_name):
    """Floor remainder handles MIN and -1 without evaluating C's undefined MIN % -1."""
    integer = INTEGER_TYPES[type_name]
    value = _integer_literal(divisor)
    if value is None:
        return _positive_masked_divisor(divisor, integer)
    return (integer.low <= value <= integer.high and value != 0
            and (value != -1 or name == "int.floor_rem"))


def masked_count(args, bits):
    """The count still needs evaluation. Only the range check is redundant."""
    return len(args) == 2 and _masked_below(args[1], bits)


def literal_count(args, bits):
    """The count of a base:int shift or rotate when a literal proves it below the width.

    The frontend already rejects a literal count outside 0..bits-1, so the
    emitted range check could never fail and is left out."""
    if len(args) != 2:
        return None
    count = args[1]
    if count.kind == "literal" and type(count.value) is int and 0 <= count.value < bits:
        return str(count.value)
    return None


def reject_trap_site(text, node):
    """Raise E720 when an emitted line holds a check that traps."""
    match = TRAP_SITE.search(text)
    if match is None:
        return
    if match.group(0).startswith("uni_index"):
        operation, spelling = "index", "an index the checker proves in range"
    elif match.group(0).startswith("uni_range"):
        operation, spelling = "slice range", "a range the checker proves in bounds"
    elif match.group(1):
        operation = f"checked {match.group(1)} {match.group(2)}"
        spelling = "a wrapping form, or operands the checker proves cannot overflow"
    else:
        operation, spelling = "runtime check", "a form the checker proves cannot fail"
    token = node.token if node is not None else None
    raise Fault("E720", f"{operation} can trap in a --no-trap build and is not proven safe; "
                        f"use {spelling}", token)


def no_trap_wasm_evidence(output, binary):
    """Record the trap-capable Wasm instructions left in a no-trap Direct Wasm module.

    The source check already proved every operation; the counts let a reader
    confirm it from the artifact (0x00 unreachable, apart from the filler
    directly after a return that no path executes; 0x6d..0x70 and 0x7f..0x82
    integer div/rem, which trap only on a zero or overflowing divisor)."""
    from crank_lang.backends.shared.resource_profile import wasm_opcode_counts
    counts = wasm_opcode_counts(binary)
    divisions = sum(counts.get(opcode, 0) for opcode in (0x6d, 0x6e, 0x6f, 0x70, 0x7f, 0x80, 0x81, 0x82))
    path = Path(output) / NO_TRAP_ARTIFACT
    path.write_text(json.dumps({"format": "unified.no-trap-wasm.v1", "no_trap": True,
                                "unreachable_instructions": counts.get(0x00, 0)
                                - counts.get("unreachable_after_return", 0),
                                "unreachable_after_return": counts.get("unreachable_after_return", 0),
                                "integer_division_instructions": divisions}, indent=2) + "\n")
    return path


def build_freestanding_native(emitter, source, manifest, compiler, output, optimize, *, no_trap=False):
    """Compile the freestanding C to one object and verify it by artifact."""
    from crank_lang.backends.c.native_build import COFF, MACHO, host_target, rule_prerequisites
    if source.count(HOSTED_MAIN) > 1:
        raise ValueError("unexpected native entry shape")
    source = source.replace(HOSTED_MAIN, "")
    # MSVC targets reference this data marker for floating-point code. Supply it
    # without the CRT, and let multiple freestanding objects share one copy.
    source += "\n#if defined(_WIN32) && defined(_MSC_VER)\n__declspec(selectany) int _fltused = 0x9875;\n#endif\n"
    output.mkdir(parents=True, exist_ok=True)
    cfile, obj = output / "module.c", output / "module.o"
    cfile.write_text(source)
    # The preprocessor's dependency list names every header the build includes.
    depends = subprocess.run([compiler, "-std=gnu11", "-ffreestanding", "-M", str(cfile)], check=True,
                             capture_output=True, text=True, timeout=60).stdout
    # Clang on macOS lists the SDK's SDKSettings.json, which its driver reads for the target version: not a header.
    headers = sorted(Path(path).name for path in rule_prerequisites(depends, [str(cfile)])
                     if path != str(cfile) and Path(path).name != "SDKSettings.json")
    if headers:
        raise ValueError("E721: hosted header reachable in a native freestanding build: " + ", ".join(headers))
    (output / "module.json").write_text(json.dumps(manifest, indent=2) + "\n")
    command = [compiler, "-std=gnu11", "-O2" if optimize else "-O1", "-ffreestanding", "-fno-builtin",
               "-nostdlib", "-fno-stack-protector", "-fno-asynchronous-unwind-tables",
               "-Wno-unused-function", "-c", str(cfile), "-o", str(obj)]
    target = host_target()
    if target == COFF:
        # Clang otherwise embeds the current time in the COFF header.
        command.insert(-3, "-mno-incremental-linker-compatible")
    if platform.machine().lower() in {"aarch64", "arm64"}:
        # Outline atomics call libgcc helpers (__aarch64_ldadd4_acq_rel), which a freestanding object may not reach.
        command.insert(-3, "-mno-outline-atomics")
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)
    # The Windows LLVM distribution ships the COFF tools under their LLVM names.
    nm, objdump = ("llvm-nm", "llvm-objdump") if target == COFF else ("nm", "objdump")
    undefined = subprocess.run([nm, "-u", str(obj)], check=True, capture_output=True, text=True).stdout.split()
    undefined = sorted(set(word for word in undefined if word != "U"))
    # Mach-O's C ABI prefixes external names with an underscore.
    prefix = "_" if target == MACHO else ""
    allowed = sorted(prefix + name for name in COMPILER_ENVIRONMENT_SYMBOLS)
    hosted_symbols = [name for name in undefined if name not in allowed]
    if hosted_symbols:
        raise ValueError("E721: hosted symbol reachable in a native freestanding build: "
                         + ", ".join(hosted_symbols))
    disassembly = subprocess.run([objdump, "-d", "--no-show-raw-insn", str(obj)], check=True,
                                 capture_output=True, text=True).stdout
    trap_instructions = len(re.findall(r"\t(ud2|brk|udf)\b", disassembly))
    if no_trap and trap_instructions:
        raise ValueError(f"no-trap object holds {trap_instructions} trap instructions")
    evidence = {
        "format": "unified.native-freestanding.v1",
        "no_trap": no_trap,
        "command": [Path(arg).name if arg == str(cfile) or arg == str(obj) or arg == compiler else arg
                    for arg in command],
        "undefined_symbols": undefined,
        "allowed_environment_symbols": allowed,
        "trap_instructions": trap_instructions,
        "reachable_functions": (emitter.reachability or {}).get("reachable_functions"),
    }
    emitter.freestanding_command = evidence["command"]
    path = output / FREESTANDING_NATIVE_ARTIFACT
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    return [cfile, obj, output / "module.json", path]


def _nodes(node):
    """Every node under node, through children and node-valued attributes."""
    pending = [node]
    while pending:
        current = pending.pop()
        yield current
        pending.extend(getattr(current, "children", ()))
        for value in getattr(current, "attrs", {}).values():
            if isinstance(value, list):
                pending.extend(item for item in value if hasattr(item, "kind") and hasattr(item, "attrs"))
            elif hasattr(value, "kind") and hasattr(value, "attrs") and hasattr(value, "children"):
                pending.append(value)


def reject_kernel_atomics(ir):
    """Raise E767 when base:atomic is reachable in the kernel target.

    The kernel target is a native freestanding --no-trap object. Linux has its
    own memory model (docs/status/kernel-suitability.md 3.5), so C11 atomics through
    base:atomic are not offered there (docs/design/atomics-design.md section 4).
    """
    from crank_lang.frontend.frontend import Fault
    functions = getattr(ir, "functions", {})
    atomic = {name for name, fn in functions.items() if fn.attrs.get("base_atomic")}
    if not atomic: return
    for name, fn in functions.items():
        if name in atomic: continue
        for node in _nodes(fn):
            if node.kind == "call" and node.children and node.children[0].kind == "name" \
                    and node.children[0].value in atomic:
                raise Fault("E767", "base:atomic is not available in the kernel target "
                            "(--profile freestanding --no-trap)", node.token)
    first = functions[sorted(atomic)[0]]
    raise Fault("E767", "base:atomic is not available in the kernel target "
                "(--profile freestanding --no-trap)", first.token)


KERNEL_PROVIDER_MESSAGE = ("native allocator providers are hosted and not available in the kernel target "
                           "(--profile freestanding --no-trap): their runtime needs libc and traps on misuse; "
                           "take memory from the embedder with arena_from_address instead")


def reject_kernel_providers(program, providers=None):
    """Raise E721 when a native allocator provider is reachable in the kernel target.

    The provider runtime (c_provider_runtime.h, c_provider_domains.h) includes
    <stdlib.h> and calls abort() on a broken contract, so it is a hosted
    operation (docs/status/kernel-suitability.md E721) and cannot meet the no-trap rule.
    The freestanding profile already filters every native-only feature
    (E212); this check runs first so the kernel target names the real reason.
    """
    from crank_lang.frontend.frontend import Fault, native_only_feature_token
    providers = providers or getattr(program, "native_providers", {}) or {}
    if providers:
        raise Fault("E721", KERNEL_PROVIDER_MESSAGE, next(iter(providers.values())).token)
    if getattr(program, "foreign_functions", {}):
        return  # C functions without a provider: the C interop rules decide (E212).
    token = native_only_feature_token(program)
    if token is not None:
        raise Fault("E721", KERNEL_PROVIDER_MESSAGE, token)
