"""Typed IR -> checked, sequenced C -> native executable/library and core Wasm."""
from pathlib import Path
from hashlib import sha256
import collections
import ctypes
from functools import cached_property
from dataclasses import replace
import json
import operator
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from crank_lang.frontend.target_files import WASI_SOCKET_MODES
from crank_lang.frontend.generic_data import vector_block_lanes
from crank_lang.frontend.error_handlers import BUILTIN_FAILURES, diverges, failure_code, shown_name
from crank_lang.frontend.frontend import (Fault, Node, Ty, VOID, BOOL, NUMBERS, RAW_POINTER_TYPES, WRITTEN_OUT_LIMIT, NUMERIC_INTRINSICS, INT_COUNT_INTRINSICS, static_tables, entry_result,
                      error_messages, HOST_CANCELLABLE_IO, HOST_FILE_INTRINSICS, HOST_NETWORK_GRANT_INTRINSICS, HOST_NETWORK_LISTEN,
                      HOST_NETWORK_SERVE)
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_RANGES, INTEGER_TYPES, LANGUAGE_INTEGERS
from crank_lang.ir.ir import lower, _lower_owned_fresh
from crank_lang.semantics.ownership import owns
from crank_lang.frontend.error_data import carries_data, word_type
from crank_lang.ir.call_count_sums import call_count_additions
from crank_lang.ir.loop_accumulators import bounded_accumulator_operations
from crank_lang.ir.monotone_offsets import monotone_offsets
from crank_lang.ir.stable_names import StableNames, function_order
from crank_lang.backends.shared.backend_arena import uses_regions_and_authority, uses_native_providers, reached_program
from crank_lang.backends.shared import backend_arena
from crank_lang.backends.shared.backend_arena import (_ARENA_CALLS, _DICT, _LEAVES, _NODE, _SEQUENCE, _TYPE, _arena_type, _category,
                                                      _other_storage)
from crank_lang.ir.allocator_lowering import BORROWED, MAKING, system_heap_only
from crank_lang.backends.shared.backend_layouts import BackendLayouts, Scalar, Pointer, Reference, Array, Struct, Union, SCALARS, niche_tag, NICHE_EMPTY
from crank_lang.backends.shared.backend_cleanup import (ReleaseArena, ReleaseNativeProvider, ReleaseBuffer, OnSuccess, ForEach, ForEachBuffer,
                             DestroyField, OnVariant, ClearTag, CallDrop, CleanupScheduler, Deferred, owners_after)
from crank_lang.backends.shared.destruction_functions import with_destruction_functions
from crank_lang.backends.shared.backend_sequence import (StepKind, Gate, Parameter, plan_eager, plan_constructor,
                              plan_call, plan_assignment, plan_return, plan_short_circuit,
                              plan_condition, plan_move)
from crank_lang.backends.shared.backend_access import plan_index, plan_range
from crank_lang.backends.shared.copy_loops import BULK_ROUNDS, copy_loop, within
from crank_lang.backends.shared.function_index import FunctionIndex
from crank_lang.backends.c.native_bounds import NativeBoundsFacts
from crank_lang.backends.shared.backend_ops import CheckKind, OperationKind, plan_arithmetic, plan_cast, report_path
from crank_lang.support.compiler_profile import phase
from crank_lang.backends.c.native_freestanding import (build_freestanding_native, literal_count, masked_count, proven_floor_divisor,
                                 proven_no_trap_operator, reject_trap_site, reject_kernel_atomics, reject_kernel_providers)
from crank_lang.backends.shared.build_files import TOOLS, release_source_name, umask
from crank_lang.backends.c.c_memory_limit import apply_memory_limit
from crank_lang.backends.c import c_concurrent, c_error_data, checked_forms, compiler_process, runtime_files
from crank_lang.backends.c.range_sums import range_sums
from crank_lang.backends.c.os_host import OS_HOST_C, OS_HOST_SYMBOLS
from crank_lang.backends.shared.resource_profile import (MEMORY_ARTIFACT, PROFILE_ARTIFACT, STACK_TOP, WASM_PAGE_BYTES,
                              check_base_modules, emitted_profile, has_wasm_evidence, prepare_freestanding,
                              validate_memory_bound, validate_profile, validate_wasm_memory_pages,
                              validate_memory_limit, resolve_wasm_memory_pages, memory_limit_pages,
                              wasm_initial_pages, write_bounded_evidence,
                              verify_freestanding_wasm, verify_wasm_memory, write_memory_evidence,
                              write_profile_evidence)

# Internal test switches. Public file scheduling is selected per build.
# Only file_read_deadlines installs the public deadline adapter.
TASK_FILE_PAIR_EXPERIMENT = False
TASK_FILE_CANCEL_EXPERIMENT = False

CTYPES = {name: scalar.ctype for name, scalar in SCALARS.items()} | {"str": "uni_str"}
# Marks a helper set whose bodies need __multi3 on wasm32. It lives in the
# helper set so a reused cached body brings it along with its other helpers.
WIDE_MULTIPLY = ("__multi3", "")
WASM_MULTI3 = r"""#ifdef __wasm__
/* Clang folds the checked 64-bit product test into a 128-bit multiply that
   wasm32 lowers to compiler-rt's __multi3, which this freestanding link lacks. */
__int128 __multi3(__int128 a, __int128 b) {
    unsigned long long al = (unsigned long long)a, bl = (unsigned long long)b;
    unsigned long long a0 = al & 0xffffffffu, a1 = al >> 32, b0 = bl & 0xffffffffu, b1 = bl >> 32;
    unsigned long long p00 = a0 * b0, p01 = a0 * b1, p10 = a1 * b0, p11 = a1 * b1;
    unsigned long long mid = (p00 >> 32) + (p01 & 0xffffffffu) + (p10 & 0xffffffffu);
    unsigned long long lo = (p00 & 0xffffffffu) | (mid << 32);
    unsigned long long hi = p11 + (p01 >> 32) + (p10 >> 32) + (mid >> 32)
        + (unsigned long long)(a >> 64) * bl + al * (unsigned long long)(b >> 64);
    return (__int128)(((unsigned __int128)hi << 64) | lo);
}
/* A product with 1 << n becomes a 128-bit shift. Clang folds the shifts by 64 below. */
__int128 __ashlti3(__int128 a, int n) {
    unsigned long long lo = (unsigned long long)a, hi = (unsigned long long)(a >> 64);
    if (n & 64) { hi = lo << (n & 63); lo = 0; }
    else if (n) { hi = hi << n | lo >> (64 - n); lo <<= n; }
    return (__int128)(((unsigned __int128)hi << 64) | lo);
}
#endif"""
def _clang_builtin(name, builtin, fallback):
    """A name that is the Clang builtin where the compiler has it and the fallback elsewhere, as in GCC."""
    return (f"#if defined(__has_builtin)\n#if __has_builtin({builtin})\n#define {name} {builtin}\n#endif\n#endif\n"
            f"#ifndef {name}\n{fallback}\n#endif")
def _rotate(direction, bits):
    """C for one rotate. The count is below the width; the mask keeps a count of 0 from shifting by the width."""
    name, unsigned, wide = f"uni_rotate_{direction}{bits}", f"uni_u{bits}", "uni_u64" if bits == 64 else "uni_u32"
    there, back = ("<<", ">>") if direction == "left" else (">>", "<<")
    return _clang_builtin(name, f"__builtin_rotate{direction}{bits}",
                          f"static __attribute__((unused)) {unsigned} {name}({unsigned} x, uni_u32 n) {{ "
                          f"return ({unsigned})((({wide})x {there} n) | (({wide})x {back} (({bits}u - n) & {bits - 1}u))); }}")
# Names for the builtins that only Clang has. Like WIDE_MULTIPLY, the keys live in the helper set.
CLANG_BUILTINS = {("rotate", f"{direction}{bits}"): _rotate(direction, bits) for direction in ("left", "right") for bits in (8, 16, 32, 64)} | {
    # The elementwise form has no errno, so glibc's sqrt is never called for a negative input.
    ("sqrt", name): _clang_builtin(f"uni_sqrt_{name}", "__builtin_elementwise_sqrt", f"#define uni_sqrt_{name} {builtin}")
    for name, builtin in (("f32", "__builtin_sqrtf"), ("f64", "__builtin_sqrt"))}
# Largest single-call function (IR nodes, arena_provenance.walk) marked
# UNI_SINGLE_CALL; see CBackend.single_call_functions.
SINGLE_CALL_INLINE_NODES = 120
# Largest leaf body, in emitted C lines, copied into the native units that call
# it so they can inline it.
NATIVE_HEADER_INLINE_LINES = 200
def reports_wasm_stack(emitter):
    """Whether a Clang Wasm module names an exhausted stack: hosted, and without --no-trap."""
    return emitter.wasm_stack_report or emitter.trap_reports and not emitter.release_reports

DEBUG_RECURSION_STACK = 8 * STACK_TOP
# IR nodes of a function whose debug frame is worth it. Smaller ones have frames of about 200 bytes or
# less: 64 KiB hold hundreds, and far more would exhaust the engine's own stack first, which a WASI
# host reports in its own words instead of R011.
RECURSION_STACK_NODES = 32
# In core: these quicksorts call themselves for the smaller part alone, so a few levels sort any slice.
SHALLOW_RECURSION = frozenset({"sort.crk", "sort_by.crk"})

def clang_wasm_stack(emitter, *, optimize, memory_limit=None, memory_pages=None):
    """The bytes of C stack of a Clang Wasm module: as many as Direct Wasm has.

    A debug build keeps each temporary of a function in the frame, which makes frames about seven times
    as large as those of Direct Wasm. Its stack is eight times as large if a function of some size
    recurses, and only then: elsewhere the pages would be paid for nothing. Memory that the caller
    bounds is left as it is."""
    if (optimize or emitter.profile != "hosted"
            or memory_limit is not None or memory_pages is not None): return STACK_TOP
    def shallow(fn): return fn.attrs.get("core_module") and Path(fn.token.file or "").name in SHALLOW_RECURSION
    recursive = {name for name, fn in emitter.ir.functions.items()
                 if emitter.linkage_facts(fn)[1] > RECURSION_STACK_NODES and emitter.cycle_member(name) and not shallow(fn)}
    if not recursive: return STACK_TOP
    from crank_lang.semantics.host_uses import library_roots
    # An imported module can hold recursion that this program never calls.
    called = emitter.host_uses().reachable(library_roots(emitter.ir)[1])
    return STACK_TOP if recursive.isdisjoint(called) else DEBUG_RECURSION_STACK

def wasm_stack_report():
    return runtime_files.read("c_wasm_stack_report.h")
def watches_stack(emitter, *, profile, target="native", native_artifact=None, no_trap=False, emit=None):
    """Whether the program carries the stack overflow watch (c_stack_watch.h).

    One rule: CBackend.generate() asks it with the defaults, build() with what it was given."""
    if profile != "hosted" or target == "wasm" or native_artifact == "static" or no_trap: return False
    # In C for another build system, the POSIX headers of the watch would meet the names of C imports.
    return ("main" in emitter.ir.functions or bool(emitter.ir.tests)) and not (
        emit and (emitter.foreign_functions or emitter.c_records))
C_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# What C exports and records need of stddef.h and stdint.h: a freestanding unit includes no header (E721).
# Moves the elements of a full buffer to room for at least needed and widens
# its capacity; 0 leaves it as it was. A buffer doubles, so repeated pushes and
# appends cost the same per element; when that much is refused, the exact need
# is tried once. It takes the buffer by address, every Buffer(T) being a
# pointer and two lengths: the caller keeps the three in memory, where passing
# them one by one holds a register each across the caller's hot loop.
ENLARGE_C = """
static __attribute__((unused, noinline, cold)) int uni_enlarge(void *buffer, uni_u64 needed, uni_u64 width) {
    struct { void *data; uni_u64 len, capacity; } now;
    __builtin_memcpy(&now, buffer, sizeof now);
    uni_u64 limit = UNI_ALLOCATION_LIMIT / width, wider = now.capacity <= limit / 2 ? now.capacity * 2 : limit;
    if (needed > limit) return 0;
    void *fresh = wider > needed ? ALLOCATE(wider * width) : 0;
    if (!fresh) { wider = needed; fresh = ALLOCATE(needed * width); }
    if (!fresh) return 0;
#ifdef __wasm__
    uni_copy(fresh, now.data, now.len * width);
#else
    if (now.len) __builtin_memcpy(fresh, now.data, now.len * width);
#endif
    uni_release(now.data);
    now.data = fresh; now.capacity = wider;
    __builtin_memcpy(buffer, &now, sizeof now);
    return 1;
}
"""
FREESTANDING_C_TYPES = "\n".join([
    *(f"typedef __{kind}{bits}_TYPE__ {kind.lower()}{bits}_t;" for kind in ("INT", "UINT") for bits in (8, 16, 32, 64)),
    "typedef __SIZE_TYPE__ size_t;", "#undef offsetof", "#define offsetof __builtin_offsetof"])
# The numbers that native_call passes to and takes from a C export.
PYCTYPES = {name: getattr(ctypes, "c_" + INTEGER_TYPES[name].public_c_name.removesuffix("_t")) for name in LANGUAGE_INTEGERS} | {
    "bool": ctypes.c_uint8, "f32": ctypes.c_float, "f64": ctypes.c_double, "void": None}
# Integers narrower than 32 bits other than u8, which every program has: a program
# that names none keeps the C text, and so the debug lines, it had without them.
_SMALL_INTEGERS = {name: row.c_name for name, row in INTEGER_TYPES.items() if row.bits < 32 and name != "u8"}
def small_integer_typedefs(names):
    """C definitions of the given small types, which c_runtime.h leaves out, all but uni_i8."""
    return "".join(f"typedef {'' if INTEGER_TYPES[name].signed else 'unsigned '}short {c_name};\n"
                   for name, c_name in _SMALL_INTEGERS.items() if name in names and INTEGER_TYPES[name].bits == 16)
# The values that share one 64-bit word with an error code.
_HALF_WORD_RESULTS = frozenset(row.name for row in INTEGER_TYPES.values() if row.bits <= 32) | {"bool"}

_ATOMIC_OPERATION = re.compile(r"__(load|store|swap|compare_exchange|wrapping_add)__ct_\d+$")
# base:atomic Order members by name; the variant tags are never assumed.
_C_MEMORY_ORDERS = {"relaxed": "__ATOMIC_RELAXED", "acquire": "__ATOMIC_ACQUIRE",
                    "release": "__ATOMIC_RELEASE", "acquire_release": "__ATOMIC_ACQ_REL",
                    "sequentially_consistent": "__ATOMIC_SEQ_CST"}
# Orderings C11 forbids for an operation. The checker rejects them (E763); if
# one still arrives, sequentially_consistent is valid everywhere and at least as strong.
_C_INVALID_ORDERS = {"load": frozenset({"release", "acquire_release"}), "store": frozenset({"acquire", "acquire_release"}),
                     "failure": frozenset({"release", "acquire_release"})}

UNUSED_LOCAL = re.compile(r"^(\s+)(?=[A-Za-z_][\w ]*\**\s*\b(u_\w+) = )", re.M)
UNUSED_PARAMETER = re.compile(r"\b(arg_\w+)(?=[,)])")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")


class _NameScan:
    """The words of a text that begin with `prefix`, as IDENTIFIER.findall() would give them.

    The pattern starts with the literal prefix, so the search skips to its
    occurrences and builds no string for any other word; the look-behind then
    drops the ones inside a longer word. A word character that starts no word
    (the last octal digit of an escape in a string) can also precede one, and
    then only the full scan tells where the word began."""
    def __init__(self, prefix):
        self.prefix = prefix
        self.words = re.compile(rf"{prefix}(?<!\w{prefix})\w*").findall
        self.unclear = re.compile(rf"{prefix}(?<=[^\WA-Za-z_]{prefix})").search

    def __call__(self, text):
        if self.unclear(text) is None: return self.words(text)
        return [word for word in IDENTIFIER.findall(text) if word.startswith(self.prefix)]


_LOCAL_WORDS, _PARAMETER_WORDS, _RUNTIME_WORDS = _NameScan("u_"), _NameScan("arg_"), _NameScan("uni_")
# How many names that occur once mark_unused_names looks up before it scans for declarations instead.
UNUSED_LOCAL_PROBES = 32
LINE_MARK = "\0"  # in no C text: c_string escapes it

# What a debugger shows of a debug build: see CBackend.debug_names.
HIDDEN_LOCAL = """#ifdef __clang__
#define UNI_HIDDEN __attribute__((nodebug))
#else
#define UNI_HIDDEN
#endif
"""
_DECLARED_LOCAL = re.compile(r"^(\s+)(?!(?:return|goto|else|case|typedef|if|for|while|do|switch)\b)(?=[A-Za-z_][\w ]*(?:\([\w ]*\))?[ *]+(u_(\w+)_\d+)(?: = |;))", re.M)
_C_TOKENS = re.compile(r"""/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:\.|->)\s*[A-Za-z_]\w*|[{}]|[A-Za-z_]\w*""", re.S).finditer
# The names alone, "" for what holds none: comments, texts and members.
_C_WORDS = re.compile(r"""/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:\.|->)\s*[A-Za-z_]\w*|([A-Za-z_]\w*)""", re.S).findall
_MACROS = re.compile(r"^[ \t]*#[ \t]*define[ \t]+(\w+)(?:\(([^)]*)\))?((?:.*\\\n)*.*)", re.M).findall
# Words of later C and of Clang that a name of the source may equal; _C_KEYWORDS has those of C11.
_MORE_C_WORDS = frozenset("alignas alignof asm bool constexpr false nullptr static_assert thread_local true typeof typeof_unqual".split())


def macro_words(text):
    """{macro of a C text: the names it uses itself}. A local of such a name would capture them."""
    words = {}
    for macro, parameters, body in _MACROS(text):
        words.setdefault(macro, set()).update(
            set(_C_WORDS(body)) - set(IDENTIFIER.findall(parameters)))
    return words


def source_spellings(text, bindings, macros):
    """The C locals and parameters of one function that can carry their source name: {C name: source name}.

    A renamed local must capture no use of another: a second binding of a name may hide the first
    only where the C text does not use the first any more."""
    from crank_lang.frontend.frontend import _C_KEYWORDS
    free = set(_C_WORDS(text))
    wanted = {b["c_name"]: b["name"] for b in bindings if b["c_name"] in free}
    free -= wanted.keys()
    pending = list(free & macros.keys())
    while pending:
        inner = macros[pending.pop()] - free
        free |= inner
        pending.extend(inner & macros.keys())
    named = {}
    for c_name, name in wanted.items():
        if (re.fullmatch(r"[A-Za-z]\w*", name, re.ASCII) and not name.startswith(("u_", "uni_", "UNI_", "arg_"))
                and name not in _C_KEYWORDS and name not in _MORE_C_WORDS and name not in free):
            named.setdefault(name, []).append(c_name)
    repeated = {c_name for c_names in named.values() if len(c_names) > 1 for c_name in c_names}
    hidden = hidden_while_used(text, wanted, repeated) if repeated else ()
    return {c_name: name for name, c_names in named.items() for c_name in c_names if c_name not in hidden}


def hidden_while_used(text, wanted, repeated):
    """Those of the repeated C names that a later one would capture, were both renamed."""
    uses, ends, blocks, declared = {}, [len(text)], [0], {}
    for match in _C_TOKENS(text):
        word = match[0]
        if word == "{":
            blocks.append(len(ends)); ends.append(len(text))
        elif word == "}":
            if len(blocks) == 1: return repeated
            ends[blocks.pop()] = match.start()
        elif word in repeated:
            # A parameter shares its scope with the outermost block of the body.
            declared.setdefault(word, blocks[-1] or 1)
            uses.setdefault(word, []).append(match.start())
    order = list(uses)  # that of their declarations
    return {name for index, name in enumerate(order) for later in order[index + 1:]
            if wanted[later] == wanted[name] and (declared[later] == declared[name] or any(
                uses[later][0] <= use < ends[declared[later]] for use in uses[name]))}


def mark_unused_names(body):
    """Mark locals and parameters the body never reads (-Wunused-*).

    Lowering emits some bindings unconditionally; the attribute keeps GCC and
    Clang quiet without changing code generation."""
    counts = collections.Counter(_LOCAL_WORDS(body))
    counts.update(_PARAMETER_WORDS(body))
    # Either scan changes the body only at a name that occurs once: a local
    # that stands before " = ", or a parameter. Most bodies hold neither and
    # are returned as they are.
    once = [name for name, count in counts.items() if count == 1]
    locals_once = [name for name in once if name.startswith("u_")]
    # Each test reads the body once more, so a body with many such names is scanned directly.
    if len(locals_once) > UNUSED_LOCAL_PROBES or any(name + " = " in body for name in locals_once):
        def local(match):
            return match.group(1) + ("__attribute__((unused)) " if counts[match.group(2)] == 1 else "")
        body = UNUSED_LOCAL.sub(local, body)
    if len(locals_once) == len(once): return body
    signature, newline, rest = body.partition("\n")
    signature = UNUSED_PARAMETER.sub(
        lambda m: m.group(1) + (" __attribute__((unused))" if counts[m.group(1)] == 1 else ""), signature)
    return signature + newline + rest

ALWAYS_INLINE = "static inline __attribute__((always_inline)) "

# Clang's x86-64 convention keeps the slab in its argument register across a
# recursive call. Outside optimized System V builds the macro has no effect.
PRESERVE_RECURSIVE = """#if defined(__clang__) && defined(__x86_64__) && !defined(_WIN32) && defined(__OPTIMIZE__)
#if __has_attribute(preserve_most)
#define UNI_PRESERVE_RECURSIVE __attribute__((preserve_most))
#endif
#endif
#ifndef UNI_PRESERVE_RECURSIVE
#define UNI_PRESERVE_RECURSIVE
#endif
"""


def float_range_test(value, low, high_exclusive):
    """C test that truncating `value` lands in [low, high_exclusive), with
    no call to trunc (a libm call on baseline x86-64). Both bounds are
    integers, so trunc(x) < high iff x < high, and trunc(x) >= low iff
    x > low - 1; where low - 1 has no exact double (-2**63), no double lies
    strictly between it and low, so x >= low is the same test. NaN fails both."""
    below = low - 1
    lower = f"{value} > {float(below)!r}" if int(float(below)) == below else f"{value} >= {float(low)!r}"
    return f"{lower} && {value} < {float(high_exclusive)!r}"

# The spelling of each UTF-8 byte inside a C string literal, and the bytes that spell themselves.
_C_STRING_BYTES = tuple(chr(c) if 32 <= c < 127 and chr(c) not in '\\"?' else f"\\{c:03o}" for c in range(256))
_C_STRING_PLAIN = bytes(c for c in range(256) if len(_C_STRING_BYTES[c]) == 1)

def c_string(text):
    """A C string literal; octal escapes have a bounded length, unlike hexadecimal ones.
    A question mark is escaped because two of them may start a trigraph."""
    encoded = text.encode("utf-8")
    # A trap site is escaped per check and is nearly always plain ASCII: it is then its own spelling.
    if not encoded.translate(None, _C_STRING_PLAIN): return '"' + text + '"'
    return '"' + ''.join(map(_C_STRING_BYTES.__getitem__, encoded)) + '"'


class LoopFrame:
    """A loop being emitted: its cleanup depth, source label and goto targets."""
    def __init__(self, scope, label):
        self.scope, self.label, self.targets = scope, label, {}
        # The scope depth and C label a continue goes to in a range loop, ahead of its step.
        self.latch = None
    def goto(self, kind, fresh):
        if kind not in self.targets: self.targets[kind] = fresh(f"loop_{kind}")
        return self.targets[kind]


class _Reachability:
    """Keep only callee and literal type names across C emission requests.

    HostUses supplies the edges on a miss. Its full answers include source
    nodes, which cannot be shared with another request. A new root set always
    traverses the graph again, even if every function was unchanged.
    """
    def __init__(self, graph, contents, question):
        self.graph, self.ir, self.drops = graph, graph.ir, graph.drops
        self.contents, self.question = contents, question
        self.rows = {}

    def targets(self, name):
        if name in self.rows: return self.rows[name]
        functions = self.ir.functions
        fn = functions[name]
        row = self.contents.kept(self.question, fn, functions)
        if row is None:
            targets = tuple(edge.target for edge in self.graph.direct(name)[1])
            row = targets, tuple(self.graph.made.get(name, ()))
            self.contents.keep(self.question, fn, row, functions)
        elif row[1]:
            self.graph.made[name] = set(row[1])
        self.rows[name] = row[0]
        return row[0]

    def reachable(self, roots):
        pending = [name for name in dict.fromkeys(roots) if name in self.ir.functions]
        seen = set(pending)
        while pending:
            for target in self.targets(pending.pop()):
                if target not in seen:
                    seen.add(target)
                    pending.append(target)
        return seen

    def made_in(self, functions):
        return self.graph.made_in(functions)


class _Survey:
    """What one walk of each function tells the setup, and the table scan after emission.

    Setup asked three questions of every node in turn: does a function need the
    arena runtime or hold the system heap, does it ask for random bytes, does it
    read a static table. Each answer is by function node. A survey belongs to
    one emitter; a function node it does not know has no answer here."""

    def __init__(self, contents=None):
        self.functions = {}  # name -> (function node, arena, holds, elsewhere, random, tables)
        self.contents = contents  # emission_fragments._FunctionContents of a session, which may know a row already

    def add(self, functions):
        """Walk the functions that are not known yet.

        The nodes are those of nodes_of() and static_tables(), and the types and
        calls are judged as direct_heap_calls() judges them."""
        known, types, categories, leaves = self.functions, {}, {}, _LEAVES
        contents = self.contents
        for name, function in functions.items():
            if name in known and known[name][0] is function: continue
            row = None if contents is None else contents.kept("survey", function)
            if row is not None:
                known[name] = function, *row
                continue
            holds = any(parameter.attrs["type"].name in BORROWED for parameter in function.attrs["params"])
            arena = elsewhere = random = tables = False
            pending = [function]
            pop, push, extend = pending.pop, pending.append, pending.extend
            while pending:
                value = pop()
                cls = type(value)
                if cls is not Node:
                    category = categories.get(cls)
                    if category is None: category = categories[cls] = _category(cls)
                    if category is _TYPE:
                        if not arena:
                            arena = types.get(id(value))
                            if arena is None: arena = types[id(value)] = _arena_type(value)
                        continue
                    if category is _DICT: extend(value.values())
                    elif category is _SEQUENCE: extend(value)
                    if category is not _NODE: continue
                children, kind = value.children, value.kind
                if kind == "call":
                    callee = children[0].value
                    if callee in _ARENA_CALLS:
                        arena = True
                        if not elsewhere: elsewhere = _other_storage(callee, value)
                        if callee in MAKING: holds = True
                    elif callee == "host_random_fill": random = True
                elif kind == "static_table": tables = True
                if children: extend(children)
                for item in value.attrs.values():
                    cls = type(item)
                    if cls is Ty:
                        if not arena:
                            arena = types.get(id(item))
                            if arena is None: arena = types[id(item)] = _arena_type(item)
                    elif cls is list:
                        if item: extend([part for part in item if type(part) not in leaves])
                    elif cls not in leaves: push(item)
            known[name] = function, arena, holds, elsewhere, random, tables
            if contents is not None: contents.keep("survey", function, known[name][1:])

    def uses_arena(self, ir):
        """backend_arena.uses_arena(ir), judged from the survey unless a signature answers it."""
        if backend_arena.signature_uses_arena(ir): return True
        self.add(ir.functions)
        return any(self.functions[name][1] for name in ir.functions)

    def without_unused_arena(self, ir, graph=None):
        """backend_arena.without_unused_arena(ir), judged from the survey."""
        reached = reached_program(ir, graph=graph)
        self.add(reached.functions)
        rows = [self.functions[name] for name in reached.functions]
        # A function with an arena type that neither makes nor borrows the heap has an arena of its own.
        if any(elsewhere or arena and not holds for _, arena, holds, elsewhere, _, _ in rows): return ir
        holders = {name for name in reached.functions if self.functions[name][2]}
        if not holders: return reached
        direct = system_heap_only(reached, holders)
        rewritten = replace(direct, functions={name: direct.functions[name] for name in holders})
        if backend_arena.uses_arena(rewritten): return ir
        # The rewriting takes nodes away and adds neither a table nor a call for random bytes.
        for name in holders: self.functions[name] = direct.functions[name], *self.functions[name][1:]
        return direct

    def without_unused_random(self, ir):
        """without_unused_random(ir), which changes nothing where no function asks for random bytes."""
        self.add(ir.functions)
        return without_unused_random(ir) if any(self.functions[name][4] for name in ir.functions) else ir

    def arena_candidates(self, functions):
        """Owned functions whose region or authority use still needs checking."""
        for name, function in functions.items():
            row = self.functions.get(name)
            # Later passes can replace functions or introduce new ones.
            if row is None or row[0] is not function or row[1]: yield function

    def with_tables(self, functions):
        """The functions that may read a static table, in their order."""
        for function in functions:
            row = self.functions.get(function.value)
            if row is None or row[0] is not function or row[5]: yield function


def without_unused_library(ir, graph=None, *, preserve_frontend_roots=False):
    """The program without the functions of core: that neither an entry nor another function of the program reaches.

    What is left of them after the check are impls, which are found by their type. An unused function
    of the program itself stays, with all that it calls. Returns ir itself without an entry.
    """
    if "main" not in ir.functions and not ir.tests and not ir.exports: return ir
    library = {name for name, fn in ir.functions.items() if fn.attrs.get("core_module")}
    if preserve_frontend_roots:
        # Checker.bodies retains trait methods, constant functions and key policies before lowering.
        library -= {name for name in library if ir.functions[name].attrs.get("module_id") == 0
                    or not ir.functions[name].attrs.keys().isdisjoint(("trait_impl", "trait_dispatch", "constant"))}
        for record in ir.records.values():
            library -= {record.attrs.get("key_policy_hash"), record.attrs.get("key_policy_equal")}
    if not library: return ir
    from crank_lang.semantics.host_uses import HostUses
    callbacks = [name for name, fn in ir.foreign_functions.items() if fn.attrs.get("callback")]
    graph = graph or HostUses(ir)
    reached = graph.reachable([*(ir.functions.keys() - library), *callbacks])
    unused = library - reached
    if not unused: return ir
    return replace(ir, functions={name: fn for name, fn in ir.functions.items() if name not in unused},
                   task_functions=ir.task_functions - unused,
                   made_records=ir.made_records if preserve_frontend_roots else graph.made_in(reached))


def without_unused_random(ir):
    """Remove dead callers of the reserved entropy intrinsic before emitting C.

    Other unused functions keep their existing native emission behavior. A
    rootless library or a reachable callback must retain its implementation.
    """
    from crank_lang.frontend.error_handlers import nodes_of
    random_functions = {name for name, fn in ir.functions.items()
                        if fn.attrs.get("core_module") and any(
                            node.kind == "call" and not node.attrs.get("indirect")
                            and ir.call_parts(node)[0] == "host_random_fill" for node in nodes_of(fn))}
    if not random_functions:
        return ir
    from crank_lang.semantics.host_uses import HostUses
    graph = HostUses(ir)
    unreachable = ir.functions.keys() - reached_program(ir, graph=graph).functions.keys()
    removed = random_functions & unreachable
    if not removed:
        return ir
    callers = collections.defaultdict(set)
    for name in unreachable:
        for edge in graph.direct(name)[1]:
            callers[edge.target].add(name)
    pending = list(removed)
    while pending:
        for caller in callers[pending.pop()] - removed:
            removed.add(caller)
            pending.append(caller)
    return replace(ir, functions={name: fn for name, fn in ir.functions.items() if name not in removed})


class CBackend(NativeBoundsFacts):
    # --memory-limit in bytes; build() sets it before generate().
    memory_limit = None
    # Session factories bypass __init__ and build(). They use ordinary scalar
    # emission without test coverage, including when reusing native objects.
    native_lines = None
    _native_vector_add_widths = ()
    _native_vector_compare_widths = ()
    _native_simd_int = False
    _native_simd = False
    _native_vectors_emitted = False

    def __init__(self, checker, *, profile="hosted", _function_emission_reuse=None,
                 _owned_lowering=False, borrowed_dispatch=None, whole=False, experimental_narrow_add=False,
                 experimental_narrow_compare=False, experimental_wide_compare=False,
                 experimental_add32=False, experimental_add64=False, experimental_simd_int=False,
                 experimental_magnitude64=False):
        if type(experimental_magnitude64) is not bool:
            raise ValueError("experimental_magnitude64 must be a bool")
        if experimental_magnitude64 and _function_emission_reuse is not None:
            raise ValueError("experimental_magnitude64 requires uncached emission")
        self._magnitude64 = experimental_magnitude64
        if type(experimental_narrow_add) is not bool:
            raise ValueError("experimental_narrow_add must be a bool")
        if type(experimental_narrow_compare) is not bool:
            raise ValueError("experimental_narrow_compare must be a bool")
        if type(experimental_wide_compare) is not bool:
            raise ValueError("experimental_wide_compare must be a bool")
        if type(experimental_add32) is not bool:
            raise ValueError("experimental_add32 must be a bool")
        if type(experimental_add64) is not bool:
            raise ValueError("experimental_add64 must be a bool")
        if type(experimental_simd_int) is not bool:
            raise ValueError("experimental_simd_int must be a bool")
        self._native_simd_int = experimental_simd_int
        if experimental_narrow_add:
            self._native_vector_add_widths = (8, 16)
        if experimental_add32:
            self._native_vector_add_widths += (32,)
        if experimental_add64:
            self._native_vector_add_widths += (64,)
        if experimental_narrow_compare:
            self._native_vector_compare_widths = (8, 16)
        if experimental_wide_compare:
            self._native_vector_compare_widths += (32, 64)
        if _function_emission_reuse is not None:
            if self._native_vector_add_widths or self._native_vector_compare_widths or self._native_simd_int:
                raise ValueError("experimental SIMD requires uncached emission")
            from crank_lang.backends.c.emission_fragments import _EmissionTransaction
            if type(_function_emission_reuse) is not _EmissionTransaction:
                from crank_lang.backends.c.emitted_c import _EmissionTransaction as LegacyTransaction
                if type(_function_emission_reuse) is not LegacyTransaction:
                    raise TypeError("_function_emission_reuse must be a C emission transaction")
        producer_owned = False
        if borrowed_dispatch is not None:
            if hasattr(checker, "exports") or _function_emission_reuse is not None:
                raise ValueError("borrowed dispatch needs a checker and uncached emission")
            ir = lower(checker, borrowed_dispatch=borrowed_dispatch)
        elif hasattr(checker, "exports"):
            from crank_lang.ir.pass_verify import structural
            ir = checker
            structural(ir, "C backend reused IR")
        else:
            # Owned lowering consumes the checker's function ASTs.
            ir = _lower_owned_fresh(checker) if _owned_lowering else lower(checker)
            producer_owned = _owned_lowering
        self._initialize(ir, profile=profile, _function_emission_reuse=_function_emission_reuse,
                         _producer_owned=producer_owned, whole=whole)

    def emission_program(self, ir):
        return ir

    def _initialize(self, ir, *, profile, _function_emission_reuse, _producer_owned=False, whole=False):
        # Called after verification by the public constructor and by the
        # private session factory that still owns its freshly verified IR.
        self._function_emission_reuse = _function_emission_reuse
        from crank_lang.ir import pass_verify
        audit = self.audit_ir = pass_verify.enabled()
        if audit:
            pass_verify.concrete_calls(ir, "C backend input")
            pass_verify.task_handles(ir, "C backend input")
            from crank_lang.ir.ownership_verify import verify_moves
            verify_moves(ir, "C backend input ownership replay")
        self.ir = ir
        self.lock_sha256 = getattr(ir, "lock_sha256", None)
        self.foreign_functions = getattr(self.ir, "foreign_functions", {})
        self.native_providers = getattr(self.ir, "native_providers", {})
        self.provider_enabled = uses_native_providers(self.ir)
        self.profile = profile
        self.windows_slice_abi = sys.platform == "win32"
        self.task_file_pair_experiment = TASK_FILE_PAIR_EXPERIMENT and profile == "hosted"
        self.file_read_deadlines = False
        self.task_file_cancel_experiment = self.task_file_pair_experiment and TASK_FILE_CANCEL_EXPERIMENT
        self.reachability = self._host_uses = None
        check_base_modules(self.ir)
        if profile == "freestanding":
            self.ir, self.reachability = prepare_freestanding(self.ir)
        self.program = self.ir  # whole keeps its functions that no entry reaches
        if not whole:
            self.ir = self.emission_program(self.ir)
        # The digests of a session, whose last request may have walked a function already.
        self._contents = None if _function_emission_reuse is None else _function_emission_reuse.contents_for(ir)
        self._survey = _Survey(self._contents)
        self.arena_enabled = self._survey.uses_arena(self.ir) or self.provider_enabled
        if self.arena_enabled and not self.provider_enabled and not whole:
            used = self._survey.without_unused_arena(self.ir, graph=self.host_uses(setup=True))
            if used is not self.ir: self.ir, self.arena_enabled = used, False
        if not whole:
            if self.ir is self.program:
                graph = self.host_uses(setup=True) if self._contents is not None else self._host_uses
                self.ir = without_unused_library(self.ir, graph=graph)
            self.ir = self._survey.without_unused_random(self.ir)
        if audit:
            pass_verify.pruned_functions(ir, self.ir, "C backend pruning")
        before_destruction = self.ir.functions
        self.ir, self.destruction = with_destruction_functions(self.ir)
        if not self.arena_enabled and self.ir.functions is not before_destruction:
            # The negative covered only the functions present before this pass.
            # Check new definitions and replacements without revisiting survivors.
            changed = {name: fn for name, fn in self.ir.functions.items() if before_destruction.get(name) is not fn}
            if changed:
                self.arena_enabled = backend_arena.uses_arena(replace(self.ir, functions=changed))
        if self._host_uses is not None and self._host_uses.ir is not self.ir:
            self._host_uses = None
        if _producer_owned and not self.arena_enabled:
            # On compiler-owned IR, uses_arena covers every authority type and
            # authority/fixed-region call the narrower walks would recognize.
            self.authority_enabled = self.region_enabled = False
        else:
            candidates = self._survey.arena_candidates(self.ir.functions) if _producer_owned else None
            self.region_enabled, self.authority_enabled = uses_regions_and_authority(self.ir, self._contents, functions=candidates)
        self.region_only = profile == "freestanding" and self.region_enabled
        self.external_functions = {fn.value for fn in self.ir.tests}
        # Internal functions a caller-supplied native entry references; they
        # keep hidden external linkage instead of unit-local static linkage.
        # Callback bodies are reached from their C symbol wrapper in the entry unit.
        self.c_exports = list(self.ir.exports.values())
        # A C host may call exports from any number of threads at once (c_concurrent.py).
        self.concurrent = bool(self.c_exports)
        self.native_shared_functions = {name for name, fn in self.foreign_functions.items() if fn.attrs.get("callback")} | set(self.c_exports)
        self.names = StableNames(self.ir.module_names, self.ir.made_names)
        self._function_tables()
        self.layouts = BackendLayouts(self.ir.records, self.destruction)
        self.types = {}
        # Spellings this emitter has already resolved, and the assertion lines
        # of a type's layout per target. Both hold only what the uncached path
        # returned for the same key. Module edits can retain assertion lines
        # under the complete record environment.
        self.ctype_spellings = {}
        self.layout_assertion_lines = {}
        self.table_names = {}
        self.helpers = set()
        self.counter = 0
        self.lines = []
        self.indent = 0
        self.env = {}
        self.caps = []
        self.scopes = CleanupScheduler()
        self.failing = False  # in the cleanup of an exit that propagates an error
        self.loops = []

    def _function_tables(self):
        """Assign symbols and classify direct-call results in one pass."""
        symbols, void_results, word_results = {}, set(), set()
        for name, fn in self.ir.functions.items():
            if name in self.external_functions:
                symbols[name] = "uni_" + name
                continue
            # Stable names keep unrelated units unchanged when an import moves.
            attrs = fn.attrs
            symbols[name] = self.names.symbol("u_function_", name, attrs.get("specialization_identity"))
            # C symbols and indirect targets must keep their typed return ABI.
            if attrs.get("c_symbol") or attrs.get("indirect_target"): continue
            result = attrs["return"]
            if result.name != "error": continue
            # E!void returns its code alone. A payload up to 32 bits can
            # share a word with the code. Wider results stay structs.
            if result.elem == VOID: void_results.add(name)
            elif result.elem.name in _HALF_WORD_RESULTS: word_results.add(name)
        if len(set(symbols.values())) != len(symbols):
            raise ValueError("Two functions map to one C symbol")
        self.function_symbols = symbols
        self.typed_void_results, self.typed_word_results = void_results, word_results

    def host_uses(self, *, setup=False):
        # Both arena and library pruning can inspect the same program. Keep
        # their graph for directory detection if pruning left the IR intact.
        if self._host_uses is None or self._host_uses.ir is not self.ir:
            from crank_lang.semantics.host_uses import HostUses
            graph = HostUses(self.ir)
            # Imported summaries are outside the function digests. Cleanup
            # edges additionally depend on the complete record declarations.
            if self._contents is not None and not self.ir.imported:
                question = "program edges" if setup else "emitted edges"
                if graph.drops.plans is not None:
                    key = self._cleanup_key()
                    question = (question, key) if key is not None else None
                if question is not None:
                    graph = _Reachability(graph, self._contents, question)
            self._host_uses = graph
        return self._host_uses

    def fail(self, n, detail):
        raise Fault("B001", detail, n.token)
    def fresh(self, prefix="v"):
        self.counter += 1
        return f"u_{prefix.replace('@', '_')}_{self.counter}"
    no_trap = False
    component = False  # a Wasm build whose exports follow the canonical ABI
    trap_site = None
    def site_expr(self, n):
        """expr() for a no-trap build: an emitted check is charged to the
        innermost expression being lowered, so E720 points at the operator."""
        outer, self.trap_site = self.trap_site, n
        try:
            return CBackend.expr(self, n)
        finally:
            self.trap_site = outer
    def line(self, text):
        if self.no_trap: reject_trap_site(text, self.trap_site)
        if self.debug_lines: text = self.mark_line(text)
        self.lines.append("    " * self.indent + text)
    # A debug build maps its C to source lines for a debugger. Each C line ends in a mark
    # until the text is complete, so whatever reads or moves it in between sees no #line.
    debug_lines = False
    def debug_binding(self, node, parameter=False):
        """Keep C identifiers from lowering. Never forward a C expression to a debugger."""
        place = self.env[node.value]
        indirect = place.startswith("(*") and place.endswith(")")
        name = place[2:-1] if indirect else place
        # The result slot of a parallel spawn is uninitialized until a wait.
        if not name.isidentifier() or node.attrs.get("task_parallel"):
            name = None
        ty = node.attrs["type" if parameter else "resolved"]
        self.debug_bindings.append(dict(name=node.value, type=str(ty), line=node.token.line,
                                        c_name=name, indirect=indirect, parameter=parameter))

    def mark_line(self, text):
        token = self.trap_site.token
        if not token.file or token.line < 1: return text
        if token.file not in self.line_files:
            # A debugger needs the actual file name. Only a trap report
            # has a byte budget that can require dropping the path prefix.
            self.line_files[token.file] = len(self.line_files), c_string(token.file)
        mark = f"{LINE_MARK}{token.line}:{self.line_files[token.file][0]}"
        return text.replace("\n", mark + "\n") + mark
    def with_debug_lines(self, text):
        """text with a #line before each marked line, and one that ends the marked lines."""
        if not self.debug_lines: return text
        names = [name for _, name in self.line_files.values()]
        lines, file, following = [], None, None
        for line in text.split("\n"):
            line, marked, mark = line.partition(LINE_MARK)
            if marked:
                number, _, index = mark.partition(":")
                number = int(number)
                if index != file: lines.append(f"#line {number} {names[int(index)]}")
                elif number != following: lines.append(f"#line {number}")
                file, following = index, number + 1
            elif file is not None:
                lines.append('#line 1 "generated.c"')
                file = None
            lines.append(line)
        return "\n".join(lines)
    def debug_names(self, fn, text):
        """The definition of fn under the names of its source, for a debugger; a debug build alone.

        The text keeps the generated names, which every reader of it knows. A #define renames
        each one, and only where the C compiler has no macro of that name. Temporaries are hidden."""
        if not self.debug_lines: return text
        thunks, end, text = text.rpartition(TASK_THUNK_END + "\n")
        head, newline, rest = text.partition("\n")  # the linkage in the head depends on the unit
        renamed = self.debug_texts.get(fn.value)
        if renamed is None or renamed[0] != rest:
            bindings = self.debug_functions[self.function_symbols[fn.value]]["bindings"]
            spellings = source_spellings(text, bindings, self.macro_words)
            for binding in bindings: binding["c_alias"] = spellings.get(binding["c_name"])
            kept, names = {b["c_name"] for b in bindings}, {b["name"] for b in bindings}
            shown = _DECLARED_LOCAL.sub(
                lambda m: m[1] if m[2] in kept or m[3] in names else m[1] + "UNI_HIDDEN ", rest)
            renamed = self.debug_texts[fn.value] = (
                rest, "".join(f"#ifndef {name}\n#define {c_name} {name}\n#endif\n" for c_name, name in spellings.items()),
                shown + "".join(f"\n#undef {c_name}" for c_name in spellings))
        return thunks + end + renamed[1] + head + newline + renamed[2]
    # Hosted debug builds name the code and source line of a failed
    # check (c_trap_report.h); build() turns this on before generate().
    trap_reports = False
    # A native library with C exports: it reports in --release too, and its host may take the report.
    trap_hook = release_reports = False
    # A hosted release Clang Wasm module: trap_report tells an exhausted stack and nothing else.
    wasm_stack_report = False
    source_folder, source_collections = None, ()
    # A hosted Linux executable, or a test, names a stack overflow (c_stack_watch.h), also in --release.
    # None: generate() decides by watches_stack(), so emitted C is the same whoever asks for it;
    # build() turns the watch off where its target or artifact has no place for it.
    watch_stack = None
    def placed(self, fn, text):
        """The definition of fn for the table that names the function of a stack overflow.

        Only debug builds have it: the text of a release executable names no source."""
        text = self.debug_names(fn, text)
        if not (self.watch_stack and self.trap_reports) or self.release_reports: return text
        thunks, end, text = text.rpartition(TASK_THUNK_END + "\n")
        self.trap_site = fn
        return f"{thunks}{end}UNI_PLACED\n{text}\nUNI_PLACE({self.function_symbols[fn.value]}, {self.source_site()})"
    def note_runtime(self, *names):
        """The files of runtime/c that this program's C holds: inputs of the build, for build.json."""
        self.__dict__.setdefault("runtime_headers", set()).update(names)
    def listener_runtime(self, grants, search, scheduled):
        """The grant runtime, or that of core:listener and core:server for a native program that names them.

        A listener and connections fixed at the build (crank-stream --grant-fd) or task
        I/O under --parallel-io do not go together yet: such a build gets ListenerUnavailable."""
        serves = search.has(SERVE_CALL)
        if not serves and not search.has(LISTEN_CALL): return grants
        fixed = (getattr(self, "_network_grants", None) is not None or getattr(self, "_windows_network_grants", None) is not None
                 or getattr(self, "worker_network", False) == "slots")
        absent = LISTEN_ABSENT + (SERVE_ABSENT if serves else "")
        if fixed or scheduled: return absent + grants
        self.listens = True
        # The server takes the checks of the grant and of a peer from the listener's file.
        self.serves = serves
        server = (self.runtime_text("c_server_runtime.h") + self.runtime_text("c_server_windows.h")
                  + "#ifndef UNI_SERVE_START\n" + SERVE_ABSENT + "#endif\n") if serves else ""
        return ("#ifdef __wasm__\n" + absent + grants + "\n#else\n#ifdef _WIN32\n"
                + self.runtime_text("c_process_windows_prelude.h") + "\n#endif\n" + self.runtime_text("c_listener_runtime.h")
                + "#define UNI_LISTEN_START 1\n" + server + "#endif\n")

    def runtime_text(self, name):
        self.note_runtime(name)
        return runtime_files.read(name)
    def report_traps(self):
        self.trap_reports, self.report_files, self.line_files = True, {}, {}
        self.expr, self.place = self.site_expr, self.site_place
    def site_place(self, n):
        outer, self.trap_site = self.trap_site, n
        try:
            return CBackend.place(self, n)
        finally:
            self.trap_site = outer
    def source_site(self):
        token = self.trap_site.token
        file = token.file or "<source>"
        if file not in self.report_files:
            name = release_source_name(file, self.source_folder, self.source_collections) if self.release_reports else file
            self.report_files[file] = report_path(name)
        return c_string(f"{self.report_files[file]}:{token.line}:{token.col}")
    def site_argument(self):
        """The trailing argument naming the source line for a checked helper, or nothing."""
        return f" UNI_AT({self.source_site()})" if self.trap_reports else ""
    def trap(self, code, message):
        """The C call for a failed check; the code is the interpreter's for the same fault."""
        if not self.trap_reports: return "uni_trap()"
        return f"uni_trap_at({c_string(code)}, {c_string(message)}, {self.source_site()})"
    def type_name(self, prefix, ty):
        return prefix + self.names.digest(self.names.text(repr(ty)))
    def table_name(self, table):
        # table.symbol holds the names of the checker.
        name = self.table_names.get(table.symbol)
        if name is None:
            digest = self.names.digest(self.names.text(repr(table.ty)) + repr(table.values))
            name = self.table_names[table.symbol] = f"uni_table_{table.name}_{digest}"
        return name
    def ctype(self, ty):
        spelling = CTYPES.get(ty.name)
        if spelling is not None: return spelling
        # A type keeps its spelling for the whole emitter: the IR and its C
        # records are fixed after setup, and self.types only gains entries.
        spelling = self.ctype_spellings.get(ty)
        if spelling is None: spelling = self.ctype_spellings[ty] = self.spell_ctype(ty)
        return spelling
    def spell_ctype(self, ty):
        """The spelling of a type that is not a scalar, declaring it on first use."""
        c_spelling = self.c_boundary_ctype(ty)
        if c_spelling is not None: return c_spelling
        if ty in self.types: return self.types[ty][0]
        name = self.type_name("uni_type_", ty)
        self.types[ty] = (name, "")
        decl = "typedef " + self.declaration(self.layouts.representation(ty), name) + ";"
        # Insert after dependencies, preserving definition order.
        del self.types[ty]
        self.types[ty] = (name, decl)
        return name
    def ordered_types(self):
        """self.types by nesting depth and C name, so that each type follows those its definition names.

        Bodies meet types in an order that a function of another module can change; this one no other type can."""
        named, depths = {name: held for name, held in self.types.values()}, {}
        def depth(name):
            known = depths.get(name)
            if known is None:
                known = depths[name] = 1 + max((depth(used) for used in _DECLARED_TYPES(named[name]) if used != name and used in named), default=0)
            return known
        try: return dict(sorted(self.types.items(), key=lambda item: (depth(item[1][0]), item[1][0])))
        finally: depth = None  # its own closure cell would keep the program until a full collection
    @property
    def c_records(self):
        from crank_lang.frontend.c_interop import c_ordered_records
        return c_ordered_records(self.ir.records)
    export_source = (None, ())  # the folder of the root file and the collections, for the file names of the surface
    @cached_property
    def world(self):
        """The surface as a component: module.wit, the canonical entry points and module.component.wasm; E217 when it has none."""
        from crank_lang.frontend.export_surface import component_world
        return component_world(self.surface, freestanding=self.profile == "freestanding")
    @cached_property
    def surface(self):
        """The exports, described once for the header, the manifest and the wrappers."""
        from crank_lang.frontend.export_surface import export_surface
        folder, collections = self.export_source
        return export_surface(self.ir, checked=not self.no_trap, trap_hook=self.trap_hook,
                              source_name=lambda file: release_source_name(file, folder, collections))
    @cached_property
    def c_bools(self):
        from crank_lang.frontend.c_interop import reads_c_bools
        return reads_c_bools(self.ir)
    def c_boundary_ctype(self, ty):
        """C spelling of base:c types: pointers, CFn typedefs and C-layout structs."""
        from crank_lang.frontend.c_interop import is_c_pointer, is_c_function, c_type_name
        if is_c_pointer(ty): return c_type_name(ty, None)
        if is_c_function(ty):
            if ty not in self.types:
                name = self.type_name("uni_cfn_", ty)
                signature = ty.args[0]
                # C spellings (int64_t, not the guest's uni_i64) so the typedef is
                # the exact type of the C prototype that receives it.
                params = ", ".join(c_type_name(p, None) for p in signature.args) or "void"
                self.types[ty] = (name, f"typedef {c_type_name(signature.elem, None)} (*{name})({params});")
            return self.types[ty][0]
        if ty.name == "array": return self.c_arrays.get(ty)
        record = self.ir.records.get(ty.name) if not ty.args else None
        if record is not None and getattr(record, "attrs", {}).get("c_layout"): return f"struct {ty.name}"
        return None
    @cached_property
    def c_arrays(self):
        from crank_lang.frontend.c_interop import c_array_names
        return c_array_names(self.c_records)
    def declaration(self, rep, name):
        if isinstance(rep, Scalar): return f"{rep.ctype} {name}"
        if isinstance(rep, Pointer) and rep.const and rep.pointee.name == "fn" and rep.pointee.size is None:  # not the data of a slice of them
            signature = rep.pointee
            params = ", ".join(self.ctype(p) for p in signature.args) or "void"
            return f"{self.ctype(signature.elem)} (*{name})({params})"
        if isinstance(rep, Reference): return f"{self.ctype(rep.ty)} {name}"
        if isinstance(rep, Pointer):
            pointee = "char" if rep.pointee.name == "char" else self.ctype(rep.pointee)
            return f"{'const ' if rep.const else ''}{pointee} *{name}"
        if isinstance(rep, Array): return self.declaration(rep.element, f"{name}[{rep.count}]")
        if isinstance(rep, (Struct, Union)):
            kind = "struct" if isinstance(rep, Struct) else "union"
            fields = " ".join(self.field_alignment(f) + self.declaration(f.representation, f.name) + ";" for f in rep.fields)
            return f"{kind} {{ {fields} }} {name}"
        raise ValueError(f"Unsupported representation: {rep}")
    def field_alignment(self, field):
        """_Alignas of an align(N) field. The second specifier keeps the type's own
        alignment when it is stricter: C rejects one that would lower it."""
        if field.alignment == 1: return ""
        return f"_Alignas({field.alignment}) _Alignas({self.ctype(field.representation.ty)}) "
    small_integers = frozenset()  # the types of _SMALL_INTEGERS the emitted text names, set by generate()
    def layout_types(self):
        return [*(Ty(name) for name in CTYPES if name != "void" and (name not in _SMALL_INTEGERS or name in self.small_integers) and (name != "Arena" or self.arena_enabled) and (name != "NativeAllocator" or self.provider_enabled) and (name not in {"Allocator", "SystemAllocator"} or self.authority_enabled)), *self.types]
    def describe_layout(self, rep, layout):
        result = dict(kind=layout.kind, size=layout.size, alignment=layout.alignment)
        if isinstance(rep, Reference):
            result.update(kind="reference", type=str(rep.ty))
        elif isinstance(rep, Pointer):
            result.update(pointee=str(rep.pointee), const=rep.const)
        elif isinstance(rep, (Struct, Union)):
            result["fields"] = [dict(name=f.name, offset=f.offset,
                layout=self.describe_layout(r.representation, f.layout))
                for r, f in zip(rep.fields, layout.fields)]
        elif isinstance(rep, Array):
            result.update(count=layout.count, stride=layout.stride,
                          element=self.describe_layout(rep.element, layout.element))
        return result
    def layout_manifest(self):
        # Named references keep repeated aggregate graphs linear in type count.
        return {"format": "unified.backend-layouts.v1", "targets": {
            target: {str(ty): self.describe_layout(self.layouts.representation(ty),
                         self.layouts.layout(ty, target)) for ty in self.layout_types()}
            for target in ("native64", "wasm32")}}
    def layout_assertions(self, types=None):
        if types is None: types = self.layout_types()
        lines = []
        for target, pointer_size in (("wasm32", 4), ("native64", 8)):
            lines.append("#ifdef __wasm__" if target == "wasm32" else "#else")
            lines.append(f'_Static_assert(sizeof(void *) == {pointer_size} && _Alignof(void *) == {pointer_size}, "unsupported pointer ABI");')
            for ty in types: lines += self.layout_assertion(ty, target)
        lines.append("#endif")
        return "\n".join(lines)
    def layout_assertion(self, ty, target):
        # module.c and the native units assert the same native64 layouts.
        lines = self.layout_assertion_lines.get((ty, target))
        if lines is None: lines = self.layout_assertion_lines[ty, target] = tuple(self.checked_layout(ty, target))
        return lines
    def checked_layout(self, ty, target):
        ctype = self.ctype(ty)
        layout = self.layouts.layout(ty, target)
        lines = [f'_Static_assert(sizeof({ctype}) == {layout.size} && _Alignof({ctype}) == {layout.alignment}, "layout mismatch: {ctype}");']
        def members(rep, current, prefix="", base=0):
            # Named field types have independent assertions. Recurse only
            # into anonymous aggregates and one physical array element.
            if isinstance(rep, (Struct, Union)):
                for shape, field in zip(rep.fields, current.fields):
                    if not field.name:  # the union of an E!T whose E carries data
                        members(shape.representation, field.layout, prefix, base + field.offset)
                        continue
                    path = prefix + field.name
                    offset = base + field.offset
                    lines.append(f'_Static_assert(__builtin_offsetof({ctype}, {path}) == {offset}, "offset mismatch: {ctype}.{path}");')
                    expression = f"(({ctype} *)0)->{path}"
                    lines.append(f'_Static_assert(sizeof({expression}) == {field.layout.size} && _Alignof(__typeof__({expression})) == {field.layout.alignment}, "field layout mismatch: {ctype}.{path}");')
                    members(shape.representation, field.layout, path + ".", offset)
            elif isinstance(rep, Array):
                path = prefix[:-1] + "[0]"
                lines.append(f'_Static_assert(sizeof((({ctype} *)0)->{path}) == {current.stride}, "array stride mismatch: {ctype}.{path}");')
                members(rep.element, current.element, path + ".", base)
        members(self.layouts.representation(ty), layout)
        members = None  # one self-referring closure a layout would wait for a full collection
        return lines
    def unit_definitions(self, tables):
        """Every definition that a native unit takes only when it names it, by C name.

        Each one names only others that module.c defines before it, so they form no
        cycle: a record refers to its own type only by an Id, which is a number.
        A type carries the assertions of its layout, so units cannot disagree on it.
        """
        def checked(declaration, ty): return "\n".join([declaration, *self.layout_assertion(ty, "native64")])
        return {
            **{_SMALL_INTEGERS[name]: checked(small_integer_typedefs({name}), Ty(name)) for name in self.small_integers},
            **{name: checked(declaration, ty) for ty, (name, declaration) in self.types.items()},
            **tables, **{name: text for name, text in self.helper_texts.items() if text != WASM_MULTI3}}
    def temporary(self, ty, expression, track=True):
        if ty == VOID:
            self.line(expression + ";")
            return "0"
        name = self.fresh()
        if ty == BOOL and self.c_bools: expression = f"({expression}) != 0"
        self.line(f"{self.ctype(ty)} {name} = {expression};")
        if track and self.scopes and owns(ty,self.ir.records):
            self.scopes.current.add_owner(name, ty, temporary=True)
        return name
    def text(self, s):
        return f"(uni_str){{{c_string(s)}, {len(s.encode('utf-8'))}ULL}}"
    def ty(self, n): return n.attrs["resolved"]
    def windows_slice_locals(self, fn):
        # The Windows x64 ABI passes a two-word struct indirectly. Clang
        # can then treat a store through out.data as changing out.len and
        # lose the trip count. Snapshot the by-value descriptors, leaving
        # their elements and any permitted aliases untouched.
        if not self.windows_slice_abi: return ()
        params = fn.attrs["params"]
        if not any(p.attrs["mutable"] and p.attrs["type"].name == "slice" for p in params): return ()
        if not self.has_loop(fn.children): return ()
        return {p.value for p in params if p.attrs["type"].name == "slice" and not p.attrs.get("readonly")}

    def signature(self, fn, spell=None):
        if spell is None: spell = self.ctype
        params = []
        snapshots = self.windows_slice_locals(fn)
        passed = self.passed_buffers(fn)
        for p in fn.attrs["params"]:
            ty = p.attrs["type"]
            # A mut argument is exclusive for the call (SPEC.md, "Mutable
            # parameter exclusivity"), so its cell aliases no other parameter.
            # Scalars only: restrict on aggregate parameters changed Clang's
            # inlining and cost binary-trees 1.8% instructions.
            restrict = "restrict " if ty.name in PYCTYPES else ""
            pointer = f" *{restrict}" if p.attrs["mutable"] and ty.name != "slice" else " "
            if p.attrs["binding"] in passed:
                params.append(f"{spell(ty.elem)} *data_{p.value}, uni_u64 len_{p.value}")
            elif p.attrs.get("readonly"):
                params.append(f"const {spell(ty)} *arg_{p.value}")
            elif p.value in snapshots:
                params.append(f"{spell(ty)} incoming_{p.value}")
            else:
                params.append(f"{spell(ty)}{pointer}arg_{p.value}")
        cap = fn.attrs.get("using")
        if cap: params.append(f"{spell(Ty(cap))} *u_context __attribute__((unused))")
        linkage = "" if fn.value in self.external_functions else "static inline __attribute__((unused)) "
        if linkage and fn.attrs.get("written_in_place") and not self.cycle_member(fn.value):
            # The body of a format.write call: its caller pays for the calls in it and for nothing else.
            linkage = ALWAYS_INLINE + "__attribute__((unused)) "
        elif linkage and self.grows_storage(fn): linkage += "__attribute__((noinline)) "
        elif linkage and (self.small_fallible_leaf(fn) or self.recursion_leaf(fn)):
            # Inlined, the caller's try tests the callee's own failure
            # condition, and no status word or error slot is written.
            linkage = ALWAYS_INLINE + "__attribute__((unused)) "
        elif linkage and (self.borrowed_lookup(fn) or self.small_predicate(fn) or self.small_enum_reader(fn)): linkage += "UNI_LOOKUP "
        elif linkage and "destroys" in fn.attrs: linkage += "__attribute__((noinline, cold)) "
        elif linkage and self.loop_after_fast_path(fn): linkage += "__attribute__((noinline)) "
        if fn.value in self.preserved_recursive_functions:
            linkage += "UNI_PRESERVE_RECURSIVE "
        result = spell(fn.attrs['return'])
        if fn.value in self.typed_void_results:
            result = f"{self.result_macro(fn.attrs['return'], 'RES')}({result})"
        elif fn.value in self.typed_word_results:
            result = f"{self.result_macro(fn.attrs['return'], 'RES')}({result})"
        return f"{linkage}{result} {self.function_symbols[fn.value]}({', '.join(params) or 'void'})"
    @cached_property
    def preserved_recursive_functions(self):
        """Direct branching recursion over a shared read-only slab.

        Ordinary calls make the caller keep a copy of the slab pointer and
        reload the argument before each call. Preserving that argument helps
        when more than one child is called, with a leaf body containing only
        slab reads and simple computation. Recursive writers retain the
        ordinary convention because extra register saves on each leaf can
        outweigh the moves saved on internal calls.
        """
        from crank_lang.semantics.arena_provenance import walk

        if self.profile == "freestanding": return frozenset()
        candidates = set()
        for name, fn in self.ir.functions.items():
            params = fn.attrs["params"]
            if (not params or name in self.external_functions or name in self.native_shared_functions
                    or any(fn.attrs.get(key) for key in ("using", "c_symbol", "indirect_target"))):
                continue
            # Borrowed parameters are ineligible as function values (E710).
            slab = params[0].attrs
            ty = slab["type"]
            if ty.name != "buffer" or ty.size != "slab" or not slab.get("readonly"):
                continue
            result = fn.attrs["return"]
            if result.name not in INTEGER_TYPES:
                continue
            recursive = 0
            for node in walk(fn):
                if node.kind != "call": continue
                callee, args = self.ir.call_parts(node)
                if callee == "id_index": continue
                if callee != name: break
                argument = args[0]
                if argument.kind == "prefix" and argument.value == "ref":
                    argument = argument.children[0]
                if argument.kind != "name" or argument.attrs.get("binding") != slab["binding"]: break
                recursive += 1
            else:
                if recursive >= 2: candidates.add(name)
        if candidates:
            # Generated function references must retain the ordinary C ABI.
            for fn in self.ir.functions.values():
                candidates.difference_update(self.linkage_facts(fn)[5])
        return frozenset(candidates)

    # Integer argument registers of the x86-64 C calling convention.
    ARGUMENT_REGISTERS = 6
    def passed_buffers(self, fn):
        """Bindings of the read-only buffer and slab parameters passed as data and length.

        A pointer to the caller's descriptor makes every call of a recursive
        reader load data again, and the caller keep the descriptor in memory.
        Only a parameter whose uses need no descriptor qualifies: an element,
        the length, a view, or an argument that is passed the same way. The
        borrow is shared for the whole call, so no one changes either word.
        """
        if "_passed_buffers" not in self.__dict__:
            functions = self.ir.functions
            kept = {test.value for test in self.ir.tests} | self.native_shared_functions
            passed = {}
            for name, reader in functions.items():
                if name in kept: continue
                params = reader.attrs["params"]
                bindings = {p.attrs["binding"] for p in params
                            if p.attrs.get("readonly") and p.attrs["type"].name == "buffer"}
                if not bindings: continue
                hidden = (reader.attrs["return"].name not in CTYPES) + (reader.attrs.get("using") is not None)
                extra = sum(p.attrs["type"].name in {"slice", "str"} and not p.attrs.get("readonly")
                            for p in params)
                if len(params) + len(bindings) + extra + hidden <= self.ARGUMENT_REGISTERS:
                    passed[name] = bindings
            if passed:
                for caller in functions.values():
                    for name in self.linkage_facts(caller)[5]: passed.pop(name, None)
            # Resolve forwarding against this request's signatures. A changed
            # callee can force all its callers to retain their descriptors.
            edges = []
            for name, bindings in passed.items():
                needed, calls = self.descriptor_uses(functions[name], bindings)
                bindings.difference_update(needed)
                for binding, target, i in calls:
                    params = functions[target].attrs["params"] if target in passed else ()
                    if i < len(params):
                        edges.append((bindings, binding, passed[target], params[i].attrs["binding"]))
                    else:
                        bindings.discard(binding)
            changed = True
            while changed:
                changed = False
                for bindings, binding, targets, target in edges:
                    if binding in bindings and target not in targets:
                        bindings.remove(binding)
                        changed = True
            self._passed_buffers = passed
        return self._passed_buffers.get(fn.value, ())
    def passed_positions(self):
        """What a caller's text depends on: each function and its parameters passed as two words."""
        return tuple((name, i) for name, fn in self.ir.functions.items()
                     for i, p in enumerate(fn.attrs["params"]) if p.attrs["binding"] in self.passed_buffers(fn))
    def descriptor_uses(self, reader, bindings):
        """Descriptor reads and forwarded arguments, independent of the callees' bodies and signatures."""
        contents = self._contents
        if contents is not None:
            kept = contents.kept("descriptor uses", reader)
            if kept is not None: return kept
        from crank_lang.semantics.arena_provenance import walk
        uses, calls = dict.fromkeys(bindings, 0), []
        def count(node, step):
            if node.kind == "name" and node.attrs.get("binding") in uses:
                uses[node.attrs["binding"]] += step
                return True
        for node in walk(reader):
            count(node, 1)
            if node.kind == "index" or (node.kind == "member" and node.value == "len"):
                count(node.children[0], -1)
            elif node.kind == "call":
                name, args = self.ir.call_parts(node)
                if name == "view": count(args[0], -1)
                else:
                    for i, arg in enumerate(args):
                        if count(arg, -1): calls.append((arg.attrs["binding"], name, i))
        facts = frozenset(binding for binding, left in uses.items() if left), tuple(calls)
        if contents is not None: contents.keep("descriptor uses", reader, facts)
        return facts
    def passed_argument(self, fn, parameter, value):
        """The C arguments for one parameter; value is its address when it is read-only."""
        if parameter.attrs["binding"] in self.passed_buffers(fn): return f"({value})->data, ({value})->len"
        return value
    # IR nodes of the largest borrowed lookup that is always inlined.
    LOOKUP_NODES = 96
    def borrowed_lookup(self, fn):
        # A small function returning a reference or view into its arguments
        # (core.map get, get_key_ref) is always inlined. Clang's budget
        # weighs the out-of-line body: one more bounds check on a lookup
        # (a key-buffer slice) tips it, and the caller then loses the key
        # length it knows, so the hash and compare stay generic loops.
        # Inlined, the reference needs no result struct either.
        result = fn.attrs["return"]
        if result.name == "error": result = result.elem
        return (result is not None and result.name in {"ref", "slice"}
                and self.function_shape(fn)[0] <= self.LOOKUP_NODES
                and not self.reaches_itself(fn))
    # IR nodes of the largest predicate that is always inlined.
    PREDICATE_NODES = 48
    def small_predicate(self, fn):
        # A small test of a borrowed value (core.map holds) is always inlined:
        # as a call it makes its caller save what it holds in registers.
        if fn.attrs["return"].name != "bool" or not any(p.attrs.get("readonly") for p in fn.attrs["params"]): return False
        _, count, called, _, _, _, loops = self.linkage_facts(fn)
        if count > self.PREDICATE_NODES or loops: return False
        functions = self.ir.functions
        return all(self.loop_free_leaf(name) for name in called if name in functions)
    def small_enum_reader(self, fn):
        # A small function without a loop whose result is an enum larger than
        # two registers is always inlined. As a call it writes the enum to
        # memory, and its caller reads the tag back to match it; inlined, the
        # arms follow from the tests that chose the variant.
        ty = fn.attrs["return"]
        record = self.ir.records.get(ty.name)
        if record is None or record.kind != "enum" or self.layouts.layout(ty, "native64").size <= 16: return False
        functions, left, pending = self.ir.functions, self.LOOKUP_NODES, [fn.value]
        while pending:  # what it calls is counted at each call, so a cycle runs out of nodes
            _, count, _, callees, _, _, loops = self.linkage_facts(functions[pending.pop()])
            left -= count
            if loops or left < 0: return False
            pending.extend(callees)
        return True
    def has_loop(self, statements):
        pending = list(statements)
        while pending:
            n = pending.pop()
            if n.kind == "while" or n.kind == "for": return True
            for key in ("body", "else"): pending.extend(n.attrs.get(key) or ())
        return False
    def loop_after_fast_path(self, fn):
        # A loop that goes on with the parameters of a loop-free function, after
        # that function's own tests (core.map lookup_next after lookup), stays
        # a call. Inlined, the rare loop takes the registers of the fast path.
        # The compiler asks for every function, so only statements are read.
        if "_after_fast_path" not in self.__dict__:
            found = set()
            for caller in self.ir.functions.values():
                body = caller.children
                if len(body) < 2 or body[-1].kind != "return" or not body[-1].children: continue
                call = body[-1].children[0]
                if call.kind != "call": continue
                name, arguments = self.ir.call_parts(call)
                callee = self.ir.functions.get(name)
                own = {p.attrs["binding"] for p in caller.attrs["params"]}
                if (callee is not None and any(p.attrs.get("readonly") for p in callee.attrs["params"])
                        and all(a.kind == "name" and a.attrs.get("binding") in own for a in arguments)
                        and self.has_loop(callee.children) and not self.has_loop(body)
                        and any(s.kind == "if" and s.attrs["body"] and s.attrs["body"][-1].kind == "return" for s in body[:-1])):
                    found.add(callee.value)
            self._after_fast_path = found
        return fn.value in self._after_fast_path
    def atomic_body(self, fn, signature):
        """Native C11 body of a base:atomic operation on the cell's storage, else None."""
        if not fn.attrs.get("base_atomic"): return None
        match = _ATOMIC_OPERATION.search(fn.value)
        if match is None: return None
        params = {p.value: p for p in fn.attrs["params"]}
        target = params["target"]
        typed = params.get("value") or params.get("expected")
        value_type = self.ctype(typed.attrs["type"] if typed else fn.attrs["return"])
        by_pointer = target.attrs["mutable"] or target.attrs.get("readonly")
        storage = "&arg_target->f_value" if by_pointer else "&arg_target.f_value"
        # GCC/Clang __atomic builtins need no header, so a native freestanding
        # object can hold an atomic cell too (E721 checks every header).
        operation = match.group(1)
        # Only load may keep the const of a ref: the writing builtins refuse a pointer to const,
        # and the cell is never defined const, so writing through the cast is defined.
        cell = f"({'const ' if target.attrs.get('readonly') and operation == 'load' else ''}{value_type} *){storage}"
        def order(name):
            """Each Order member by name, so the C mapping never depends on declaration order."""
            invalid = _C_INVALID_ORDERS.get("failure" if name == "failure" else operation, frozenset())
            declaration = self.ir.records[params[name].attrs["type"].name]
            choices = []
            for tag, variant in enumerate(declaration.children, 1):
                if variant.value not in _C_MEMORY_ORDERS:
                    raise ValueError(f"base:atomic MemoryOrder.{variant.value} has no C11 memory order")
                memory_order = "__ATOMIC_SEQ_CST" if variant.value in invalid else _C_MEMORY_ORDERS[variant.value]
                if memory_order != "__ATOMIC_SEQ_CST": choices.append(f"arg_{name}.tag == {tag} ? {memory_order} : ")
            return f"({''.join(choices)}__ATOMIC_SEQ_CST)"
        # The generic builtins operate on object representations, including
        # floating NaN payloads. Avoid pointer punning through integer types.
        floating = (typed.attrs["type"] if typed else fn.attrs["return"]).name in {"f32", "f64"}
        if floating:
            if operation == "load":
                return f"{value_type} old; __atomic_load({cell}, &old, {order('order')}); return old;"
            if operation == "store":
                return f"__atomic_store({cell}, &arg_value, {order('order')});"
            if operation == "swap":
                return f"{value_type} old; __atomic_exchange({cell}, &arg_value, &old, {order('order')}); return old;"
        if operation == "load": return f"return __atomic_load_n({cell}, {order('order')});"
        if operation == "store": return f"__atomic_store_n({cell}, arg_value, {order('order')});"
        if operation == "swap": return f"return __atomic_exchange_n({cell}, arg_value, {order('order')});"
        if operation == "wrapping_add": return f"return __atomic_fetch_add({cell}, arg_value, {order('order')});"
        result = self.ctype(fn.attrs["return"])
        compare = "__atomic_compare_exchange" if floating else "__atomic_compare_exchange_n"
        desired = "&arg_desired" if floating else "arg_desired"
        return (f"{value_type} observed = arg_expected; "
                f"uni_u8 swapped = {compare}({cell}, &observed, {desired}, 0, "
                f"{order('success')}, {order('failure')}); "
                f"return ({result}){{.f_swapped=swapped, .f_observed=observed}};")
    # Ordinary Wasm has no shared memory. The worker backend also selects
    # builtins for its explicitly shared, atomics-enabled Clang build.
    atomic_guard = "#ifndef __wasm__"
    def lower_atomic(self, fn, body, atomic):
        """Select compiler atomic builtins for targets with shared cells."""
        # mark_unused_names may have annotated the signature line, so split the body itself.
        signature, _, plain = body.partition("\n")
        plain = plain.lstrip(chr(10))
        target = next(p for p in fn.attrs["params"] if p.value == "target")
        if target.attrs.get("readonly") and _ATOMIC_OPERATION.search(fn.value).group(1) != "load":
            # A writer takes the cell by ref, so its parameter is const; the cell itself never is.
            cell = self.ctype(target.attrs["type"])
            writable = re.sub(r"\barg_target\b", "uni_cell", plain)
            plain = f"{{ {cell} *uni_cell = ({cell} *)arg_target;\n{writable}\n}}"
        return f"{signature}\n{self.atomic_guard}\n{{ {atomic} }}\n#else\n{plain}\n#endif"
    def reaches_itself(self, fn):
        # GCC rejects always_inline on any call cycle, mutual recursion included.
        return self.cycle_member(fn.value)
    def function_shape(self, fn):
        """Project the node count and calls from the identity-checked linkage record."""
        return self.linkage_facts(fn)[1:3]
    def linkage_facts(self, fn):
        """What one walk of fn tells every linkage question, as a tuple:

        fn, its IR node count, the names its call nodes name, the program
        functions it calls (one per call node, in walk order), the program
        functions another node of it names (each once, in walk order), the
        functions it takes as values and whether it holds a loop. The signatures, the call graph and the
        single-call marks all read this one record. The nodes and their order
        are those of arena_provenance.walk; the entry holds its function node,
        so another node of the same name is walked again."""
        cache = self.__dict__.setdefault("_linkage_facts", {})
        entry = cache.get(fn.value)
        if entry is None or entry[0] is not fn:
            functions, contents = self.ir.functions, self._contents
            kept = None if contents is None else contents.kept("linkage", fn, functions)
            if kept is not None:
                entry = cache[fn.value] = fn, *kept
                return entry
            from crank_lang.frontend.frontend import expression_children
            call_parts = self.ir.call_parts
            count, called, callees, named, references, loops = 0, set(), [], {}, set(), False
            pending = [fn]
            while pending:
                node = pending.pop()
                count += 1
                kind, attrs = node.kind, node.attrs
                if kind == "call":
                    callee = call_parts(node)[0]
                    called.add(callee)
                    if callee in functions: callees.append(callee)
                else:
                    if kind == "function_ref": references.add(node.value)
                    elif kind == "while" or kind == "for": loops = True
                    value = node.value
                    if node is not fn and isinstance(value, str) and value in functions: named[value] = None
                pending.extend(reversed(expression_children(node)))
                body = attrs.get("body")
                if body: pending.extend(reversed(body))
                body = attrs.get("else")
                if body: pending.extend(reversed(body))
            entry = cache[fn.value] = (fn, count, frozenset(called), tuple(callees), tuple(named),
                                       frozenset(references), loops)
            if contents is not None: contents.keep("linkage", fn, entry[1:], functions)
        return entry
    def _cleanup_key(self):
        # Only the joined module store tracks immutable record declarations.
        key = getattr(self._contents, "cleanup_key", None)
        return key(self.ir.records) if key is not None else None

    def _linkage_cleanups(self):
        """The cleanup names needed for single-call linkage, never the source nodes."""
        from crank_lang.semantics.drop_calls import DropCalls
        graph = self._host_uses
        drops = graph.drops if graph is not None and graph.ir is self.ir else DropCalls(self.ir)
        if drops.plans is None or self.ir.imported: return drops.of_function
        key = self._cleanup_key()
        if key is None: return drops.of_function
        question, contents, functions = ("linkage cleanups", key), self._contents, self.ir.functions

        def names(fn):
            # A call to an intrinsic may destroy its argument. Its classification
            # depends on whether this program declares a function of that name.
            found = contents.kept(question, fn, functions)
            if found is None:
                found = tuple(drops.of_function(fn))
                contents.keep(question, fn, found, functions)
            return found
        return names

    def single_call_functions(self):
        # Functions with exactly one call site in the IR, not calling
        # themselves and not kept out of line as growth paths. One unit
        # inlines them through Clang's single-use static bonus; split units
        # mark them UNI_SINGLE_CALL to keep that inlining under ThinLTO.
        # Only call sites in functions the program can reach count: a library
        # export no one calls (core.format_digits.decimal_i64) is dead in one
        # unit, so its call does not cost the callee the single-use bonus there,
        # and must not cost it the UNI_SINGLE_CALL mark here.
        if "_single_call" not in self.__dict__:
            functions, cleanups = self.ir.functions, self._linkage_cleanups()
            calls, referenced_values, destroying = {}, set(), set()
            for caller in functions.values():
                # Destroying a value runs its Cleanup body, so what that body calls is reachable.
                # One function may destroy at many places, so a Cleanup body never counts as called once.
                bodies = cleanups(caller)
                destroying.update(bodies)
                facts = self.linkage_facts(caller)
                # Keep the existing tuple, including repeated call sites, unless
                # this function has implicit cleanup edges to prepend.
                calls[caller.value] = tuple(bodies) + facts[3] if bodies else facts[3]
                referenced_values.update(facts[4])
            roots = ({fn.value for fn in self.ir.tests} | self.native_shared_functions | referenced_values | ({"main"} & functions.keys()))
            # A count entry also marks a function as reached. Roots start
            # scheduled, but have no call site until we see one.
            counts, pending, recursive = dict.fromkeys(roots, 0), list(roots), set()
            while pending:
                caller = pending.pop()
                for callee in calls.get(caller, ()):
                    count = counts.get(callee)
                    if count is None:
                        pending.append(callee)
                        counts[callee] = 1
                    else:
                        counts[callee] = count + 1
                        if callee == caller: recursive.add(callee)
            # Forced inlining of a large single-call body grows its caller
            # past what Clang's own single-use bonus would accept: word-count's
            # core.text validate (129 IR nodes) cost 1.6M instructions when
            # marked, while fmt-ints' decimal_u64 (84 nodes) saved 3.4M.
            self._single_call = {name for name, count in counts.items()
                                 if count == 1 and name not in recursive and name not in destroying
                                 and not self.grows_storage(functions[name])
                                 and self.function_shape(functions[name])[0] <= SINGLE_CALL_INLINE_NODES}
        return self._single_call
    def grows_storage(self, fn):
        # A function that calls buffer.grow is a growth slow path (map insert,
        # rehash). Inlined, it swells every caller past Clang's inline budget,
        # so the caller's hit path (core.map increment) keeps a full frame
        # and out-of-line hash and compare calls. Growth is amortized, so the
        # extra call costs little.
        cache = self.__dict__.setdefault("_grows_storage", {})
        if fn.value not in cache:
            called, functions = self.linkage_facts(fn)[2], self.ir.functions
            # interface_facts.calls_growth() with every walk it would make already done.
            cache[fn.value] = "buffer.grow" in called or (
                ("buffer.push" in called or "buffer.append" in called)
                and any("buffer.grow" in self.linkage_facts(functions[name])[2] for name in called if name in functions))
        return cache[fn.value]
    RECURSION_LEAF_NODES = 96
    def recursion_leaf(self, fn):
        """A fallible leaf that only functions in a call cycle call, with a mid-sized body.

        Clang leaves such a callee out of line in a recursive descent parser, so
        each json string and literal paid a call, a frame and a reload of the
        caller's registers: 3% of json's cycles (ThinLTO, aligned jumps). A
        leaf may call loop-free functions that call nothing (byte tests)."""
        if fn.attrs["return"].name != "error": return False
        callers = self.function_callers().get(fn.value)
        if not callers or not all(self.cycle_member(name) for name in callers): return False
        count, called = self.function_shape(fn)
        functions = self.ir.functions
        return count <= self.RECURSION_LEAF_NODES and not any(
            name in functions and not self.loop_free_leaf(name) for name in called)
    def loop_free_leaf(self, name):
        """Whether the program function `name` has no loop and calls no program function."""
        cache = self.__dict__.setdefault("_loop_free_leaf", {})
        if name not in cache:
            functions = self.ir.functions
            facts = self.linkage_facts(functions[name])
            cache[name] = not facts[6] and not any(callee in functions for callee in facts[2])
        return cache[name]
    def call_graph(self):
        """(callee -> callers, caller -> callees) over the program functions, one walk each."""
        if "_call_graph" not in self.__dict__:
            reuse = getattr(getattr(self, "_contents", None), "call_graph", None)
            sites = ((fn.value, self.linkage_facts(fn)[3]) for fn in self.ir.functions.values())
            self._call_graph = reuse(self, sites) if reuse else self._index_calls(sites)
        return self._call_graph

    @staticmethod
    def _index_calls(rows):
        # Keep first-encounter order in both maps. Index each edge once
        # and leave the full list of call sites in the linkage facts.
        callers, callees = {}, {}
        for caller, sites in rows:
            if not sites: continue
            targets = callees[caller] = set()
            for callee in sites:
                if callee in targets: continue
                targets.add(callee)
                if callee in callers: callers[callee].add(caller)
                else: callers[callee] = {caller}
        return callers, callees

    def function_callers(self):
        """Callee name -> names of the functions whose bodies call it."""
        return self.call_graph()[0]
    @cached_property
    def mutual_recursion(self):
        """Share one component walk across linkage and stack-size queries."""
        from crank_lang.semantics.arena_provenance import scc_order

        # Direct recursion is handled in cycle_member. Strip edges to self
        # and repeatedly remove leaves before sorting and walking components.
        # Removing a leaf cannot break a cycle, and can expose another leaf.
        callers, callees = self.call_graph()
        candidates = callers.keys() & callees.keys()
        graph = {}
        leaves = []
        for name, children in callees.items():
            if name not in candidates: continue
            remaining = candidates.intersection(children)  # kept children can be immutable
            remaining.discard(name)
            graph[name] = remaining
            if not remaining: leaves.append(name)
        while leaves:
            leaf = leaves.pop()
            del graph[leaf]
            for parent in callers[leaf]:
                targets = graph.get(parent)
                if targets:
                    targets.remove(leaf)
                    if not targets: leaves.append(parent)
        if not graph: return frozenset()
        return frozenset(name for group in scc_order(graph, graph) if len(group) > 1 for name in group)

    def cycle_member(self, name):
        """Whether a nonempty call path returns to name."""
        callers, callees = self.call_graph()
        if name not in callers or name not in callees: return False
        return name in callees[name] or name in self.mutual_recursion
    SMALL_LEAF_NODES = 32
    def small_fallible_leaf(self, fn):
        """A fallible function calling no program function, with a small body."""
        if fn.attrs["return"].name != "error": return False
        contents = self._contents
        if contents is None: return self._scan_small_leaf(fn)
        kept = contents.kept("small fallible leaf", fn, self.ir.functions)
        if kept is not None: return kept[0]
        answer = self._scan_small_leaf(fn)
        contents.keep("small fallible leaf", fn, (answer,), self.ir.functions)
        return answer
    def _scan_small_leaf(self, fn):
        count, pending = 0, list(fn.children)
        while pending:
            node = pending.pop()
            if not hasattr(node, "kind"): continue
            count += 1
            if count > self.SMALL_LEAF_NODES: return False
            if node.kind == "call" and self.ir.call_parts(node)[0] in self.ir.functions: return False
            pending.extend(node.children)
            for value in node.attrs.values():
                if isinstance(value, (list, tuple)): pending.extend(value)
                elif hasattr(value, "kind") and hasattr(value, "children"): pending.append(value)
        return True
    def carries_data(self, ty):
        """Whether ty is an E!T whose E carries data."""
        return self.layouts.result_carries_data(ty)
    def result_macro(self, ty, action):
        """The macro for a result that an internal function returns by the convention of its kind:
        E for a code alone, C for a small value beside it, D for data or a value (c_error_data.py)."""
        return f"UNI_{'D' if self.carries_data(ty) else 'E' if ty.elem == VOID else 'C'}{action}"
    def internal_call(self, name, call):
        if name not in self.typed_void_results and name not in self.typed_word_results: return call
        ty = self.ir.functions[name].attrs["return"]
        held = word_type(self.ir.records, ty.size) if self.carries_data(ty) else Ty('u8') if ty.elem == VOID else ty.elem
        return f"{self.result_macro(ty, 'UNPACK')}({self.ctype(ty)}, {self.ctype(held)}, {call})"
    def mark_failure_path(self):
        """Start the block that returns an error; see UNI_FAILURE_PATH."""
        self.line("UNI_NATIVE_FAILURE_PATH();" if self.return_type.elem == VOID else "UNI_FAILURE_PATH();")

    def returned(self, value):
        if not self.internal_result: return value
        return f"{self.result_macro(self.return_type, 'PACK')}({self.ctype(self.return_type)}, {value})"
    def leave_function(self, result):
        """Return result, inside a joined arm through the arm's one exit."""
        if self.joined_exit is None:
            self.line(f"return {self.returned(result) if result else result};")
        else:
            self.line(f"UNI_LEAVE({self.joined_exit}, {self.returned(result)});")
    def joined_arm(self, body):
        """The `if` before a function's last return whose exits are joined, or None.

        Clang saves registers only where they are needed when one block ends that
        region. Error returns inside the arm go straight to the function's end, as
        does the path around the arm, so that path would save registers as well.
        """
        if len(body) < 2 or not self.internal_result: return None
        arm, last = body[-2:]
        if arm.kind != "if" or arm.attrs.get("match_scope") or arm.attrs["else"] or last.kind != "return": return None
        if last.children and last.children[0].kind not in {"name", "literal"}: return None
        if arm.attrs["body"][-1:] and arm.attrs["body"][-1].kind in {"return", "break", "continue"}: return None
        from crank_lang.semantics.arena_provenance import walk
        calls = any(n.kind == "prefix" and n.value == "try" and n.children[0].kind == "call"
                    and self.ir.call_parts(n.children[0])[0] in self.ir.functions
                    for statement in arm.attrs["body"] for n in walk(statement))
        return (arm, last) if calls else None
    def below(self, index, bound):
        """Loop condition; a zero-length array loop never runs, and i<0 on
        an unsigned index draws -Wtype-limits."""
        return f"{index}!={bound}" if str(bound) in ("0", "0ULL") else f"{index}<{bound}"
    def length(self, value, ty): return str(ty.size) + "ULL" if ty.name == "array" else f"({value}).len"
    def byte_storage(self, node):
        """Raw byte arrays never undergo typed struct lvalue conversion."""
        if node.kind == "deref" and self.ty(node).name == "array" and self.ty(node).elem == Ty("u8"):
            return f"((const unsigned char *){self.expr(node.children[0])})"
        if node.kind == "name":
            return getattr(self, "raw_arrays", {}).get(node.attrs.get("binding"))
        return None

    def raw_array_lvalue(self, node, pointer):
        # Used only as the operand of address capture for the existing mutable
        # array ABI. Reads/indexing/assignment take char/memcpy paths instead.
        return f"(*(({self.ctype(self.ty(node))} *){pointer}))"

    def base_place(self, n):
        raw_deref = n.kind == "deref" and self.ty(n).name == "array" and self.ty(n).elem == Ty("u8")
        raw_name = n.kind == "name" and n.attrs.get("binding") in getattr(self,"raw_arrays",{})
        if raw_deref or raw_name: return self.expr(n)
        if n.kind in {"name", "member", "index", "deref", "static_table"}:
            return self.place(n)
        return self.expr(n)
    def element_alias(self, binding, ty):
        """An immutable plain record bound straight from an element of a shared slice parameter."""
        init = binding.children[0]
        if (binding.attrs.get("mutable") or ty.name not in self.ir.records or owns(ty, self.ir.records)
                or binding.attrs.get("arena_backing_storage") or binding.attrs["binding"] in getattr(self, "address_taken", ())
                or init.kind != "index" or init.attrs.get("resolved") != ty):
            return False
        source = init.children[0]
        return source.kind == "name" and source.attrs.get("binding") in getattr(self, "shared_slices", ())
    def capture_place(self, value, ty, prefix, *, readonly=False):
        pointer = self.fresh(prefix)
        self.line(f"{'const ' if readonly else ''}{self.ctype(ty)} *{pointer} = &({value});")
        return f"(*{pointer})"
    def index_value(self, index):
        """Emit an index; `x - c` with a literal c folds into the bounds check.

        Proof rule: for usize x and a literal 0 <= c < 2**63, x - c either is
        exact or, when x < c, wraps to at least 2**64 - c >= 2**63. Every
        length stays below 2**63 (backend_access), so the wrapped index fails
        uni_index exactly where the checked subtraction would have trapped,
        with nothing observable between the two. Only a build whose traps
        report no code may do so: the subtraction's fault is R002, the
        index's R004.
        """
        if (not self.trap_reports and index.kind == "binary" and index.value == "-" and self.ty(index) == Ty("usize")
                and index.children[1].kind == "literal" and type(index.children[1].value) is int
                and 0 <= index.children[1].value < 1 << 63 and id(index) not in self.call_count_sums):
            left = self.expr(index.children[0])
            return self.temporary(Ty("usize"), f"((uni_u64){left} - {index.children[1].value}ULL)")
        return self.expr(index)
    def place(self, n):
        if n.kind == "deref":
            if n.attrs.get("mut_through"):
                return f"(*({self.ctype(self.ty(n))} *){self.expr(n.children[0])})"
            return f"(*{self.expr(n.children[0])})"
        if n.kind == "static_table":
            # Read-only data: callers only read through this place.
            return self.table_name(n.attrs["static_table"])
        if n.kind == "name":
            raw = self.byte_storage(n)
            if raw is not None: return self.raw_array_lvalue(n, raw)
            if n.value == "context": return f"(*{self.caps[-1][1]})"
            return self.env[n.value]
        if n.kind == "member": return f"({self.base_place(n.children[0])}).f_{n.value}"
        if n.kind == "enum_borrow":
            source = self.place(n.children[0])
            tag = n.attrs["tag"]
            if "layouts" in n.attrs:
                places = self.variant_places(n, source)
                chosen = f"&{places[-1][1]}"
                for test, place in reversed(places[:-1]): chosen = f"{test} ? &{place} : {chosen}"
                return places[0][1] if len(places) == 1 else f"(*({chosen}))"
            self.payload_check(source, self.ty(n.children[0]), n.attrs.get("tags", (tag,)))
            return f"({source}).payload.v_{tag}"
        if n.kind == "index":
            base, index = n.children
            raw = self.byte_storage(base)
            fixed = self.ty(base).name == "array" and self.proven_array_index(index, self.ty(base).size)
            if raw is not None:
                idx = self.index_value(index)
                if fixed:
                    return f"{raw}[(uni_u64){idx}]"
                checked = self.temporary(Ty("usize"), f"uni_index((uni_i64){idx}, {self.length(raw, self.ty(base))}{self.site_argument()})")
                if self.audit_ir:
                    self.index_sites[checked] = n
                self.note_kept_check(n, base, index)
                return f"{raw}[{checked}]"
            value = self.base_place(base)
            if fixed or (self.no_trap and self.proven_slice_offset(base, index)):
                # Evaluate the complete bounded expression, including any calls inside a mask.
                return f"({value}).data[(uni_u64){self.expr(index)}]"
            if index.kind == "binary" and self.proven_element_index(base, index):
                # `i + k < len` holds, so the addition cannot overflow either;
                # for `i - c` a floor `i >= c` rules out the wrap.
                name, offset = index.children
                return f"({value}).data[(uni_u64){self.expr(name)} {index.value} {offset.value}ULL]"
            idx = self.index_value(index) if id(n) not in self.repeated_indexes else self.expr(index)
            if n.attrs.get("proof") == "slab-brand":
                # The brand proof gives id < len (SPEC "Proven check elision").
                return f"({value}).data[(uni_u64){idx}]"
            if id(n) in self.repeated_indexes:
                return f"({value}).data[(uni_u64)(uni_i64){idx}]"
            if self.proven_element_index(base, index):
                # A dominating guard gives index < len (see native_bounds).
                return f"({value}).data[(uni_u64){idx}]"
            checked = self.temporary(Ty("usize"), f"uni_index((uni_i64){idx}, {self.length(value, self.ty(base))}{self.site_argument()})")
            self.note_checked_read(n, base, index)
            if self.audit_ir:
                self.index_sites[checked] = n
            self.note_kept_check(n, base, index)
            return f"({value}).data[{checked}]"
        if n.kind == "cast" and n.attrs.get("raw_mutable"):
            # c.mut_slice_from: a local descriptor; writes go through .data to C memory.
            return self.temporary(n.attrs["type"], self.expr(n))
        self.fail(n, "Expression does not denote mutable storage")
    def address_word(self, ty, value):
        """An address as the type's value: a uni_u64 word, or a C pointer where pointers are kept."""
        return f"({self.ctype(ty)})({value})" if ty.name in RAW_POINTER_TYPES else f"(uni_u64)({value})"
    def raw_pointer(self, n, ty):
        """Lower the base:ptr shapes the checker marks to real memory access.

        The checker's address-word lowering only traps at null; here a pointer
        from ptr.of is a real C address carried in a uni_u64 word, so reads and
        writes are byte copies through it (docs/design/unsafe-model-design.md section 10).
        Returns None for marked nodes that keep their ordinary lowering.
        """
        attrs = n.attrs
        word = "__UINTPTR_TYPE__"
        if "raw_source" in attrs:
            place = n.children[0]
            if attrs["raw_aggregate"]:
                raw = self.byte_storage(place)
                start = raw if raw is not None else f"({self.base_place(place)}).data"
            else:
                start = f"&({self.place(place)})"
            return self.temporary(ty, self.address_word(ty, f"({word})({start})"))
        if "raw_read" in attrs:
            address = self.expr(n.children[0].children[1])
            self.line(f"if (!{address}) {self.trap('R030', 'Access through a pointer with no allocation')};")
            value_type = Ty("bool") if n.kind == "binary" else ty
            value = self.temporary(value_type, f"({self.ctype(value_type)})0", track=False)
            self.line(f"__builtin_memcpy(&{value}, (const void *)({word}){address}, sizeof {value});")
            return self.temporary(BOOL, value) if value_type == BOOL and self.c_bools else value
        if "raw_write" in attrs:
            evaluated, checked = n.children[1].children
            value_node = evaluated.children[0]
            if "raw_value" in value_node.attrs: value_node = value_node.children[0]
            # Strict left to right: the pointer, then the value, then the check.
            address_node = checked.children[0].children[1]
            address = self.temporary(self.ty(address_node), self.expr(address_node), track=False)
            value = self.temporary(self.ty(value_node), self.expr(value_node), track=False)
            self.line(f"if (!{address}) {self.trap('R030', 'Access through a pointer with no allocation')};")
            self.line(f"__builtin_memcpy((void *)({word}){address}, &{value}, sizeof {value});")
            return "0"
        if attrs.get("raw_offset"):
            address_node, moved = n.children[0].children
            count = self.expr(moved.children[1].children[1].children[0])
            address = self.expr(address_node)
            self.line(f"if (!{address} && {count}) {self.trap('R031', 'Pointer offset is outside its allocation')};")
            return self.temporary(ty, self.address_word(ty, f"(uni_i64){address} + (uni_i64){count} * {attrs['raw_offset']}"))
        return None
    def readonly_address(self, node, target):
        source = self.ty(node)
        synthetic_length = (node.kind == "member" and node.value == "len"
                            and node.children[0].attrs["resolved"].name in {"array", "buffer", "slice", "str"})
        if source == target and not synthetic_length and node.kind in {"name", "member", "index", "enum_borrow", "deref"}:
            raw = self.byte_storage(node)
            if raw is not None: return f"((const {self.ctype(target)} *){raw})"
            pointer = self.fresh("readonly")
            self.line(f"const {self.ctype(target)} *{pointer} = &({self.place(node)});")
            return pointer
        if owns(source, self.ir.records) or owns(target, self.ir.records):
            self.fail(node, "Readonly owner arguments require stable storage")
        value = self.borrow(node) if target.name == "slice" else self.adapt(self.expr(node), source, target)
        snapshot = self.temporary(target, f"({self.ctype(target)}){{0}}", track=False)
        if target.name in CTYPES:
            self.line(f"{snapshot} = {value};")
        else:
            self.line(f"memcpy(&{snapshot}, &({value}), sizeof({self.ctype(target)}));")
        return f"(&{snapshot})"

    def adapt(self, value, source, target):
        if source == target: return value
        if target.name == "error" and source != target:
            payload = self.adapt(value, source, target.elem)
            return f"({self.ctype(target)}){{.failed=0, .value={payload}}}"
        if source.name == target.name == "array" and source.size == target.size:
            result = self.temporary(target, f"({self.ctype(target)}){{0}}", track=False)
            index = self.fresh("adapt")
            self.line(f"for (uni_u64 {index}=0; {self.below(index, target.size)}; ++{index}) {{")
            self.indent += 1
            item = self.adapt(f"({value}).data[{index}]", source.elem, target.elem)
            self.line(f"{result}.data[{index}] = {item};")
            self.indent -= 1; self.line("}")
            return result
        if target.name == "slice" and source.name in {"array", "slice", "buffer"}:
            return f"({self.ctype(target)}){{({value}).data, {self.length(value, source)}}}"
        return value
    def static_table_definitions(self):
        """Module constant arrays as static const storage, one per table, by C name."""
        with_tables = self._survey.with_tables
        roots = [*with_tables(self.ir.functions.values()), *with_tables(self.ir.tests)]
        tables = {}
        for table in static_tables(roots):
            name = self.table_name(table)
            if table.key is not None:
                tables[name] = f"static const {self.ctype(table.ty)} {name} = {self.static_value(table.values, table.ty)};"
                continue
            elem = table.ty.elem
            items = ", ".join(str(int(v)) if elem == BOOL else self.numeric_literal(v, elem) for v in table.values)
            tables[name] = f"static const {self.ctype(table.ty)} {name} = {{.data={{{items}}}}};"
        return tables
    def static_value(self, value, ty):
        """A folded constant (constant_values.py) as a C static initialiser."""
        if ty.name == "array": return "{.data={" + ", ".join(self.static_value(v, ty.elem) for v in value) + "}}"
        if ty.name in {"str", "slice"}:
            return self.text(value).removeprefix("(uni_str)") if ty.name == "str" else "{(uni_u8 *)" + self.text(value).removeprefix("(uni_str){")
        if ty == BOOL: return str(int(value))
        if ty.name not in self.ir.records: return self.numeric_literal(value, ty)
        record = self.ir.records[ty.name]
        if record.kind == "type":
            return "{" + ", ".join(f".f_{f.value}={self.static_value(v, f.attrs['type'])}" for f, v in zip(record.children, value)) + "}"
        tag, payload = value
        niche = niche_tag(record)
        if niche: return f"{{.payload.v_{niche}={NICHE_EMPTY}u}}"  # an Id is never a constant
        held = "" if payload is None else f", .payload.v_{tag}={self.static_value(payload, record.children[tag - 1].attrs['type'])}"
        return f"{{.tag={tag}{held}}}"
    def numeric_literal(self,value,ty):
        if ty.name.startswith("f"): text=repr(float(value))
        elif value == -(1<<63): text="(-9223372036854775807LL - 1LL)"
        else: text=str(value)+("ULL" if ty.name.startswith("u") else "LL")
        return f"({self.ctype(ty)})({text})"
    def borrow(self, node):
        source = self.ty(node)
        raw = self.byte_storage(node)
        if raw is not None:
            target = Ty("slice", source.elem)
            # Slice descriptors share one ABI. Read-only authority is enforced by
            # the checker; the byte pointer itself has no const-qualified ABI.
            return self.temporary(target, f"({self.ctype(target)}){{(uni_u8 *){raw}, {source.size}ULL}}")
        if source.name == "slice":
            return self.expr(node)
        if source.name == "str":
            # Same pointer/length descriptor; the string bytes are not copied.
            target = Ty("slice", Ty("u8"))
            text = self.temporary(source, self.expr(node))
            return self.temporary(target, f"({self.ctype(target)}){{(uni_u8 *){text}.data, {text}.len}}")
        storage = self.base_place(node)
        target = Ty("slice", source.elem)
        if source.name == "array":
            # A const ref record makes its inline array const-qualified in C.
            # Slice write authority remains checked by the language frontend;
            # the shared descriptor ABI stores an unqualified element pointer.
            return self.temporary(target, f"({self.ctype(target)}){{({self.ctype(source.elem)} *)({storage}).data, {self.length(storage, source)}}}")
        return self.temporary(target, self.adapt(storage, source, target))

    def sequence(self, steps, operands, construct=None, invoke=None, *, exit_site=None):
        """Render ordered, target-neutral recipes; retain original transfer sources."""
        originals, values = {}, {}
        result, snapshot = None, None
        checkpoint = unset = None
        def emit(steps):
            nonlocal result, snapshot, checkpoint, unset
            for step in steps:
                k, i = step.kind, step.index
                # Kinds are distinct enum members, so the order of these tests only
                # sets how many run: the two most frequent kinds come first.
                if k is StepKind.EVALUATE:
                    extra = self.operand_extra_facts(operands[i])
                    if extra:
                        outer = self.proven
                        self.proven = outer | extra
                        try: originals[i] = values[i] = self.expr(operands[i])
                        finally: self.proven = outer
                    else:
                        originals[i] = values[i] = self.expr(operands[i])
                elif k is StepKind.ADAPT:
                    values[i] = self.adapt(values[i], step.source_type, step.target_type)
                elif k is StepKind.MARK_TEMPORARIES:
                    checkpoint = (self.scopes.current, self.scopes.current.mark())
                elif k is StepKind.RELEASE_TEMPORARIES:
                    self.release_temporaries(*checkpoint)
                elif k is StepKind.READONLY_BORROW:
                    originals[i] = values[i] = self.readonly_address(operands[i], step.target_type)
                elif k is StepKind.BORROW:
                    originals[i] = values[i] = self.borrow(operands[i])
                elif k is StepKind.MUTABLE_PLACE:
                    # A mutable subslice is a fresh descriptor over the base's storage.
                    subslice = operands[i].kind == "slice" and step.target_type.name == "slice"
                    originals[i] = values[i] = self.expr(operands[i]) if subslice else self.place(operands[i])
                elif k is StepKind.CAPTURE_ADDRESS:
                    ptr = self.fresh("ptr")
                    self.line(f"{self.ctype(step.target_type)} *{ptr} = &({values[i]});")
                    values[i] = ptr
                elif k is StepKind.CAPTURE_VALUE or k is StepKind.STAGE_OWNER:
                    values[i] = self.temporary(step.target_type, values[i])
                elif k is StepKind.CLEAR_SOURCE:
                    self.clear(originals[i], step.source_type)
                elif k is StepKind.HANDOFF_OWNER:
                    pending = values[i]
                    values[i] = self.temporary(step.target_type, pending, track=False)
                    self.clear(pending, step.source_type)
                elif k is StepKind.INVOKE:
                    result = invoke([values[i] for i in range(len(operands))])
                elif k is StepKind.CAPTURE_RESULT:
                    result = construct([values[i] for i in range(len(operands))])
                elif k is StepKind.SNAPSHOT:
                    snapshot = self.temporary(step.target_type, f"*{values[i]}")
                elif k is StepKind.COMBINE:
                    values[i] = self.arithmetic(step.operator, snapshot, values[i], step.target_type, operands[0])
                elif k is StepKind.STORE:
                    self.line(f"*{values[0]} = {values[i]};")
                elif k is StepKind.CAPTURE_RETURN:
                    result = self.temporary(step.target_type, values[i], track=False)
                elif k is StepKind.EMPTY_RETURN:
                    result = self.temporary(step.target_type, f"({self.ctype(step.target_type)}){{0}}", track=False) if step.target_type.name == "error" else ""
                elif k is StepKind.CLEANUP_ALL:
                    self.cleanup(0, site=exit_site, edge="return")
                elif k is StepKind.RETURN:
                    self.leave_function(result)
                elif k is StepKind.INITIALIZE_RESULT:
                    initial = f"{values[i]}.value" if step.operator == "catch" else values[i]
                    result = "0" if step.target_type == VOID else self.temporary(step.target_type, initial)
                    if step.operator == "catch" and self.destruction.calls_drop(step.target_type):
                        # On the failed branch it holds nothing until the fallback succeeds.
                        unset = self.scopes.snapshot()
                        self.scopes.forget(result)
                elif k is StepKind.BRANCH:
                    condition = {Gate.TRUE: values[i], Gate.FALSE: f"!{values[i]}", Gate.FAILED: f"{values[i]}.failed"}[step.gate]
                    self.line(f"if ({condition}) {{"); self.indent += 1
                    emit(step.body)
                    self.indent -= 1; self.line("}")
                    if unset is not None: self.scopes.restore(unset)
                elif k is StepKind.ENTER_SCOPE:
                    self.scopes.push()
                elif k is StepKind.SET_RESULT:
                    if step.target_type != VOID: self.line(f"{result} = {self.adapt(values[i], self.ty(operands[i]), step.target_type)};")
                elif k is StepKind.CLEANUP_BRANCH:
                    self.cleanup(len(self.scopes)-1); self.scopes.pop()
                else:
                    raise ValueError(f"Unsupported sequencing step: {k}")
        try: emit(steps)
        finally: emit = None  # its own closure cell would keep the program until a full collection
        return result, values
    def eager(self, operands):
        steps = plan_eager(self.ty(n) for n in operands)
        if self.audit_ir:
            from crank_lang.ir import sequence_verify
            sequence_verify.eager(self.bounds_audit_function, operands, steps)
        _, values = self.sequence(steps, operands)
        return [values[i] for i in range(len(operands))]
    def included_code(self, n, code):
        """The code that an error keeps or takes in the including enum of a try or fail."""
        runs = n.attrs.get("error_runs", ((1, 0),))
        added = f"{runs[0][1] % 2 ** 32}u"
        for first, offset in runs[1:]: added = f"({code} >= {first}u ? {offset % 2 ** 32}u : {added})"
        mapped = code + (f" + {added}" if added != "0u" else "")
        if self.task_file_cancel_experiment:
            stop = self.env.get(("@read_stop", id(n)))
            if stop: return f"({stop} ? {stop} : {mapped})"
        return mapped
    def filled_array(self, n, ty, *, destination=None):
        """A large { repeat value }: the value once, then a loop, which Clang makes a memset where it can."""
        value = self.adapt(self.expr(n.children[0]), self.ty(n.children[0]), ty.elem)
        name, index = destination or self.fresh(), self.fresh("fill")
        self.line(f"{self.ctype(ty)} {name};")
        self.line(f"for (uni_u64 {index} = 0; {index} < {ty.size}ULL; ++{index}) {name}.data[{index}] = {value};")
        return name
    def written_numbers(self, n, ty):
        """The C initialiser of a large array written out as numbers, which needs no variable for each, or None."""
        if len(n.children) <= WRITTEN_OUT_LIMIT or ty.elem.name not in NUMBERS: return None
        values = [c.value if c.kind == "literal" else -c.children[0].value
                  if c.kind == "prefix" and c.value == "-" and c.children[0].kind == "literal" else None for c in n.children]
        if None in values or any(self.ty(c) != ty.elem for c in n.children): return None
        return ", ".join(self.numeric_literal(value, ty.elem) for value in values)
    def constructor(self, operands, ty, build):
        steps = plan_constructor((self.ty(n) for n in operands), ty)
        return self.sequence(steps, operands,
                             construct=lambda values: self.temporary(ty, build(values)))[0]

    @staticmethod
    def native_block_address(value, start):
        return f"&{value}.f_lanes.data[{start}]" if start else f"&{value}.f_lanes"

    def native_vector_inputs(self, ctype, *inputs, start=0, select_lanes=None):
        # Keep the aggregate ABI. Never alias lane storage through a vector pointer.
        self._native_vectors_emitted = True
        vector = self.fresh("vector")
        # Clang's per-lane conditional operator requires an extended vector.
        layout = f"ext_vector_type({select_lanes})" if select_lanes else "vector_size(16)"
        self.line(f"typedef {ctype} {vector} __attribute__(({layout}));")
        values = [self.fresh(label) for label in ("left", "right")[:len(inputs)]]
        self.line(f"{vector} {', '.join(values)};")
        for value, source in zip(values, inputs, strict=True):
            self.line(f"__builtin_memcpy(&{value}, {self.native_block_address(source, start)}, sizeof {value});")
        return values

    def native_float_extreme(self, name, lane, x, y):
        # Resolve opposite zeros by sign and quiet every unordered result.
        bits, ordered = self.fresh("bits"), self.fresh("ordered")
        compare, sign = ("<", "<") if name == "min" else (">", ">=")
        # Materialize a quiet NaN without adding compiler-specific builtins.
        width, pattern = (32, "0x7fc00000u") if lane.name == "f32" else (64, "0x7ff8000000000000ULL")
        nan = self.fresh("nan")
        self.line(f"{self.ctype(lane)} {nan};")
        self.line(f"__builtin_memcpy(&{nan}, &(uni_u{width}){{{pattern}}}, sizeof {nan});")
        self.line(f"__typeof__({x} == {y}) {bits};")
        self.line(f"__builtin_memcpy(&{bits}, &{x}, sizeof {bits});")
        take_left = f"({x} {compare} {y}) | (({x} == {y}) & ({bits} {sign} 0))"
        self.line(f"__typeof__({x}) {ordered} = ({take_left}) ? {x} : {y};")
        self.line(f'{x} = (({x} != {x}) | ({y} != {y})) ? {nan} : {ordered};')

    def native_simd_body(self, fn):
        """Specialize bundled lane operations, keeping the scalar body for Wasm."""
        if not fn.attrs.get("core_module") or not fn.attrs.get("specialization_identity"):
            return False
        match = re.fullmatch(r"m[0-9]+__([a-z_]+)__ct_[0-9]+", fn.value)
        if not match:
            return False
        from crank_lang.frontend.frontend import core_module_path
        name = match[1]
        comparison = {"equal": "==", "less": "<", "less_equal": "<="}.get(name)
        arithmetic = {"add": "+", "sub": "-", "mul": "*", "div": "/"}.get(name)
        pair_op = {"reduce_add": "+", "reduce_mul": "*"}.get(name)
        reduce_extreme = name in {"reduce_min", "reduce_max"}
        unary = pair_op or reduce_extreme or name in {"abs", "square_root"}
        mask_select = name == "select"
        saturating = {"saturating_add": "__builtin_elementwise_add_sat",
                      "saturating_sub": "__builtin_elementwise_sub_sat"}.get(name)
        if saturating or name in {"wrapping_sub", "wrapping_mul"}:
            module = "simd_int"
        elif not self._native_simd:
            return False
        elif comparison or mask_select:
            module = "simd_mask"
        elif arithmetic or unary or name in {"select_less", "min", "max"}:
            module = "simd_float"
        else:
            return False
        if core_module_path(fn.token) != module:
            return False
        params, result = fn.attrs["params"], fn.attrs["return"]
        if (len(params) != (3 if mask_select else 1 if unary else 2)
                or fn.attrs.get("using") or fn.value in self.external_functions
                or any(p.attrs["mutable"] or p.attrs.get("readonly") for p in params)):
            return False
        vector = params[-1].attrs["type"]
        if not unary and params[-2].attrs["type"] != vector:
            return False
        record = self.ir.records.get(vector.name)
        shape = record.attrs.get("simd_shape") if record else None
        if not shape:
            return False
        if pair_op or reduce_extreme:
            # Keep the original scalar tree for wide reductions and two f64 lanes.
            # Returning the result of a single block would discard the upper lanes.
            if shape.elem.name != "f32" or shape.size != 4 or result != shape.elem:
                return False
        elif not comparison and result != vector:
            return False
        floating = shape.elem.name in {"f32", "f64"}
        if floating:
            if module == "simd_int":
                return False
        elif shape.elem.name not in INTEGER_TYPES or module == "simd_float":
            return False
        if name == "equal" and shape.elem.name in {"u8", "i8"}:
            from crank_lang.backends.c.simd_count import byte_equality
            if not byte_equality(fn, self.ir, vector, shape):
                return False
        inputs = [self.env[p.value] for p in params]
        self.line("#if defined(__clang__) && !defined(__wasm__)")
        if saturating or name == "square_root":
            builtin = saturating or "__builtin_elementwise_sqrt"
            self.line(f"#if __has_builtin({builtin})")
            self.line("#define UNI_USE_VECTOR_BUILTIN 1")
            self.line("#endif")
            self.line("#endif")
            self.line("#ifdef UNI_USE_VECTOR_BUILTIN")
            self.line("#undef UNI_USE_VECTOR_BUILTIN")
        self.line("{")
        if pair_op:
            # Match the scalar tree exactly. Keep the final operation separate
            # so rounding occurs after each of the two adjacent pairs.
            x, = self.native_vector_inputs(self.ctype(shape.elem), *inputs)
            pairs = self.fresh("pairs")
            even = f"__builtin_shufflevector({x}, {x}, 0, 2)"
            odd = f"__builtin_shufflevector({x}, {x}, 1, 3)"
            self.line(f"__typeof__({even}) {pairs} = {even} {pair_op} {odd};")
            self.line(f"return {pairs}[0] {pair_op} {pairs}[1];")
        elif reduce_extreme:
            # NaN propagation and signed-zero order are independent of grouping.
            x, = self.native_vector_inputs(self.ctype(shape.elem), *inputs, select_lanes=shape.size)
            y = self.fresh("right")
            self.line(f"__typeof__({x}) {y} = __builtin_shufflevector({x}, {x}, 1, 0, 3, 2);")
            extreme = name.removeprefix("reduce_")
            self.native_float_extreme(extreme, shape.elem, x, y)
            self.line(f"{y} = __builtin_shufflevector({x}, {x}, 2, 3, 0, 1);")
            self.native_float_extreme(extreme, shape.elem, x, y)
            self.line(f"return {x}[0];")
        elif comparison:
            # Pack each block into the corresponding bits of a u32.
            bits = []
            block = vector_block_lanes(shape.elem)
            for start in range(0, shape.size, block):
                x, y = self.native_vector_inputs(self.ctype(shape.elem), *inputs, start=start)
                lanes = self.fresh("mask")
                self.line(f"__typeof__({x} {comparison} {y}) {lanes} = {x} {comparison} {y};")
                if block == 16:
                    from crank_lang.backends.c.simd_mask import emit_byte_mask
                    packed = emit_byte_mask(self, lanes)
                    bits.append(f"({packed} << {start})" if start else packed)
                else:
                    bits.extend(f"((({lanes}[{i}]) & 1u) << {start + i})" for i in range(block))
            self.line(f"return ({self.ctype(result)}){{.f_bits={' | '.join(bits)}}};")
        else:
            mask = None
            if mask_select:
                mask, *inputs = inputs
            block = vector_block_lanes(shape.elem)
            for start in range(0, shape.size, block):
                self.native_simd_block(name, shape.elem, inputs, start, block, mask, saturating, arithmetic)
            self.line(f"return {inputs[0]};")
        self.line("}")
        self.line("#else")
        return True

    def native_simd_block(self, name, element, inputs, start, block, mask, saturating, arithmetic):
        """Overwrite one 128-bit block of the by-value first operand, leaving its siblings intact."""
        if mask is not None:
            # Blend the raw lane bits, including signed zeros and NaN payloads.
            width = 128 // block
            unsigned = self.ctype(Ty(f"u{width}"))
            x, y = self.native_vector_inputs(unsigned, *inputs, start=start)
            # Broadcast the mask bits that fit in a lane, then compare each
            # lane's own flag. A byte vector needs one broadcast per half.
            bits, flags, selected = (self.fresh(kind) for kind in ("bits", "flags", "selected"))
            broadcasts = ", ".join(f"({unsigned})({mask}.f_bits >> {start + i // width * width})"
                                   for i in range(block))
            lane_flags = ", ".join(f"{1 << (i % width)}u" for i in range(block))
            self.line(f"__typeof__({x}) {bits} = {{{broadcasts}}}, {flags} = {{{lane_flags}}};")
            self.line(f"__typeof__({x}) {selected} = (__typeof__({x}))(({bits} & {flags}) == {flags});")
            self.line(f"{x} = ({x} & {selected}) | ({y} & ~{selected});")
        elif name == "abs":
            # Clear just the sign bit, including for signaling NaNs.
            width = 32 if element.name == "f32" else 64
            unsigned = self.ctype(Ty(f"u{width}"))
            x, = self.native_vector_inputs(unsigned, *inputs, start=start)
            self.line(f"{x} &= ({unsigned}){(1 << (width - 1)) - 1}ULL;")
        elif name == "square_root":
            x, = self.native_vector_inputs(self.ctype(element), *inputs, start=start)
            self.line(f"{x} = __builtin_elementwise_sqrt({x});")
        elif name == "select_less":
            # Preserve the left operand bits for unordered lanes and ties.
            x, y = self.native_vector_inputs(self.ctype(element), *inputs, start=start, select_lanes=block)
            self.line(f"{x} = {y} < {x} ? {y} : {x};")
        elif name in {"min", "max"}:
            x, y = self.native_vector_inputs(self.ctype(element), *inputs, start=start, select_lanes=block)
            self.native_float_extreme(name, element, x, y)
        elif saturating:
            # Saturation depends on signedness, unlike wrapping arithmetic.
            x, y = self.native_vector_inputs(self.ctype(element), *inputs, start=start)
            self.line(f"{x} = {saturating}({x}, {y});")
        elif arithmetic:
            # Clang applies the scalar IEEE operation at the original lane
            # precision. Native builds disable contraction and fast math.
            x, y = self.native_vector_inputs(self.ctype(element), *inputs, start=start)
            self.line(f"{x} {arithmetic}= {y};")
        else:
            # Operate on unsigned bits even for signed integer lanes.
            width = INTEGER_TYPES[element.name].bits
            x, y = self.native_vector_inputs(self.ctype(Ty(f"u{width}")), *inputs, start=start)
            op = "-" if name == "wrapping_sub" else "*"
            self.line(f"{x} {op}= {y};")
        address = self.native_block_address(inputs[0], start)
        self.line(f"__builtin_memcpy({address}, &{x}, sizeof {x});")

    def simd(self, node):
        """Operations on the shared, aligned aggregate vector representation."""
        shape = node.attrs["simd_shape"]
        element, length = shape.elem, shape.size
        operation = node.value
        ty = self.ty(node)
        values = self.eager(node.children)
        a = values[0]
        if operation in {"equal", "not_equal"}:
            b = values[1]
            comparison = " && ".join(f"({a}.f_lanes.data[{lane}] == {b}.f_lanes.data[{lane}])"
                                      for lane in range(length))
            if operation == "not_equal":
                comparison = f"!({comparison})"
            integer = INTEGER_TYPES.get(element.name)
            if ((integer and integer.bits in self._native_vector_compare_widths)
                    or (self._native_simd and element.name in {"f32", "f64"})):
                result = self.temporary(ty, "0")
                self.line("#if defined(__clang__) && !defined(__wasm__)")
                self.line("#if __has_builtin(__builtin_reduce_and)")
                self.line("#define UNI_USE_VECTOR_REDUCTION 1")
                self.line("#endif")
                self.line("#endif")
                self.line("#ifdef UNI_USE_VECTOR_REDUCTION")
                self.line("#undef UNI_USE_VECTOR_REDUCTION")
                # Compare every block. One mismatch suffices for !=, all must match for ==.
                test, join = ("!=", " && ") if operation == "equal" else ("==", " || ")
                tests = []
                for start in range(0, length, vector_block_lanes(element)):
                    x, y = self.native_vector_inputs(self.ctype(element), a, b, start=start)
                    tests.append(f"__builtin_reduce_and({x} == {y}) {test} 0")
                self.line(f"{result} = {join.join(tests)};")
                self.line("#else")
                self.line(f"{result} = {comparison};")
                self.line("#endif")
                return result
            return self.temporary(ty, comparison)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}", track=False)
        if operation == "from_array":
            self.line(f"__builtin_memcpy(&{result}.f_lanes, &{a}, sizeof {a});")
        elif operation == "to_array":
            self.line(f"__builtin_memcpy(&{result}, &{a}.f_lanes, sizeof {result});")
        elif operation == "extract":
            lane = node.attrs["lane"]
            self.line(f"__builtin_memcpy(&{result}, &{a}.f_lanes.data[{lane}], sizeof {result});")
        elif operation == "replace":
            lane = node.attrs["lane"]
            b = values[1]
            self.line(f"__builtin_memcpy(&{result}, &{a}, sizeof {result});")
            self.line(f"__builtin_memcpy(&{result}.f_lanes.data[{lane}], &{b}, sizeof {b});")
        elif operation == "splat":
            for lane in range(length):
                self.line(f"__builtin_memcpy(&{result}.f_lanes.data[{lane}], &{a}, sizeof {a});")
        elif operation == "wrapping_add":
            b = values[1]
            bits = INTEGER_TYPES[element.name].bits
            unsigned = Ty(f"u{bits}")
            ctype = self.ctype(unsigned)
            vector_add = bits in self._native_vector_add_widths
            if vector_add:
                self.line("#if defined(__clang__) && !defined(__wasm__)")
                for start in range(0, length, vector_block_lanes(element)):
                    x, y = self.native_vector_inputs(ctype, a, b, start=start)
                    self.line(f"{x} += {y};")
                    address = self.native_block_address(result, start)
                    self.line(f"__builtin_memcpy({address}, &{x}, sizeof {x});")
                self.line("#else")
            # Unsigned arithmetic wraps; copying the lane bits avoids signed
            # overflow and implementation-defined unsigned-to-signed conversions.
            # C promotes the narrow lanes to int, which fits the sum of two u16s.
            for lane in range(length):
                x, y = f"{a}.f_lanes.data[{lane}]", f"{b}.f_lanes.data[{lane}]"
                value = self.temporary(unsigned, f"({ctype})(({ctype}){x} + ({ctype}){y})")
                self.line(f"__builtin_memcpy(&{result}.f_lanes.data[{lane}], &{value}, sizeof {value});")
            if vector_add: self.line("#endif")
        else:
            self.fail(node, f"Unsupported SIMD operation {operation}")
        return result

    def expr(self, n):
        k, ty = n.kind, n.attrs.get("resolved", VOID)
        attrs = n.attrs
        if "raw_address" in attrs or "raw_read" in attrs or "raw_write" in attrs:
            lowered = self.raw_pointer(n, ty)
            if lowered is not None: return lowered
        if k == "simd": return self.simd(n)
        if k == "c_null": return "NULL"
        if k == "c_errno": return "((int32_t)errno)"
        if k == "cast" and n.attrs.get("c_pointer_of"):
            # The place, not a copy: C reads and writes the guest's own elements.
            source_node = n.children[0]
            source = (self.place(source_node) if self.ty(source_node).name == "array"
                      and source_node.kind in {"name", "member", "index", "deref"} else self.expr(source_node))
            return f"(({self.ctype(n.attrs['type'])})({source}.data))"
        if k == "cast" and n.attrs.get("c_cast"):
            return f"(({self.ctype(n.attrs['type'])})({self.expr(n.children[0])}))"
        if k == "cast" and n.attrs.get("c_write"):
            pointee = n.attrs["pointee"]
            # Bytes, not a typed access: pointers of two types may address the same memory.
            pointer, value = self.eager(n.children)
            stored = self.temporary(pointee, value, track=False)
            self.line(f"__builtin_memcpy((void *)({pointer}), &{stored}, sizeof {stored});")
            return "0"
        if k == "cast" and n.attrs.get("c_slice_from"):
            # A borrowed view: the C pointer and the element count, no copy.
            pointer, count = self.expr(n.children[0]), self.expr(n.children[1])
            return f"(({self.ctype(n.attrs['type'])}){{.data=(void *)({pointer}), .len=({count})}})"
        if k == "cast" and n.attrs.get("c_offset"):
            pointer, count = self.expr(n.children[0]), self.expr(n.children[1])
            return f"(({self.ctype(n.attrs['type'])})({pointer}) + ({count}))"
        if k == "cast" and n.attrs.get("c_read"):
            pointee = n.attrs["type"]
            pointer = self.expr(n.children[0])
            loaded = self.temporary(pointee, f"({self.ctype(pointee)}){{0}}", track=False)
            self.line(f"__builtin_memcpy(&{loaded}, (const void *)({pointer}), sizeof {loaded});")
            # C may have left another byte than 0 and 1 in a bool.
            return self.temporary(BOOL, f"{loaded} != 0") if pointee == BOOL else loaded
        if k == "cast" and n.attrs.get("c_non_null"):
            # try c.non_null(p): one compare; null fails with c.Error.Null, code 1.
            pointer = self.expr(n.children[0])
            return self.temporary(ty, f"({self.ctype(ty)}){{.failed = ({pointer}) == NULL, .value = {pointer}}}")
        if k == "c_function": return n.value
        if k == "deref":
            raw = self.byte_storage(n)
            if raw is not None:
                value = self.temporary(ty, f"({self.ctype(ty)}){{0}}", track=False)
                self.line(f"memcpy(&{value}, {raw}, sizeof({self.ctype(ty)}));")
                return value
            place = self.place(n)
            return place if owns(ty,self.ir.records) else self.temporary(ty,place)
        if k == "function_ref":
            return self.temporary(ty, self.function_symbols[n.value])
        if k == "literal":
            if type(n.value) is str: value = self.text(n.value)
            elif type(n.value) is bool: value = str(int(n.value))
            else: value = self.numeric_literal(n.value,ty)
            return self.temporary(ty, value)
        if k == "static_table":
            return self.temporary(ty, self.place(n))
        if k == "name":
            raw = self.byte_storage(n)
            if raw is not None:
                value = self.temporary(ty, f"({self.ctype(ty)}){{0}}", track=False)
                self.line(f"memcpy(&{value}, {raw}, sizeof({self.ctype(ty)}));")
                return value
            return self.place(n) if owns(ty,self.ir.records) else self.temporary(ty, self.place(n))
        if k == "array" and attrs.get("filled"): return self.filled_array(n, ty)
        if k == "array" and (written := self.written_numbers(n, ty)) is not None:
            return self.temporary(ty, f"({self.ctype(ty)}){{.data={{{written}}}}}")
        if k == "array":
            return self.constructor(n.children, ty, lambda values:
                f"({self.ctype(ty)}){{.data={{{', '.join(self.adapt(v,self.ty(c),ty.elem) for v,c in zip(values,n.children)) or '0'}}}}}")
        if k == "variant":
            payload = self.ir.records[ty.name].children[n.attrs['tag']-1].attrs['type']
            niche = niche_tag(self.ir.records[ty.name])
            if niche:
                return self.constructor(n.children, ty, lambda values:
                    f"({self.ctype(ty)}){{.payload.v_{niche}=" +
                    (self.adapt(values[0],self.ty(n.children[0]),payload) if values else f"{NICHE_EMPTY}u") + "}")
            return self.constructor(n.children, ty, lambda values:
                f"({self.ctype(ty)}){{.tag={n.attrs['tag']}" +
                (f", .payload.v_{n.attrs['tag']}={self.adapt(values[0],self.ty(n.children[0]),payload)}" if values else "") + "}")
        if k == "enum_borrow":
            # A scalar or a copy that an arm of several variants reads.
            places = self.variant_places(n, self.place(n.children[0]))
            return self.temporary(ty, "".join(f"{test} ? {place} : " for test, place in places[:-1]) + places[-1][1])
        if k in {"enum_is", "enum_take"}:
            source = self.place(n.children[0]); tag = n.attrs["tag"]
            if type(tag) is str:
                # A result held by catch |e| (error_handlers).
                if k == "enum_is": return self.temporary(BOOL, f"({source}).failed != 0")
                if tag == "error" and self.carries_data(self.ty(n.children[0])): return c_error_data.caught(self, source, ty)
                if tag == "error": return self.temporary(ty, f"({self.ctype(ty)}){{.tag=({source}).failed}}")
                result = self.temporary(ty, f"({source}).value")
                self.clear(source, self.ty(n.children[0]))
                return result
            if k == "enum_is": return self.temporary(BOOL,self.tag_is(source, self.ty(n.children[0]), tag))
            self.payload_check(source, self.ty(n.children[0]), n.attrs.get("tags", (tag,)))
            result = self.temporary(ty,f"({source}).payload.v_{tag}")
            if n.attrs.get("payload_left"): self.zero(source,self.ty(n.children[0]))  # still tracked (enum_lowering)
            else: self.clear(source,self.ty(n.children[0]))
            return result
        if k == "record":
            fields = list(n.attrs["fields"])
            operands = list(n.attrs["fields"].values())
            types = {f.value: f.attrs['type'] for f in self.ir.records[ty.name].children}
            return self.constructor(operands, ty, lambda values:
                f"({self.ctype(ty)}){{" + ", ".join(f".f_{name}={self.adapt(v,self.ty(operand),types[name])}" for name, v, operand in zip(fields, values, operands)) + ("0" if not fields else "") + "}")
        if k == "slice":
            source = self.borrow(n.children[0])
            if n.attrs.get("base_first"):
                # An index expression can replace the base: the end is that of the captured view.
                start = self.expr(n.children[1])
                self.line(f"uni_range((uni_i64){start}, (uni_i64){source}.len, {source}.len{self.site_argument()});")
                return self.temporary(ty, f"({self.ctype(ty)}){{{start} ? {source}.data + {start} : {source}.data, {source}.len - {start}}}")
            count = self.counted_end(n.children[1], n.children[2])
            if count is not None:
                if self.bounds_audit_function is not None:
                    from crank_lang.ir import bounds_audit
                    bounds_audit.counted_range(self.bounds_audit_function, n, count, trap_reports=self.trap_reports,
                                               forbidden_sums=self.call_count_sums)
                # s[a..a + k]: one check covers the addition and the bounds,
                # since a + k <= len exactly when k <= len and a <= len - k.
                start = self.expr(n.children[1])
                length = self.expr(count)
                # Where Clang knows that both are below 2**62, the sum cannot wrap and one comparison says the same.
                small = f"(({start} | {length}) >> 62) == 0"
                self.line(f"if ((__builtin_constant_p({small}) && {small}) ? {start} + {length} > {source}.len"
                          f" : ({length} > {source}.len || {start} > {source}.len - {length})) {self.trap('R004', 'Range is outside its backing storage')};")
                return self.temporary(ty, f"({self.ctype(ty)}){{{start} ? {source}.data + {start} : {source}.data, {length}}}")
            proven = self.proven_range(n.children[0], n.children[1], n.children[2])
            if proven and self.bounds_audit_function is not None:
                from crank_lang.ir import bounds_audit
                bounds_audit.slice_range(self.bounds_audit_function, n, self.stable_views, self.proven)
            start = self.expr(n.children[1])
            end = self.expr(n.children[2])
            if not proven:
                self.line(f"uni_range((uni_i64){start}, (uni_i64){end}, {source}.len{self.site_argument()});")
            return self.temporary(ty, f"({self.ctype(ty)}){{{start} ? {source}.data + {start} : {source}.data, (uni_u64)({end} - {start})}}")
        if k == "member":
            if owns(ty,self.ir.records): return self.place(n)
            child = n.children[0]
            v = self.base_place(child)
            base = self.ty(child)
            result = self.length(v, base) if n.value == "len" and base.name in {"array", "slice", "buffer", "str"} else f"({v}).f_{n.value}"
            return self.temporary(ty, result)
        if k == "index": return self.place(n) if owns(ty,self.ir.records) else self.temporary(ty, self.place(n))
        if k == "cast" and n.attrs.get("volatile_access") == "read" and self.profile == "freestanding":
            # ptr.read_volatile: one volatile load, not the hosted access trap.
            pointer = n.children[0].children[1].children[0].children[0]
            address = self.expr(pointer)
            return self.temporary(ty, f"(*(volatile {self.ctype(ty)} *)(__UINTPTR_TYPE__)({address}))")
        if k == "cast":
            if "target_pointer_words" in n.attrs:
                # A pointer is one target word: sizeof(void *) is 4 on wasm32, 8 on native.
                return self.temporary(ty, f"((uni_u64){n.attrs['target_pointer_words']} * (uni_u64)sizeof(void *))")
            v = self.expr(n.children[0]); source = self.ty(n.children[0])
            return self.temporary(ty, self.cast(v, source, ty))
        if k == "prefix":
            if n.value == "ref":
                return self.temporary(ty,self.readonly_address(n.children[0],ty.elem),track=False)
            if n.value == "move":
                return self.sequence(plan_move(ty, self.ir.records), n.children)[1][0]
            if n.value == "-" and n.children[0].kind == "literal":
                return self.temporary(ty, self.numeric_literal(-n.children[0].value,ty))
            v = self.expr(n.children[0])
            if n.value == "try":
                self.line(f"if ({v}.failed) {{"); self.indent += 1
                if len(n.children) > 1:  # a try of a test
                    from crank_lang.frontend.error_handlers import Node, report_call
                    caught = n.children[1].children[1]
                    self.env["@failure"] = f"({self.ctype(self.ty(caught))}){{.tag={v}.failed}}"
                    self.expr(report_call(n, Node("name", n.token, "@failure", attrs=caught.attrs)))
                if "error_code" in n.attrs:
                    error = f".failed={n.attrs['error_code']}u"
                    self.mark_failure_path()
                else:
                    error = f".failed={self.included_code(n, f'{v}.failed')}"
                    # The value of a failure is never read. Passing it on leaves both
                    # registers as the callee set them, so success needs no jump around a reset.
                    if self.carries_data(self.ty(n.children[0])): error += f", .data={v}.data"
                    elif self.joined_exit is not None and self.ty(n.children[0]).elem == self.return_type.elem != VOID:
                        error += f", .value=UNI_FAILED_VALUE({v}.value)"
                ret = self.temporary(self.return_type, f"({self.ctype(self.return_type)}){{{error}}}", track=False)
                # Clang must see that a mapped code is still a failure: with a sum that could
                # wrap to 0, an inlined caller keeps the success value merged with this path.
                if " + " in error: self.line(f"UNI_ASSUME({ret}.failed != 0);")
                # SPEC "Destruction order" rule 7: pending arguments end before the defers.
                self.cleanup(0, pending_first=True, site=n, edge="typed-error propagation")
                self.leave_function(ret); self.indent -= 1; self.line("}")
                result = "0" if ty==VOID else self.temporary(ty, f"{v}.value")
                self.clear(v,self.ty(n.children[0]))
                return result
            if n.value == "!": return self.temporary(ty, f"!{v}")
            if ty.name.startswith("f"): return self.temporary(ty, f"-{v}")
            return self.temporary(ty, self.arithmetic("-", "0", v, ty, n))
        if k == "binary":
            if n.value in {"catch", "and", "or"}:
                self.note_short_circuit(n)
                steps = plan_short_circuit(n.value, self.ty(n.children[0]), ty)
                if self.audit_ir:
                    from crank_lang.ir import sequence_verify
                    sequence_verify.conditional(self.bounds_audit_function, n, steps)
                return self.sequence(steps, n.children)[0]
            compared = None if self.no_trap or self.wrapping_add else checked_forms.compared_sum(n)
            if (compared is not None and self.tested_loop is not None and id(compared.total) not in self.call_count_sums
                    and id(compared.total) not in self.accumulator_operations and not self.only_limit_moves(compared)):
                return self.temporary(ty, self.compare_sum(n, compared))
            a, b = self.eager(n.children)
            if n.value in {"==", "!="}:
                result = self.equal_values(a, self.ty(n.children[0]), b, self.ty(n.children[1]))
                if n.value == "!=": result = f"!({result})"
            elif n.value in {"<", "<=", ">", ">="}: result = f"{a} {n.value} {b}"
            elif id(n) in self.call_count_sums:
                # Wrapping, so even the unreachable overflow stays defined.
                result = f"({self.ctype(ty)})((uni_u64){a} + (uni_u64){b})"
            elif id(n) in self.accumulator_operations:
                # A bounded loop keeps the result inside its type (SPEC
                # "Bounded-loop accumulators"), so the check cannot fail.
                result = self.unchecked(n.value, a, b, ty)
            elif id(n) in self.monotone_differences:
                # SPEC "Monotone offsets". The assumption keeps what the check
                # told Clang: without it sort's digit loop lost its trip bound.
                self.line(f"UNI_ASSUME({a} >= {b});")
                result = self.unchecked(n.value, a, b, ty)
            elif self.no_trap and proven_no_trap_operator(n, ty.name):
                if self.bounds_audit_function is not None:
                    self.audit_operator(n)
                result = f"({a} {n.value} {b})"
            else: result = self.arithmetic(n.value, a, b, ty, n)
            return self.temporary(ty, result)
        if k == "call": return self.call(n)
        self.fail(n, f"Unsupported typed IR expression {k}")
    # The while whose condition is being emitted. Elsewhere a compared sum stays plain: it is tested
    # once, there is nothing to hoist, and the sum itself is often needed next.
    tested_loop = None
    def only_limit_moves(self, compared):
        """Whether the tested loop writes y but not x of `x + K < y`: Clang then hoists the checked sum itself."""
        moving, still = checked_forms.storage_key(compared.limit), checked_forms.storage_key(compared.base)
        return (None not in (moving, still) and self.may_write_index(self.tested_loop, moving)
                and not self.may_write_index(self.tested_loop, still))
    def compare_sum(self, n, compared):
        """A comparison of `x + K` with y as one helper: the overflow test only runs when `x + K < y` fails."""
        if self.bounds_audit_function is not None:
            from crank_lang.ir import arithmetic_audit
            arithmetic_audit.compared_sum(self.bounds_audit_function, n, compared.total, compared.strict, compared.negated)
        if compared.sum_first: low, high = self.eager([compared.base, compared.limit])
        else: high, low = self.eager([compared.limit, compared.base])
        ty = self.ty(compared.total)
        self.helpers.add((ty.name, checked_forms.SUM_BELOW if compared.strict else checked_forms.SUM_AT_MOST))
        helper = "uni_sum_below" if compared.strict else "uni_sum_at_most"
        outer, self.trap_site = self.trap_site, compared.total  # an overflow is a fault of the sum, not of the comparison
        try: site = self.site_argument()
        finally: self.trap_site = outer
        return (f"{'!' if compared.negated else ''}{helper}_{ty.name}"
                f"({low}, {self.numeric_literal(compared.offset.value, ty)}, {high}{site})")
    def counted_end(self, start, end):
        """k when end is the checked usize sum start + k of a repeated pure start, else None.

        One check for both the sum and the range cannot tell R002 from R004,
        so a build whose traps report their code keeps the two apart."""
        if self.trap_reports:
            return None
        if not (end.kind == "binary" and end.value == "+" and id(end) not in self.call_count_sums
                and self.ty(end) == Ty("usize")):
            return None
        def same(a, b):
            if a.kind != b.kind or a.value != b.value or len(a.children) != len(b.children):
                return False
            if a.kind == "name":
                return a.attrs.get("binding") is not None and a.attrs.get("binding") == b.attrs.get("binding")
            if a.kind not in {"member", "deref", "literal"}:
                return False
            return all(same(x, y) for x, y in zip(a.children, b.children))
        return end.children[1] if same(start, end.children[0]) else None
    def equal_values(self, a, left_type, b, right_type):
        if left_type.name == "error" and left_type != right_type:
            b = self.temporary(left_type, self.adapt(b, right_type, left_type))
        if left_type.name in {"array","slice","buffer"} and right_type.name in {"array","slice","buffer"}:
            length = self.length(a, left_type)
            out = self.temporary(BOOL, f"{length} == {self.length(b,right_type)}")
            byte_slices = left_type == right_type == Ty("slice", Ty("u8"))
            if byte_slices:
                self.line("#ifndef __wasm__")
                self.line('_Static_assert(sizeof(__SIZE_TYPE__) >= sizeof(uni_u64), "slice length does not fit size_t");')
                self.line("#endif")
                # Keys are mostly short: up to 16 bytes compare as two
                # overlapping words inline instead of calling memcmp. Wasm
                # too: a key length known at the call site folds to one load
                # pair, where a byte loop stays a loop. A wasm32 length fits
                # its 32-bit size type, as every byte lies in linear memory.
                self.line(f"if ({out} && {length} != 0) {{")
                self.line(f"    const uni_u8 *uni_p = ({a}).data, *uni_q = ({b}).data; __SIZE_TYPE__ uni_n = (__SIZE_TYPE__){length};")
                # Leading and trailing loads cover every byte and may overlap.
                def compare_words(width):
                    self.line(f"        uni_u{width * 8} uni_a, uni_b, uni_c, uni_d;")
                    self.line(f"        __builtin_memcpy(&uni_a, uni_p, {width}); __builtin_memcpy(&uni_b, uni_q, {width});")
                    self.line(f"        __builtin_memcpy(&uni_c, uni_p + uni_n - {width}, {width}); __builtin_memcpy(&uni_d, uni_q + uni_n - {width}, {width});")
                    self.line(f"        {out} = ((uni_a ^ uni_b) | (uni_c ^ uni_d)) == 0;")
                # Shorter keys can skip the long-key fallback check entirely.
                self.line("    if (uni_n >= 8) {")
                self.line("      if (uni_n > 16) {")
                self.line(f"        {out} = memcmp(uni_p, uni_q, uni_n) == 0;")
                self.line("      } else {")
                compare_words(8)
                self.line("      }")
                self.line("    } else if (uni_n >= 4) {")
                compare_words(4)
                self.line("    } else if (uni_n >= 2) {")
                compare_words(2)
                self.line("    } else {")
                self.line(f"        {out} = uni_p[0] == uni_q[0];")
                self.line("    }")
                self.line("}")
                return out
            index = self.fresh("eq")
            self.line(f"for (uni_u64 {index}=0; {out} && {self.below(index, length)}; ++{index}) {{")
            self.indent += 1
            test = self.equal_values(f"{a}.data[{index}]", left_type.elem,
                                     f"{b}.data[{index}]", right_type.elem)
            self.line(f"{out} = {test};")
            self.indent -= 1; self.line("}")
            return out
        return self.equal(a,b,left_type)

    def equal(self, a, b, ty):
        if ty.name == "str": return f"uni_str_eq({a}, {b})"
        if ty.name in {"array", "slice", "buffer"}:
            out = self.temporary(BOOL, f"{self.length(a,ty)} == {self.length(b,ty)}")
            i = self.fresh("eq")
            self.line(f"for (uni_u64 {i}=0; {out} && {self.below(i, self.length(a,ty))}; ++{i}) {{"); self.indent += 1
            test = self.equal(f"{a}.data[{i}]", f"{b}.data[{i}]", ty.elem)
            self.line(f"{out} = {test};"); self.indent -= 1; self.line("}")
            return out
        if ty.name in self.ir.records and self.ir.records[ty.name].kind == "enum":
            niche = niche_tag(self.ir.records[ty.name])
            if niche: return f"({a}).payload.v_{niche} == ({b}).payload.v_{niche}"
            out = self.temporary(BOOL,"0")
            for i,v in enumerate(self.ir.records[ty.name].children,1):
                self.line(f"if (({a}).tag == {i} && ({b}).tag == {i}) {{"); self.indent += 1
                comparison = "1" if v.attrs["type"] == VOID else self.equal(f"({a}).payload.v_{i}",f"({b}).payload.v_{i}",v.attrs["type"])
                self.line(f"{out} = {comparison};"); self.indent -= 1; self.line("}")
            return out
        if ty.name in self.ir.records:
            pieces = [self.equal(f"{a}.f_{f.value}", f"{b}.f_{f.value}", f.attrs["type"]) for f in self.ir.records[ty.name].children]
            return " && ".join(f"({p})" for p in pieces) or "1"
        if ty.name == "error":
            out = self.temporary(BOOL, f"{a}.failed == {b}.failed")
            self.line(f"if ({out}) {{"); self.indent += 1
            self.line(f"if (!{a}.failed) {{"); self.indent += 1
            eq = "1" if ty.elem == VOID else self.equal(f"{a}.value", f"{b}.value", ty.elem)
            self.line(f"{out} = {eq};"); self.indent -= 1; self.line("}")
            if self.carries_data(ty):
                self.line("else {"); self.indent += 1
                eq = self.equal(c_error_data.caught(self, a, ty.size), c_error_data.caught(self, b, ty.size), ty.size)
                self.line(f"{out} = {eq};"); self.indent -= 1; self.line("}")
            self.indent -= 1; self.line("}")
            return out
        if ty == BOOL and self.c_bools: return f"(!{a} == !{b})"
        return f"({a} == {b})"
    unchecked_sums = frozenset()
    # The whole body of the loop being emitted, when it is one statement.
    only_step = None
    repeated_indexes = frozenset()
    wrapping_add = 0
    MAGNITUDE_BITS = {name: INTEGER_TYPES[name].bits for name in FIXED_WIDTH_INTEGERS}
    SUM_BITS = {row.name: row.bits for row in INTEGER_TYPES.values() if not row.signed}
    def wrapping_byte_sum(self, loop):
        """A single local wrapping reduction over an immutable slice of bytes."""
        body = loop.attrs["body"]
        if (not self._native_simd or self.debug_lines or loop.attrs.get("borrow_alias")
                or loop.attrs["mutable"] or len(body) != 1
                or body[0].kind != "assign" or body[0].value != "=" or body[0].attrs.get("task_wait")):
            return None
        target, call = body[0].children
        if (target.kind != "name" or target.value == loop.value
                or self.ty(target).name not in {"u32", "u64"}
                or call.kind != "call" or call.attrs.get("indirect") or len(call.children) != 3
                or call.children[0].value != "int.wrapping_add"
                or self.ty(loop.children[0]) != Ty("slice", Ty("u8"))):
            return None
        left, right = call.children[1:]
        if left.kind == "cast": left, right = right, left
        if (left.kind != "name" or left.value != target.value
                or left.attrs["binding"] != target.attrs["binding"]
                or right.kind != "cast" or self.ty(right) != self.ty(target) or len(right.children) != 1):
            return None
        byte = right.children[0]
        if (byte.kind != "name" or byte.value != loop.value or byte.attrs["binding"] != loop.attrs["binding"]
                or self.ty(byte) != Ty("u8")):
            return None
        local = self.env.get(target.value, "")
        return local if re.fullmatch(r"u_\w+_\d+", local) else None

    def byte_sum_prefix(self, total, value, length, index):
        # PSADBW against zero returns two sums of eight unsigned bytes.
        # Accumulate both lanes modulo 2^64, then add once to the scalar
        # seed. Narrowing to u32 preserves the same wrapping reduction.
        self._native_vectors_emitted = True
        vector, chunk = self.fresh("vector"), self.fresh("chunk")
        lanes, sums = self.fresh("lanes"), self.fresh("sums")
        self.line(f"uni_u64 {index}=0;")
        self.lines.append("#if defined(__SSE2__) && defined(__has_builtin)")
        self.lines.append("#if __has_builtin(__builtin_ia32_psadbw128)")
        self.line(f"typedef char {vector} __attribute__((vector_size(16)));")
        self.line(f"if ({length} >= 16) {{")
        self.indent += 1
        self.line(f"typedef uni_u64 {lanes} __attribute__((vector_size(16)));")
        self.line(f"{lanes} {sums} = {{0}};")
        self.line("do {")
        self.indent += 1
        self.line(f"{vector} {chunk};")
        self.line(f"__builtin_memcpy(&{chunk}, ({value}).data + {index}, 16);")
        self.line(f"{sums} += ({lanes})__builtin_ia32_psadbw128({chunk}, ({vector}){{0}});")
        self.line(f"{index} += 16;")
        self.indent -= 1
        self.line(f"}} while ({length} - {index} >= 16);")
        self.line(f"{total} += {sums}[0] + {sums}[1];")
        self.indent -= 1
        self.line("}")
        # A remainder of 9..15 needs one more full word. For the final
        # 1..8 bytes, read the last word in bounds and shift away the
        # already counted low bytes. Skip exact blocks to avoid shifting
        # by 64. Whole slices shorter than eight keep the scalar loop.
        last, word = self.fresh("last"), self.fresh("word")
        self.line(f"if ({length} >= 8 && {index} < {length}) {{")
        self.indent += 1
        self.line(f"uni_u64 {last} = {length} - 8;")
        self.line(f"{vector} {chunk} = {{0}};")
        self.line(f"if ({index} < {last}) {{")
        self.indent += 1
        self.line(f"__builtin_memcpy(&{chunk}, ({value}).data + {index}, 8);")
        add = f"{total} += (uni_u64)__builtin_ia32_psadbw128({chunk}, ({vector}){{0}})[0];"
        self.line(add)
        self.line(f"{index} += 8;")
        self.indent -= 1
        self.line("}")
        self.line(f"uni_u64 {word};")
        self.line(f"__builtin_memcpy(&{word}, ({value}).data + {last}, 8);")
        self.line(f"{word} >>= 8 * ({index} - {last});")
        self.line(f"__builtin_memcpy(&{chunk}, &{word}, 8);")
        self.line(add)
        self.line(f"{index} = {length};")
        self.indent -= 1
        self.line("}")
        self.lines.extend(("#endif", "#endif"))

    def magnitude_sum(self, loop, value):
        """The same-width local whose loop only does `sum += element`, else None.

        No entry test on the length bounds such a sum, but a first pass can: the
        magnitudes added in twice the width bound every partial sum. The pass has no effect
        besides its two totals, so a sum that may overflow still runs the checked loop
        and traps at the same element."""
        body, source = loop.attrs["body"], loop.children[0]
        if len(body) != 1 or body[0].kind != "assign" or body[0].value != "+=": return None
        if (source.kind != "slice" and self.ty(source).name != "slice") or not re.fullmatch(r"u_v_\d+", value): return None
        lhs, rhs = body[0].children
        ty = self.ty(lhs)
        bits = self.MAGNITUDE_BITS.get(ty.name)
        if (lhs.kind != "name" or rhs.kind != "name" or rhs.value != loop.value or lhs.value == loop.value
                or not (bits == 32 or self._magnitude64 and bits == 64)
                or self.ty(rhs) != ty or self.ty(source).elem != ty
                or not re.fullmatch(r"u_\w+_\d+", self.env.get(lhs.value, ""))): return None
        return lhs.value, ty
    def bounded_accumulators(self, loop, value):
        """Sums in a slice loop that one entry test can prove overflow-free.

        A sum qualifies when it is a plain unsigned local whose only uses in
        the body are `sum += narrow as T` or `sum += k` (a positive integer
        literal) statements outside nested loops, or a local fixed array of
        such sums incremented by a literal through an index without calls or
        additions, so each iteration adds at
        most the narrow type's maximum, or k, per statement. A counter such as
        `if byte == 10 { count += 1 }` then runs unchecked, which lets Clang
        vectorize the scan.
        """
        import re
        # A slice expression or a slice-typed operand: either way the loop
        # copies the descriptor, so the trip count is fixed at entry.
        source = loop.children[0]
        if (source.kind != "slice" and self.ty(source).name != "slice") or not re.fullmatch(r"u_v_\d+", value): return None
        found, spoiled = {}, set()
        def plain_index(index):
            """No addition (the wrapped statement would leave it unchecked) and no call."""
            pending = [index]
            while pending:
                item = pending.pop()
                if item.kind == "call" or (item.kind == "binary" and item.value == "+"): return False
                if item.kind not in {"name", "literal", "cast", "binary"}: return False
                pending.extend(item.children)
            return True
        def candidate(n):
            if n.kind != "assign" or n.value != "+=": return None
            lhs, rhs = n.children
            if (lhs.kind == "index" and rhs.kind == "literal" and type(rhs.value) is int and rhs.value > 0
                    and lhs.children[0].kind == "name" and self.ty(lhs.children[0]).name == "array"
                    and self.ty(rhs) == self.ty(lhs) and self.SUM_BITS.get(self.ty(lhs).name) in (32, 64)
                    and re.fullmatch(r"u_\w+_\d+", self.env.get(lhs.children[0].value, ""))
                    and plain_index(lhs.children[1])):
                # Any element may be the one incremented, so the entry test
                # bounds the largest element (see the slice loop emitter).
                for item in lhs.children[1:]: visit(item, False)
                array = lhs.children[0]
                return ("element", array.value, array.attrs.get("binding")), self.SUM_BITS[self.ty(lhs).name], rhs.value
            if (lhs.kind == "name" and rhs.kind == "literal" and type(rhs.value) is int and rhs.value > 0
                    and self.ty(rhs) == self.ty(lhs) and self.SUM_BITS.get(self.ty(lhs).name) in (32, 64)
                    and re.fullmatch(r"u_\w+_\d+", self.env.get(lhs.value, ""))):
                return lhs.value, self.SUM_BITS[self.ty(lhs).name], rhs.value
            if lhs.kind != "name" or rhs.kind != "cast" or len(rhs.children) != 1: return None
            narrow = rhs.children[0]
            total, part = INTEGER_TYPES.get(self.ty(lhs).name), INTEGER_TYPES.get(self.ty(narrow).name)
            if (total is not None and total.signed and part is not None and narrow.kind == "name" and self.ty(rhs) == self.ty(lhs)
                    and total.bits in (32, 64) and part.bits < total.bits
                    and re.fullmatch(r"u_\w+_\d+", self.env.get(lhs.value, ""))):
                # The widening cast is exact, so each step moves a signed sum by at most the largest magnitude.
                return lhs.value, -total.bits, max(-part.low, part.high)
            wide, small = self.SUM_BITS.get(self.ty(lhs).name), self.SUM_BITS.get(self.ty(narrow).name)
            if narrow.kind != "name" or self.ty(rhs) != self.ty(lhs) or wide not in (32, 64) or not small or small >= wide: return None
            if not re.fullmatch(r"u_\w+_\d+", self.env.get(lhs.value, "")): return None
            return lhs.value, wide, (1 << small) - 1
        def visit(n, nested):
            hit = None if nested else candidate(n)
            if hit:
                name, wide, increment = hit
                # A signed sum (a negative width) starts and stays within half of its range.
                limit, step, keys = found.get(name, ((1 << wide) - 1 if wide > 0 else -(1 << -wide - 2), 0, ()))
                found[name] = (limit, step + increment, keys + (id(n),))
                return
            if isinstance(n.value, str): spoiled.add(n.value)
            nested = nested or n.kind in {"while", "for"}
            pending = list(n.children) + list(n.attrs.values())
            while pending:
                item = pending.pop()
                if isinstance(item, (list, tuple)): pending.extend(item)
                elif isinstance(item, dict): pending.extend(item.values())
                elif hasattr(item, "kind") and hasattr(item, "attrs"): visit(item, nested)
        try:
            for statement in loop.attrs["body"]: visit(statement, False)
        finally: visit = None  # visit and candidate name each other, which would keep the program until a full collection
        spoiled.add(loop.value)
        # An unsigned step larger than the entire range cannot prove even
        # one iteration safe and may not fit the generated ULL divisor.
        return {name: (limit, step, keys) for name, (limit, step, keys) in found.items()
                if (limit < 0 or step <= limit)
                and (name[1] if isinstance(name, tuple) else name) not in spoiled}
    def counter_array_maximum(self, key, previous, source):
        """Entry maximum for a bounded array of unsigned counters.

        Only the immediately preceding binding in this block qualifies for
        a constant maximum. A named slice copies its descriptor, whereas
        evaluating a computed source could already have changed the array.
        A filled array keeps one child, the maximum of all its copies.
        """
        _, name, binding = key
        if (binding is not None and previous is not None and previous.kind == "bind"
                and previous.attrs.get("binding") == binding and source.kind == "name"):
            init = previous.children[0]
            if init.kind == "array" and init.children and all(
                    c.kind == "literal" and type(c.value) is int and self.ty(c) == self.ty(init).elem
                    for c in init.children):
                return f"{max(c.value for c in init.children)}ULL"
        array = self.env[name]
        current, k = self.fresh("top"), self.fresh("index")
        self.line(f"uni_u64 {current} = 0;")
        self.line(f"for (uni_u64 {k}=0; {k}<sizeof(({array}).data)/sizeof(({array}).data[0]); ++{k}) "
                  f"if ((uni_u64)({array}).data[{k}] > {current}) {current} = (uni_u64)({array}).data[{k}];")
        return current
    call_count_sums = frozenset()
    accumulator_operations = frozenset()
    monotone_differences = frozenset()
    def unchecked(self, op, a, b, ty):
        """a op b whose check a proof removed, for +, - and *.

        Unsigned, so a wrong proof gives a wrong number and never undefined
        behavior, which would let Clang drop later checks too. No narrower than
        32 bits: C computes smaller types in signed int. Unsigned types of 32
        bits or more already wrap, so they keep the plain form."""
        row = INTEGER_TYPES.get(ty.name)
        if row is None or (not row.signed and row.bits >= 32): return f"({a} {op} {b})"
        wide = "uni_u64" if row.bits > 32 else "uni_u32"
        return f"({self.ctype(ty)})(({wide}){a} {op} ({wide}){b})"
    def audit_operator(self, node):
        from crank_lang.ir import arithmetic_audit
        if self._audit_ranges is None and node.value in {"+", "-", "*"}:
            self._audit_ranges = arithmetic_audit.immutable_ranges(self._audit_body)
        arithmetic_audit.operator(self.bounds_audit_function, node, self._audit_ranges)

    def arithmetic(self, op, a, b, ty, node):
        if self.wrapping_add and op == "+": return self.unchecked(op, a, b, ty)
        plan = plan_arithmetic(op, ty.name)
        if plan.checks or plan.min_neg_one_result is not None:
            self.helpers.add((ty.name, op))
            room = checked_forms.shift_room(node) if op == "<<" and node.kind == "binary" and not self.no_trap else None
            if room is not None:
                self.helpers.add((ty.name, checked_forms.SHORT_SHIFT))
                most, count = (self.numeric_literal(value, ty) for value in room)
                return f"uni_short_shl_{ty.name}({a}, {b}, {most}, {count}{self.site_argument()})"
            return f"uni_checked_{ty.name}_{plan.kind.value}({a}, {b}{self.site_argument()})"
        if (self.bounds_audit_function is not None and ty.name in INTEGER_TYPES
                and op in {"+", "-", "*", "/", "%", "<<", ">>"}):
            # Also check an omission originating in the operation plan.
            if node.kind != "binary" or node.value != op:
                from crank_lang.ir.pass_verify import failure
                failure("integer arithmetic validation", self.bounds_audit_function, node,
                        "missing integer check on unary or compound operation")
            self.audit_operator(node)
        return f"({a} {op} {b})"
    def cast(self, value, source, target):
        if source.name in RAW_POINTER_TYPES:
            # A pointer kept as a C pointer (extern "C" signatures take pointers): its address word.
            return f"(({self.ctype(target)})(__UINTPTR_TYPE__)({value}))"
        plan = plan_cast(source.name, target.name)
        failed = self.trap("R002", f"Integer overflow for {target.name}") if plan.checks else None
        for check in plan.checks:
            if check.kind == CheckKind.CAST_NEGATIVE:
                self.line(f"if ({value} < 0) {failed};")
                continue
            low, high_exclusive = check.bounds.lower, check.bounds.upper
            if check.kind == CheckKind.FLOAT_CAST_RANGE:
                # Wasm truncates in one instruction, and Clang's Wasm range
                # guards for the conversion fold away after it.
                value = self.temporary(Ty("f64"), f"(double){value}")
                # x86-64 converts to a signed word in one instruction but to an
                # unsigned one in six, so native code converts below 2**63 as signed.
                word = self.temporary(target, "0") if high_exclusive == 2**64 else None
                self.line("#ifdef __wasm__")
                self.line(f"{value} = __builtin_trunc({value});")
                self.line(f"if (!({value} >= {float(low)!r} && {value} < {float(high_exclusive)!r})) {failed};")
                if word: self.line(f"{word} = ({self.ctype(target)}){value};")
                self.line("#else")
                if word:
                    self.line(f"if ({float_range_test(value, low, 2**63)}) {word} = ({self.ctype(target)})(uni_i64){value};")
                    self.line(f"else if ({value} >= {float(2**63)!r} && {value} < {float(high_exclusive)!r}) {word} = ({self.ctype(target)}){value};")
                    self.line(f"else {failed};")
                else:
                    self.line(f"if (!({float_range_test(value, low, high_exclusive)})) {failed};")
                self.line("#endif")
                if word: return word
            elif check.kind == CheckKind.CAST_RANGE:
                self.line(f"if ({value} < ({low}LL) || {value} > {high_exclusive-1}LL) {failed};")
            elif check.kind == CheckKind.CAST_UPPER_BOUND:
                self.line(f"if ((uni_u64){value} > {high_exclusive-1}ULL) {failed};")
            else:
                raise ValueError(f"Unsupported cast check: {check.kind}")
        return f"({self.ctype(target)}){value}"
    def print_value(self, value, ty):
        if ty.name == "str": self.line(f"uni_write({value});")
        elif ty.name == "bool": self.line(f"uni_write({value} ? {self.text('true')} : {self.text('false')});")
        elif ty.name in {"f32", "f64"}: self.line(f"uni_float({value}, {ty.name[1:]});")
        elif ty.name in NUMBERS: self.line(f"uni_integer((uni_i64){value}, {int(ty.name.startswith('u'))});")
        elif ty.name in {"array", "slice", "buffer"}:
            self.line(f"uni_write({self.text('[')});")
            i = self.fresh("print")
            self.line(f"for (uni_u64 {i}=0; {self.below(i, self.length(value,ty))}; ++{i}) {{"); self.indent += 1
            self.line(f"if ({i}) uni_write({self.text(', ')});")
            self.print_value(f"{value}.data[{i}]", ty.elem)
            self.indent -= 1; self.line("}"); self.line(f"uni_write({self.text(']')});")
        elif ty.name in self.ir.records:
            record = self.ir.records[ty.name]
            name = shown_name(record)
            if record.kind == "enum":
                for i,v in enumerate(record.children,1):
                    self.line(f"if ({self.tag_is(value, ty, i)}) {{"); self.indent += 1
                    payload = v.attrs["type"] != VOID
                    self.line(f"uni_write({self.text(name + '.' + v.value + '(' * payload)});")
                    if payload:
                        self.print_value(f"({value}).payload.v_{i}",v.attrs["type"])
                        self.line(f"uni_write({self.text(')')});")
                    self.indent -= 1; self.line("}")
            else:
                self.line(f"uni_write({self.text(name + ' {')});")
                for i,f in enumerate(record.children):
                    self.line(f"uni_write({self.text((', ' if i else '') + f.value + ': ')});")
                    self.print_value(f"{value}.f_{f.value}", f.attrs["type"])
                self.line(f"uni_write({self.text('}')});")
        else: raise ValueError(f"Printing {ty} is not supported; handle errors with try/catch")
    def word_bounds(self, data, at, width):
        # Subtracting first cannot wrap, unlike at + width.
        self.line(f"if (({data}).len < {width} || {at} > (uni_u64)({data}).len - {width}) {self.trap('R004', f'{width}-byte word is outside its bytes')};")
    def little_endian(self, word, ty):
        """Swap a local between the order of the machine and little-endian."""
        row = INTEGER_TYPES[ty.name]
        swap = f"__builtin_bswap{row.bits}({word})"
        self.line("#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__")
        self.line(f"{word} = {f'({self.ctype(ty)}){swap}' if row.signed else swap};")
        self.line("#endif")
    def numeric_intrinsic(self, name, values, ty, args=()):
        """base:int and base:float operations as compiler builtins, so release builds emit no calls."""
        if name == "float.sqrt":
            self.helpers.add(("sqrt", ty.name))
            return self.temporary(ty, f"uni_sqrt_{ty.name}({values[0]})")
        if name == "int.add_carry":
            # Two overflow flags fold to one carry: an add and adc, no call.
            element = CTYPES[self.ir.records[ty.name].children[0].attrs["type"].name]
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"{{ {element} sum; _Bool first = __builtin_add_overflow({values[0]}, {values[1]}, &sum); "
                      f"{result}.f_carry = first | __builtin_add_overflow(sum, ({element})({values[2]}), &{result}.f_value); }}")
            return result
        if name == "int.mul_wide":
            element = self.ir.records[ty.name].children[0].attrs["type"].name
            wide, bits = ("unsigned __int128", 64) if element == "u64" else ("uni_u64", 32)
            if element == "u64": self.helpers.add(WIDE_MULTIPLY)
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            if element == "u64":  # MSVC has no 128-bit type; see UNI_MSVC in c_runtime.h.
                self.line("#ifdef UNI_MSVC")
                self.line(f"{result}.f_low = uni_msvc_mul_wide({values[0]}, {values[1]}, &{result}.f_high);")
                self.line("#else")
            self.line(f"{{ {wide} product = ({wide}){values[0]} * {values[1]}; {result}.f_low = ({CTYPES[element]})product; "
                      f"{result}.f_high = ({CTYPES[element]})(product >> {bits}); }}")
            if element == "u64": self.line("#endif")
            return result
        if name.startswith("int.checked_"):
            # The overflow flag feeds the error result directly: one jo/jc branch, no call.
            operation = name.removeprefix("int.checked_")
            if operation == "mul" and INTEGER_TYPES[ty.elem.name].bits == 64: self.helpers.add(WIDE_MULTIPLY)
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"if (__builtin_{operation}_overflow({values[0]}, {values[1]}, &{result}.value)) "
                      f"{{ {self.failure(result, ty, 'integer overflow')} }}")
            return result
        bits = INTEGER_TYPES[ty.name].bits
        ctype, unsigned = self.ctype(ty), f"uni_u{bits}"
        a = f"({unsigned})({values[0]})"
        suffix = "ll" if bits == 64 else ""
        if name == "int.count_ones": return self.temporary(ty, f"({ctype})__builtin_popcount{suffix}({a})")
        if name in {"int.leading_zeros", "int.trailing_zeros"}:
            builtin = "__builtin_clz" if name == "int.leading_zeros" else "__builtin_ctz"
            word = self.temporary(Ty(f"u{bits}"), a)
            # The builtin counts in 32 bits.
            padding = f" - {32 - bits}" if bits < 32 and name == "int.leading_zeros" else ""
            return self.temporary(ty, f"({ctype})({word} ? {builtin}{suffix}({word}){padding} : {bits})")
        if name == "int.byte_swap": return self.temporary(ty, f"({ctype})__builtin_bswap{bits}({a})")
        maximum = f"({ctype})(({unsigned})~({unsigned})0{' >> 1' if ty.name.startswith('i') else ''})"
        if name.startswith("int.saturating_"):
            x, y = self.temporary(ty, values[0]), self.temporary(ty, values[1])
            operation = name.removeprefix("int.saturating_")
            if ty.name.startswith("u"): clamp = "0" if operation == "sub" else maximum
            else:
                negative = f"({x} < 0) != ({y} < 0)" if operation == "mul" else f"{x} < 0"
                clamp = f"({negative}) ? ({ctype})(-{maximum} - 1) : {maximum}"
            if operation == "mul" and bits == 64: self.helpers.add(WIDE_MULTIPLY)
            result = self.temporary(ty, "0")
            self.line(f"if (__builtin_{operation}_overflow({x}, {y}, &{result})) {result} = {clamp};")
            return result
        if name in {"int.floor_div", "int.floor_rem"}:
            x, y = self.temporary(ty, values[0]), self.temporary(ty, values[1])
            proven = self.no_trap and proven_floor_divisor(name, args[1], ty.name)
            if proven and self.bounds_audit_function is not None:
                from crank_lang.ir import arithmetic_audit
                arithmetic_audit.divisor(self.bounds_audit_function, args[1], floor_rem=name == "int.floor_rem")
            if not proven:
                self.line(f"if ({y} == 0) {self.trap('R005', 'Division by zero')};")
            if ty.name.startswith("u"): return self.temporary(ty, f"{x} {'/' if name == 'int.floor_div' else '%'} {y}")
            if name == "int.floor_div":
                if not proven:
                    self.line(f"if ({x} == ({ctype})(-{maximum} - 1) && {y} == -1) {self.trap('R002', f'Integer overflow for {ty.name}')};")
                quotient = self.temporary(ty, f"{x} / {y}")
                self.line(f"if ({x} % {y} != 0 && (({x} ^ {y}) < 0)) {quotient} -= 1;")
                return quotient
            # MIN % -1 is 0 here as with %, and must not reach the hardware remainder.
            remainder = self.temporary(ty, f"{y} == -1 ? 0 : {x} % {y}")
            self.line(f"if ({remainder} != 0 && (({remainder} ^ {y}) < 0)) {remainder} += {y};")
            return remainder
        b = f"({unsigned})({values[1]})"
        count = literal_count(args, bits)
        if count is None and name in INT_COUNT_INTRINSICS:
            count = self.temporary(Ty(f"u{bits}"), b)
            if not (self.no_trap and masked_count(args, bits)):
                self.line(f"if ({count} >= {bits}) {self.trap('R007', f'Shift amount must be in 0..{bits - 1}')};")
        if name == "int.wrapping_shift_left":
            return self.temporary(ty, f"({ctype})(({unsigned}){a} << {count})")
        if name in {"int.rotate_left", "int.rotate_right"}:
            direction = "left" if name == "int.rotate_left" else "right"
            self.helpers.add(("rotate", f"{direction}{bits}"))
            return self.temporary(ty, f"({ctype})uni_rotate_{direction}{bits}({a}, {count})")
        op = {"int.wrapping_add": "+", "int.wrapping_sub": "-", "int.wrapping_mul": "*"}[name]
        # Promote through uni_u64 so a 32-bit product never becomes signed int arithmetic.
        return self.temporary(ty, f"({ctype})({unsigned})((uni_u64){a} {op} (uni_u64){b})")

    def volatile_store(self, n):
        """ptr.write_volatile in a freestanding build: one volatile store.

        The checker's tree is assert(1 / ((address - address) + value * 0) == 0);
        its operands are taken from there so the hosted trap is never emitted.
        """
        divisor = n.children[1].children[0].children[1]
        pointer = divisor.children[0].children[0].children[0]
        value = divisor.children[1].children[0].children[0]
        address, stored = self.expr(pointer), self.expr(value)
        self.line(f"*(volatile {self.ctype(self.ty(value))} *)(__UINTPTR_TYPE__)({address}) = {stored};")
        return "0"
    def failure(self, result, ty, message):
        """The statement that makes a builtin's result a failure: the code of its enum."""
        return f"{result}.failed = {failure_code(self.ir.records, ty, message)}u;"
    def runtime_failure(self, result, ty, name, call):
        """Store the code that the message of a runtime function stands for; an empty one is a success."""
        # The first byte tells the messages of one builtin apart (BUILTIN_FAILURES).
        error = self.temporary(Ty("str"), call)
        first, *others = BUILTIN_FAILURES[name][2]
        code = str(failure_code(self.ir.records, ty, first))
        for message in others: code = f"{error}.data[0]=={ord(message[0])} ? {failure_code(self.ir.records, ty, message)} : {code}"
        self.line(f"{result}.failed=!{error}.len ? 0 : {code};")
    def call(self, n):
        if n.attrs.get("volatile_access") == "write" and self.profile == "freestanding":
            return self.volatile_store(n)
        ty = self.ty(n)
        if n.attrs.get("indirect"):
            callee, *args = n.children
            target = self.expr(callee)
            values = [self.adapt(self.expr(arg), self.ty(arg), want) for arg, want in zip(args, self.ty(callee).args)]
            return self.temporary(ty, f"{target}({', '.join(values)})")
        name, args = self.ir.call_parts(n)
        if name == "view": return self.borrow(args[0])
        if name in {"os.args", "os.env"}:
            authority = self.place(args[0].children[0])
            result=self.temporary(ty,f"({self.ctype(ty)}){{0}}")
            if name == "os.args":
                call=f"uni_os_args({authority},&{result}.value.data,&{result}.value.len)"
            else:
                key=self.expr(args[1])
                call=f"uni_os_env({authority},(const uni_u8 *)({key}).data,(uni_u32){self.length(key,self.ty(args[1]))},&{result}.value.data,&{result}.value.len)"
            self.runtime_failure(result, ty, name, call)
            self.line(f"{result}.value.capacity={result}.value.len;")
            return result
        if name in {"read_stdin", "allocator_read_stdin", "allocator_read_file"}:
            # read_stdin is the read into the system heap (ir/allocator_lowering.py).
            if name == "read_stdin": reader="uni_read_all("
            elif name == "allocator_read_file":
                self.uses_files = True
                reader=f"uni_read_file_from({self.place(args[0].children[0])},{self.expr(args[1])},"
            else: reader=f"uni_read_all_from({self.place(args[0].children[0])},"
            result=self.temporary(ty,f"({self.ctype(ty)}){{0}}")
            # The read loops fail with "input read failed" or "allocation
            # failed" and nothing else, so the first byte tells which.
            failed, too_large = (cause.attrs["tag"] for cause in args[-2:])
            error=self.temporary(Ty("str"), f"{reader}&{result}.value.data,&{result}.value.len)")
            self.line(f"{result}.failed=!{error}.len ? 0 : {error}.data[0]=='i' ? {failed} : {too_large};")
            self.line(f"{result}.value.capacity={result}.value.len;")
            return result
        if name == "host_random_fill":
            into=self.expr(args[0].children[0]); length=self.length(into,self.ty(args[0].children[0]))
            return self.temporary(ty, f"uni_random_fill({into}.data,{length})")
        if name == "host_process_pipeline":
            self.uses_files = self.uses_process = self._body_uses_process = True
            params = []
            for arg in args[:3]:
                value = self.expr(arg)
                params.extend((f"{value}.data", str(self.length(value, self.ty(arg)))))
            target = args[3].children[0]
            into = self.place(target)
            params.extend((f"{into}.data", str(self.length(into, self.ty(target)))))
            return self.temporary(ty, f"uni_process_pipeline({','.join(params)})")
        if name == "host_process_inherit":
            self.uses_files = self.uses_process = self._body_uses_process = True
            words = self.expr(args[0])
            return self.temporary(ty, f"uni_process_inherit({words}.data,{self.length(words, self.ty(args[0]))})")
        if name in {"host_process_start", "host_process_stop", "host_process_wait_any"}:
            self.uses_files = self.uses_process = self._body_uses_process = True
            words=[self.expr(args[0])] if name == "host_process_start" else []
            target=args[-1].children[0]; into=self.expr(target)
            params=[f"{into}.data",str(self.length(into,self.ty(target)))]
            if words: params[:0]=[f"{words[0]}.data",str(self.length(words[0],self.ty(args[0])))]
            return self.temporary(ty, f"uni_{name[5:]}({','.join(params)})")
        if name == "host_process_run":
            self.uses_files = self.uses_process = self._body_uses_process = True
            words=self.expr(args[0]); into=self.place(args[1].children[0])
            return self.temporary(ty, f"uni_process_run({words}.data,{self.length(words,self.ty(args[0]))},{into}.data,{self.length(into,self.ty(args[1].children[0]))})")
        # The captured output of a child is an open file (c_process_runtime.h).
        if name == "host_process_read":
            into=self.expr(args[1].children[0])
            return self.temporary(ty, f"uni_file_read_some({self.expr(args[0])},{into}.data,{self.length(into,self.ty(args[1].children[0]))})")
        if name == "host_process_close": name = "host_file_close"
        if name == HOST_NETWORK_LISTEN:
            # The header is chosen by this call's name in the bodies (listener_runtime).
            self.uses_network = self._body_uses_network = True
            return self.temporary(ty, f"{LISTEN_CALL}{self.expr(args[0])})")
        if name in HOST_NETWORK_SERVE:
            self.uses_network = self._body_uses_network = True
            params = []
            for arg in args:
                # What is written has to be the storage itself, not a copy of an array.
                changed = arg.kind == "prefix" and arg.value == "mut"
                data = arg.children[0] if changed else arg
                value = self.place(data) if changed else self.expr(data)
                params.append(f"{value}.data,{self.length(value, self.ty(data))}" if self.ty(data).name in {"slice", "buffer", "array"} else value)
            return self.temporary(ty, f"uni_{name[5:]}({','.join(params)})")
        if name in HOST_NETWORK_GRANT_INTRINSICS:
            self.uses_network = self._body_uses_network = True
            handle = self.expr(args[0])
            params = handle
            if name == "host_net_grant_wait":
                params += f",{self.expr(args[1])}"
            elif len(args) == 2:
                data = args[1].children[0] if name.endswith("_read") else args[1]
                value = self.expr(data)
                params += f",{value}.data,{self.length(value, self.ty(data))}"
            return self.temporary(ty, f"uni_{name[5:]}({params})")
        if name in {"host_net_read_cancel", "host_net_write_cancel", "host_net_take", "host_net_read", "host_net_write", "host_net_close"}:
            self.uses_network = self._body_uses_network = True
            if name == "host_net_take":
                return self.temporary(ty, "uni_net_take()")
            if name == "host_net_close":
                return self.temporary(ty, f"uni_net_close({self.expr(args[0])})")
            data = args[0].children[0] if name in {"host_net_read", "host_net_read_cancel"} else args[0]
            value = self.expr(data)
            cancel = f",{self.expr(args[1])}" if len(args) == 2 else ""
            return self.temporary(ty, f"uni_{name[5:]}({value}.data,{self.length(value, self.ty(data))}{cancel})")
        if name in HOST_CANCELLABLE_IO:
            if name == "host_stdin_read_cancel":
                data = args[0].children[0]
                value = self.expr(data)
                length = self.length(value, self.ty(data))
                params = f"{value}.data,(uni_u32)({length}>(1ULL<<30) ? (1ULL<<30) : {length})"
            else:
                handle = self.expr(args[0])
                reading = name in {"host_file_read_cancel", "host_file_read_at_cancel"}
                data = args[1].children[0] if reading else args[1]
                value = self.expr(data)
                length = self.length(value, self.ty(data))
                if name == "host_stream_write_cancel":
                    length = f"(uni_u32){length}"
                else:
                    self.uses_files = True
                params = f"{handle},{value}.data,{length}"
                if name == "host_file_read_at_cancel":
                    self.reads_at = True
                    params += f",{self.expr(args[2])}"
            token = self.expr(args[-1])
            return self.temporary(ty, f"uni_{name[5:]}({params},{token})")
        if name in HOST_FILE_INTRINSICS:
            if name != "host_stdin_read": self.uses_files = True
            if name.startswith("host_dir_"): self.uses_dirs = True
            if name == "host_path_open":
                path=self.expr(args[0]); directory=self.expr(args[1])
                call=f"uni_path_open({path}.data,{self.length(path,self.ty(args[0]))},{directory})"
            elif name in {"host_dir_create", "host_dir_change"}:
                handle=self.expr(args[0]); path=self.expr(args[1]); how=self.expr(args[2])
                call=f"uni_{name[5:]}({handle},{path}.data,{self.length(path,self.ty(args[1]))},{how})"
            elif name == "host_dir_rename":
                handle=self.expr(args[0]); old=self.expr(args[1]); new=self.expr(args[2])
                call=(f"uni_dir_rename({handle},{old}.data,{self.length(old,self.ty(args[1]))},"
                      f"{new}.data,{self.length(new,self.ty(args[2]))})")
            elif name in {"host_dir_mode", "host_dir_lock"}:
                handle=self.expr(args[0]); path=self.expr(args[1])
                call=f"uni_{name[5:]}({handle},{path}.data,{self.length(path,self.ty(args[1]))})"
            elif name in {"host_dir_open", "host_dir_open_file"}:
                handle=self.expr(args[0]); path=self.expr(args[1])
                call=f"uni_dir_open({handle},{path}.data,{self.length(path,self.ty(args[1]))},{int(name == 'host_dir_open')})"
            elif name == "host_file_modified_ns":
                self.uses_file_time = True
                handle=self.expr(args[0]); into=self.expr(args[1].children[0])
                call=f"uni_file_modified({handle},{into}.data,{self.length(into,self.ty(args[1].children[0]))})"
            elif name in {"host_file_read", "host_dir_list"}:
                handle=self.expr(args[0]); into=self.expr(args[1].children[0])
                call=f"{'uni_dir_list' if name == 'host_dir_list' else 'uni_file_read_some'}({handle},{into}.data,{self.length(into,self.ty(args[1].children[0]))})"
            elif name == "host_file_read_at":
                self.reads_at = True
                handle=self.expr(args[0]); into=self.expr(args[1].children[0]); at=self.expr(args[2])
                call=f"uni_file_read_at({handle},{into}.data,{self.length(into,self.ty(args[1].children[0]))},{at})"
            elif name == "host_stdin_read":
                into=self.expr(args[0].children[0]); length=self.length(into,self.ty(args[0].children[0]))
                call=f"uni_input({into}.data,(uni_u32)({length}>(1ULL<<30) ? (1ULL<<30) : {length}))"
            elif name == "host_file_writeback":
                handle, offset, length = self.eager(args)
                call=f"uni_file_writeback({handle},{offset},{length})"
            elif name == "host_file_truncate":
                call=f"uni_file_truncate({self.expr(args[0])},{self.expr(args[1])})"
            elif name == "host_file_write":
                handle=self.expr(args[0]); data=self.expr(args[1])
                call=f"uni_file_output({handle},{data}.data,{self.length(data,self.ty(args[1]))})"
            else:
                call=f"uni_{name[5:]}({self.expr(args[0])})"
            return self.temporary(ty, call)

        if name in {"write_stdout", "write_stderr"}:
            writer = "uni_output" if name == "write_stdout" else "uni_error_output"
            value=self.expr(args[0]); result=self.temporary(ty,f"({self.ctype(ty)}){{0}}")
            self.line(f"if ({writer}({value}.data,(uni_u32){self.length(value,self.ty(args[0]))})) {{ {self.failure(result, ty, 'output write failed')} }}")
            return result
        if name == "native_allocator":
            symbol = n.attrs["native_provider_symbol"]
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"{result}.value = uni_provider_open(&uni_native_provider_runtime, &{symbol});")
            self.line(f"if (!{result}.value) {{ {self.failure(result, ty, 'allocation failed')} }}")
            return result
        if name == "arena":
            capacity = self.expr(args[0])
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"{result}.value = uni_arena_create({capacity});")
            self.line(f"if (!{result}.value) {{ if ({capacity}) {{ {self.failure(result, ty, 'allocation failed')} }} else {{ {self.failure(result, ty, 'invalid arena size')} }} }}")
            return result
        if name in {"arena_remaining", "arena_reset"}:
            arena = self.place(args[0].children[0])
            return self.temporary(ty, f"uni_{name}({arena})")
        if name == "arena_from_address":
            base, count = self.expr(args[0]), self.expr(args[1])
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            if self.profile == "freestanding":
                self.line(f"{result}.value=uni_arena_from_slice((unsigned char *)(__UINTPTR_TYPE__)({base}), {count});")
            else:
                self.line(f"(void){base}; (void){count};")
            self.line(f"if (!{result}.value) {{ {self.failure(result, ty, 'allocation failed')} }}")
            return result
        if name == "arena_from_slice":
            backing = args[0].children[0]
            pointer = self.byte_storage(backing)
            if pointer is None: self.fail(backing, "Fixed arena backing lacks aligned raw storage")
            count = self.ty(backing).size
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"{result}.value=uni_arena_from_slice({pointer}, {count}ULL);")
            error = 'invalid arena size' if count == 0 else 'allocation failed'
            self.line(f"if (!{result}.value) {{ {self.failure(result, ty, error)} }}")
            return result
        if name == "system_allocator": return self.temporary(ty, "0")
        if name == "allocator_of":
            domain = "uni_allocation_authority" if self.provider_enabled else "uni_allocation_domain"
            owner = args[0].children[0]
            data = self.block_of(f"{self.place(owner)}.data", self.heap_alignment(self.ty(owner)))
            return self.temporary(ty, f"{domain}({data})")
        if name in {"arena_reserve", "allocator_reserve", "allocator_slab_reserve"}:
            arena = self.place(args[0].children[0])
            capacity = self.expr(args[2])
            element = self.ctype(ty.elem.elem)
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"if ({capacity} <= UNI_ALLOCATION_LIMIT / sizeof({element}))")
            allocate = "uni_arena_allocate" if name == "arena_reserve" else "uni_allocate_from"
            alignment = self.heap_alignment(ty.elem)
            size = f"{capacity} * sizeof({element})"
            if alignment:
                # The system allocator gives nothing for an empty request, an arena a header.
                size = f"{size} + {alignment}" if name == "arena_reserve" else f"(({arena} || {capacity}) ? {size} + {alignment} : 0)"
            self.line(f"    {result}.value.data={self.aligned_block(f'{allocate}({arena}, {size})', alignment)};")
            empty = f" || (!{arena} && !{capacity})" if name.startswith("allocator_") else ""
            self.line(f"if (!({result}.value.data{empty})) {{ {self.failure(result, ty, 'allocation failed')} }}")
            self.line(f"else {{ {result}.value.capacity={capacity}; }}")
            return result
        if name == "identity_token":
            token = self.temporary(ty, "uni_identity_token()")
            self.line(f"if (!{token}) {self.trap('R009', 'Identity token space exhausted')};")
            return token
        if name == "__time_monotonic_ns":
            return self.temporary(ty, "uni_monotonic_ns()")
        if name == "__time_wall_ns":
            return self.temporary(ty, "uni_wall_ns()")
        if name == "__time_sleep_ns":
            self.line(f"uni_sleep_ns({self.expr(args[0])});")
            return "0"
        if name == "live_allocations":
            return self.temporary(ty, self.live_count())
        if name in {"byte_builder.with_capacity_in", "allocator_byte_builder_with_capacity"}:
            arena = self.place(args[0].children[0])
            capacity = self.expr(args[1])
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            allocate = "uni_allocate_from" if name == "allocator_byte_builder_with_capacity" else "uni_arena_allocate"
            self.line(f"if ({capacity} <= UNI_ALLOCATION_LIMIT) {result}.value.data={allocate}({arena}, {capacity});")
            empty = f" || (!{arena} && !{capacity})" if name.startswith("allocator_") else ""
            self.line(f"if (!({result}.value.data{empty})) {{ {self.failure(result, ty, 'allocation failed')} }}")
            self.line(f"else {{ {result}.value.capacity={capacity}; }}")
            return result
        if name == "byte_builder.with_capacity":
            return self.make_byte_builder(ty, args[0])
        if name in {"byte_builder.reserve", "byte_builder.append_slice"}:
            return self.extend_byte_builder(ty, args[0].children[0], args[1],
                                       append=name == "byte_builder.append_slice")
        if name == "byte_builder.clear":
            value = self.place(args[0].children[0])
            self.line(f"({value}).len = 0;")
            return "0"
        if name == "byte_builder.into_bytes":
            return self.finish_byte_builder(ty, args[0])
        if name in {"byte_builder.len", "byte_builder.capacity"}:
            value = self.base_place(args[0])
            field = "len" if name == "byte_builder.len" else "capacity"
            return self.temporary(ty, f"({value}).{field}")
        if name == "buffer.capacity":
            buffer = self.base_place(args[0])
            return self.temporary(ty, f"({buffer}).capacity")
        if name == "closure_env_address":
            buffer = self.base_place(args[0])
            return self.temporary(ty, f"(void *)({buffer}).data")
        if name == "closure_env_read":
            if "dyn_table" in n.attrs:
                # Static storage keeps the table alive when the view maker returns.
                table = self.fresh("dyn_table")
                entries = ", ".join(f".f_{field}={self.function_symbols[ref.value]}"
                                    for field, ref in args[0].attrs["fields"].items())
                self.line(f"static const {self.ctype(self.ty(args[0]))} {table} = {{{entries}}};")
                return self.temporary(ty, f"(void *)&{table}")
            # void * converts to the environment record pointer implicitly.
            return self.temporary(ty, f"(void *)({self.expr(args[0])})")
        if name in {"buffer.reserve", "slab_reserve"}:
            return self.reserve_buffer(ty, args[1])
        if name == "slab_push":
            return self.push_buffer(ty, args[0].children[0], args[1], full="slab full")
        if name == "slab_clear":
            self.line(f"({self.place(args[0].children[0])}).len = 0;")
            return "0"
        if name == "buffer.push":
            return self.push_buffer(ty, args[0].children[0], args[1])
        if name == "buffer.pop":
            return self.pop_buffer(ty, args[0].children[0])
        if name == "buffer.replace":
            return self.take_buffer_slot(ty, args[0].children[0], args[1], args[2])
        if name == "buffer.swap_remove":
            return self.take_buffer_slot(ty, args[0].children[0], args[1])
        if name == "buffer.swap":
            return self.swap_buffer_slots(args[0].children[0], args[1], args[2])
        if name == "bytes_move":
            view = args[0].children[0]
            into = self.temporary(Ty("slice", Ty("u8")), self.borrow(view))
            start, end, to = [self.temporary(Ty("usize"), value) for value in self.eager(args[1:])]
            self.line(f"if ({end} > {into}.len || {start} > {end} || {to} > {into}.len - ({end} - {start})) {self.trap('R004', 'Range is outside its backing storage')};")
            self.line(f"uni_move({into}.data + {to}, {into}.data + {start}, {end} - {start});")
            return "0"
        if name == "store_little_endian":
            into = self.temporary(Ty("slice", Ty("u8")), self.borrow(args[0].children[0]))
            element = self.ty(args[3])
            at, value = self.eager(args[2:])
            at, word = self.temporary(Ty("u64"), f"(uni_u64)({at})"), self.temporary(element, value)
            width = INTEGER_TYPES[element.name].bits // 8
            self.word_bounds(into, at, width)
            self.little_endian(word, element)
            self.line(f"__builtin_memcpy({into}.data + {at}, &{word}, {width});")
            return "0"
        if name == "buffer.grow":
            return self.grow_buffer(ty, args[0].children[0], args[1])
        if name == "buffer.append":
            return self.append_buffer(ty, args[0].children[0], args[1])
        if name == "buffer.extend":
            return self.extend_buffer(ty, args[0].children[0], args[1], args[2])
        if name == "buffer.truncate":
            return self.truncate_buffer(args[0].children[0], args[1])
        if name in {"buffer", "buffer.fill", "clone", "allocator_buffer", "allocator_buffer_fill", "allocator_clone"}:
            element = ty.elem.elem
            i = self.fresh("alloc")
            provider = None
            if name.startswith("allocator_"):
                # allocator_buffer_fill names buffer.fill
                provider, args, name = self.place(args[0].children[0]), args[1:], name.removeprefix("allocator_").replace("buffer_", "buffer.", 1)
            if name == "clone":
                source = self.expr(args[0])
                length = self.temporary(Ty("usize"), f"{source}.len")
                initial = f"{source}.data[{i}]"
            elif name == "buffer.fill":
                length, initial = self.eager(args)
            else:
                length, initial = self.expr(args[1]), "0"
            result=self.temporary(ty,f"({self.ctype(ty)}){{0}}")
            self.line(f"if ({length} > UNI_ALLOCATION_LIMIT / sizeof({self.ctype(element)})) {{")
            self.indent+=1; self.line(f"{self.failure(result, ty, 'allocation failed')}")
            self.indent-=1; self.line("} else {"); self.indent+=1
            self.line(f"{result}.value.len={length}; {result}.value.capacity={length};")
            allocate = f"uni_allocate_from({provider}, " if provider else "uni_allocate("
            alignment = self.heap_alignment(ty.elem)
            size = f"{length} * sizeof({self.ctype(element)})"
            if alignment:
                wanted = f"({provider} || {length})" if provider else length
                size = f"({wanted} ? {size} + {alignment} : 0)"
            self.line(f"{result}.value.data={self.aligned_block(f'{allocate}{size})', alignment)};")
            # An arena charges a header even for an empty block, so that growth stays in it.
            needed = f"({provider} || {length})" if provider else length
            self.line(f"if ({needed} && !{result}.value.data) {{ {self.failure(result, ty, 'allocation failed')} }}")
            self.line("else {"); self.indent+=1
            loop = f"for (uni_u64 {i}=0; {i}<{length}; ++{i}) {result}.value.data[{i}]={initial};"
            if name == "clone":
                # A loop on Wasm too: a call here made log_summary 7% slower under Wasmtime.
                self.line(loop)
            else:
                self.fill_loop(f"{result}.value.data", length, initial, element, args[-1] if name == "buffer.fill" else None, loop)
            self.indent-=1; self.line("}"); self.indent-=1; self.line("}")
            return result
        if name == "int.convert":
            # Adding zero in the exact integers leaves the target's range exactly when the value does.
            value = self.expr(args[1])
            result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
            self.line(f"if (__builtin_add_overflow({value}, 0, &{result}.value)) "
                      f"{{ {self.failure(result, ty, 'integer overflow')} }}")
            return result
        if name == "int.truncate":
            return self.temporary(ty, f"({self.ctype(ty)})(uni_u{INTEGER_TYPES[ty.name].bits})({self.expr(args[1])})")
        if name in NUMERIC_INTRINSICS: return self.numeric_intrinsic(name, self.eager(args), ty, args)
        if name in {"f64_to_bits", "f32_to_bits", "f64_from_bits", "f32_from_bits"}:
            (value,) = self.eager(args)
            source = self.ctype(self.ty(args[0]))
            word = self.temporary(ty, "0")
            self.line(f"{{ {source} uni_bits_source = {value}; __builtin_memcpy(&{word}, &uni_bits_source, sizeof(uni_bits_source)); }}")
            return word
        if name == "bytes_find":
            source, byte, start = self.eager(args)
            source = self.temporary(self.ty(args[0]), source)
            return self.temporary(ty, f"uni_find(({source}).data, ({source}).len, {byte}, {start})")
        if name == "load_little_endian":
            width = INTEGER_TYPES[ty.name].bits // 8
            source, at = self.eager([args[0], args[2]])
            source, at = self.temporary(self.ty(args[0]), source), self.temporary(Ty("u64"), f"(uni_u64)({at})")
            self.word_bounds(source, at, width)
            word = self.temporary(ty, "0")
            self.line(f"__builtin_memcpy(&{word}, ({source}).data + {at}, {width});")
            self.little_endian(word, ty)
            return word
        if name in {"print", "assert", "assert_equal", "fail"}:
            values = self.eager(args)
            if name == "print":
                if self.concurrent: self.line("UNI_PRINT_LOCK();")
                for i,(v,a) in enumerate(zip(values,args)):
                    if i: self.line(f"uni_write({self.text(' ')});")
                    self.print_value(v, self.ty(a))
                self.line(f"uni_write({self.text(chr(10))});")
                if self.concurrent: self.line("UNI_PRINT_UNLOCK();")
                return "0"
            if name in {"assert", "assert_equal"}:
                cond = values[0] if name == "assert" else self.equal_values(values[0],self.ty(args[0]),values[1],self.ty(args[1]))
                self.line(f"if (!({cond})) {self.trap('R010', 'Assertion failed')};")
                return "0"
            if name == "fail":
                self.mark_failure_path()
                code = self.included_code(n, values[0] + ".tag")
                data = ""
                if carries_data(self.ir.records, self.ty(args[0])):
                    data = f", .data={c_error_data.packed(self, values[0], self.ty(args[0]), args[0].attrs['tag'] if args[0].kind == 'variant' else None)}"
                result = self.temporary(ty, f"({self.ctype(ty)}){{.failed={code}{data}}}")
                if " + " in code: self.line(f"UNI_ASSUME({result}.failed != 0);")  # as a try maps it
                return result
        foreign = name in self.foreign_functions
        fn = self.foreign_functions[name] if foreign else self.ir.functions[name]
        if (self._native_simd and self._native_simd_int and not foreign and "__count__ct_" in name
                and len(args) == 1 and not self.audit_ir and not self.debug_lines and not self.no_trap):
            from crank_lang.backends.c.simd_count import emit_count
            if (value := emit_count(self, n)) is not None:
                return value
        parameters = [Parameter(p.attrs["type"], p.attrs["mutable"], p.attrs.get("readonly", False)) for p in fn.attrs["params"]]
        actuals = [arg.children[0] if p.mutable else arg for p, arg in zip(parameters, args)]
        steps = plan_call((self.ty(arg) for arg in actuals), parameters, self.ir.records)
        if foreign:
            from dataclasses import replace
            captured = []
            for index, step in enumerate(steps):
                captured.append(step)
                if step.kind == StepKind.ADAPT:
                    # Scalar conversions and mutable slice descriptors are
                    # frozen before later foreign operands execute.
                    next_step = steps[index + 1] if index + 1 < len(steps) else None
                    already_captured = (next_step is not None
                                        and next_step.kind == StepKind.CAPTURE_VALUE
                                        and next_step.index == step.index)
                    if not already_captured:
                        captured.append(replace(step, kind=StepKind.CAPTURE_VALUE))
                elif step.kind == StepKind.BORROW and step.target_type is not None and step.target_type.name == "slice":
                    # BORROW of an existing slice can otherwise remain a live
                    # descriptor expression until INVOKE; capture it now.
                    captured.append(replace(step, kind=StepKind.CAPTURE_VALUE))
            steps = tuple(captured)
        if self.audit_ir:
            from crank_lang.ir import sequence_verify
            sequence_verify.call(self.bounds_audit_function, n, parameters, self.ir.records, steps, foreign)
        def invoke(values):
            if foreign:
                arguments = []
                for parameter, value in zip(parameters, values):
                    if parameter.ty.name == "slice":
                        from crank_lang.frontend.c_interop import c_type_name
                        element = c_type_name(parameter.ty.elem, None)
                        pointer = f"{element} *" if parameter.mutable else f"const {element} *"
                        arguments.extend((f"({pointer})({value}.data)",
                                          f"(size_t)({value}.len)"))
                    else:
                        arguments.append(value)
                self.line("uni_foreign_depth++;")
                from crank_lang.frontend.c_interop import import_name
                result = self.temporary(ty, f"{import_name(fn)}({', '.join(arguments)})")
                self.line("uni_foreign_depth--;")
                return result
            values = [self.passed_argument(fn, p, value) for p, value in zip(fn.attrs["params"], values)]
            cap = fn.attrs.get("using")
            if cap: values.append(next(v for c,v in reversed(self.caps) if c == cap))
            return self.temporary(ty, self.internal_call(name, f"{self.function_symbols[name]}({', '.join(values)})"))
        return self.sequence(steps, actuals, invoke=invoke)[0]
    def make_byte_builder(self, ty, count):
        capacity = self.expr(count)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        self.line(f"if ({capacity}) {{")
        self.indent += 1
        self.line(f"{result}.value.data = uni_allocate({capacity});")
        self.line(f"if ({result}.value.data) {{ {result}.value.capacity = {capacity}; }}")
        self.line(f"else {{ {self.failure(result, ty, 'allocation failed')} }}")
        self.indent -= 1
        self.line("}")
        return result
    def extend_byte_builder(self, ty, destination, operand, *, append):
        buffer = self.capture_place(self.place(destination), self.ty(destination), "byte_builder")
        if append:
            source = self.borrow(operand)
            additional = f"{source}.len"
        else:
            additional = self.expr(operand)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        failure = f"{self.failure(result, ty, 'allocation failed')}"
        self.line(f"if ({additional} > UNI_ALLOCATION_LIMIT - {buffer}.len) {{ {failure} }}")
        self.line(f"else if ({additional}) {{")
        self.indent += 1
        needed = self.temporary(Ty("usize"), f"{buffer}.len + {additional}")
        capacity = self.temporary(Ty("usize"), f"{buffer}.capacity")
        old = self.fresh("old")
        data = self.fresh("data")
        self.line(f"uni_u8 *{old} = {buffer}.data;")
        self.line(f"uni_u8 *{data} = {old};")
        growing = self.temporary(BOOL, f"{needed} > {capacity}")
        self.line(f"if ({growing}) {{")
        self.indent += 1
        self.line(f"if (!{capacity}) {capacity} = 8;")
        self.line(f"else if ({capacity} <= UNI_ALLOCATION_LIMIT / 2) {capacity} *= 2;")
        self.line(f"if ({capacity} < {needed}) {capacity} = {needed};")
        allocation = f"uni_allocate_like({old}, {capacity})" if self.arena_enabled else f"uni_allocate({capacity})"
        self.line(f"{data} = {allocation};")
        self.line(f"if (!{data} && {capacity} != {needed}) {{")
        self.indent += 1
        self.line(f"{capacity} = {needed};")
        self.line(f"{data} = {allocation};")
        self.indent -= 1
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.line(f"if (!{data}) {{ {failure} }}")
        self.line("else {")
        self.indent += 1
        self.line(f"if ({growing} && {buffer}.len) memcpy({data}, {old}, {buffer}.len);")
        if append:
            self.copy_bytes(f"{data} + {buffer}.len", f"{source}.data", additional)
        self.line(f"if ({growing}) {{ {buffer}.data = {data}; {buffer}.capacity = {capacity}; }}")
        if append:
            self.line(f"{buffer}.len = {needed};")
        self.line(f"if ({growing}) uni_release({old});")
        self.indent -= 1
        self.line("}")
        self.indent -= 1
        self.line("}")
        return result
    def finish_byte_builder(self, ty, operand):
        source = self.expr(operand)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        domain = "uni_allocation_authority" if self.provider_enabled else "uni_allocation_domain"
        keep = f"{source}.len || {domain}({source}.data)" if self.arena_enabled else f"{source}.len"
        self.line(f"if ({keep}) {{ {result}.data = {source}.data; {result}.len = {source}.len; {result}.capacity = {source}.len; }}")
        self.line(f"else uni_release({source}.data);")
        self.clear(source, self.ty(operand))
        return result
    def reserve_buffer(self, ty, count):
        length = self.expr(count)
        element = self.ctype(ty.elem.elem)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        self.line(f"if ({length}) {{")
        self.indent += 1
        self.line(f"if ({length} <= UNI_ALLOCATION_LIMIT / sizeof({element}))")
        alignment = self.heap_alignment(ty.elem)
        size = f"{length} * sizeof({element})" + (f" + {alignment}" if alignment else "")
        self.line(f"    {result}.value.data = {self.aligned_block(f'uni_allocate({size})', alignment)};")
        self.line(f"if ({result}.value.data) {{ {result}.value.capacity = {length}; }}")
        self.line(f"else {{ {self.failure(result, ty, 'allocation failed')} }}")
        self.indent -= 1
        self.line("}")
        return result
    def enlarge_buffer(self, buffer, element, needed):
        """Give buffer room for needed elements and open the block that runs when there is none."""
        buffer_type = Ty("buffer", element)
        alignment = self.heap_alignment(buffer_type)
        if not alignment:
            self.line(f"if (!uni_enlarge(&{buffer}, {needed}, sizeof({self.ctype(element)}))) {{")
            return
        # uni_enlarge knows no alignment: this follows its steps with an aligned block.
        ctype = self.ctype(element)
        limit = f"(UNI_ALLOCATION_LIMIT / sizeof({ctype}))"
        grown, wider, fresh = self.fresh("grown"), self.fresh("wider"), self.fresh("fresh")
        self.line(f"int {grown} = 0;")
        self.line(f"if ({needed} <= {limit}) {{")
        self.indent += 1
        self.line(f"uni_u64 {wider} = {buffer}.capacity <= {limit} / 2 ? {buffer}.capacity * 2 : {limit};")
        self.line(f"{ctype} *{fresh} = {wider} > {needed} ? {self.buffer_allocation(buffer, wider, ctype, buffer_type)} : 0;")
        self.line(f"if (!{fresh}) {{ {wider} = {needed}; {fresh} = {self.buffer_allocation(buffer, needed, ctype, buffer_type)}; }}")
        self.line(f"if ({fresh}) {{")
        self.line(f"    if ({buffer}.len) memcpy({fresh}, {buffer}.data, {buffer}.len * sizeof({ctype}));")
        self.line(f"    uni_release({self.block_of(f'{buffer}.data', alignment)});")
        self.line(f"    {buffer}.data = {fresh}; {buffer}.capacity = {wider}; {grown} = 1;")
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.line(f"if (!{grown}) {{")
    def push_buffer(self, ty, destination, item, full="allocation failed"):
        buffer = self.fresh("buffer")
        place = self.place(destination)
        self.line(f"{self.ctype(self.ty(destination))} *{buffer} = &({place});")
        offered = self.expr(item)
        element = self.ty(item)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        self.line(f"if ({buffer}->len == {buffer}->capacity) {{")
        self.indent += 1
        if full != "slab full":
            self.enlarge_buffer(f"(*{buffer})", self.ty(destination).elem, f"{buffer}->len + 1")
            self.indent += 1
        self.destroy(offered, element)
        self.clear(offered, element)
        self.line(f"{self.failure(result, ty, full)}")
        self.indent -= 1
        if full != "slab full":
            self.line("}")
            self.indent -= 1
            self.line("}")
            self.line(f"if (!{result}.failed) {{")
        else: self.line("} else {")
        self.indent += 1
        length = f"{buffer}->len"
        if full == "slab full":
            # One read serves the store, the id and the increment; the store
            # could otherwise alias the length. Measured slower for buffer.push.
            length = self.temporary(Ty("usize"), length)
            # Both reserve paths cap capacity at UNI_ALLOCATION_LIMIT / sizeof(T).
            # A slab never grows, so on success the old length is below that
            # limit. Clang can reuse it when the u32 id widens back to usize.
            self.line("#ifndef __wasm__")
            self.line(f"UNI_ASSUME({length} < UNI_ALLOCATION_LIMIT);")
            self.line("#endif")
        self.line(f"{buffer}->data[{length}] = {offered};")
        self.clear(offered, element)
        if ty.elem != VOID:
            self.line(f"{result}.value = ({self.ctype(ty.elem)}){length};")
        self.line(f"{buffer}->len = {length} + 1;" if full == "slab full" else f"++{buffer}->len;")
        self.indent -= 1
        self.line("}")
        return result
    def pop_buffer(self, ty, destination):
        buffer = self.capture_place(self.place(destination), self.ty(destination), "buffer")
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        self.line(f"if ({buffer}.len == 0) {{")
        self.indent += 1
        self.line(f"{self.failure(result, ty, 'buffer empty')}")
        self.indent -= 1
        self.line("} else {")
        self.indent += 1
        index = self.temporary(Ty("usize"), f"{buffer}.len - 1")
        element = f"{buffer}.data[{index}]"
        self.line(f"{result}.value = {element};")
        self.clear(element, ty.elem)
        self.line(f"{buffer}.len = {index};")
        self.indent -= 1
        self.line("}")
        return result
    def take_buffer_slot(self, ty, destination, index, item=None):
        buffer = self.capture_place(self.place(destination), self.ty(destination), "buffer")
        position = self.expr(index)
        offered = self.expr(item) if item is not None else None
        # Operands, including a potentially fallible offered value, precede the check.
        self.line(f"if ({position} >= {buffer}.len) {self.trap('R004', 'Index is outside its buffer')};")
        slot = f"{buffer}.data[{position}]"
        result = self.temporary(ty, slot)
        if offered is not None:
            self.line(f"{slot} = {offered};")
            self.clear(offered, ty)
        else:
            last = self.temporary(Ty("usize"), f"{buffer}.len - 1")
            tail = f"{buffer}.data[{last}]"
            self.line(f"if ({position} != {last}) {slot} = {tail};")
            self.line(f"{tail} = ({self.ctype(ty)}){{0}};")
            self.line(f"{buffer}.len = {last};")
        return result
    def swap_buffer_slots(self, destination, first, second):
        ty = self.ty(destination)
        buffer = self.capture_place(self.place(destination), ty, "buffer")
        a, b = self.eager([first, second])
        self.line(f"if ({a} >= {buffer}.len || {b} >= {buffer}.len) {self.trap('R004', 'Index is outside its buffer')};")
        held = self.fresh("held")
        self.line(f"{{ {self.ctype(ty.elem)} {held} = {buffer}.data[{a}]; {buffer}.data[{a}] = {buffer}.data[{b}]; {buffer}.data[{b}] = {held}; }}")
        return "0"
    def grow_buffer(self, ty, destination, count):
        buffer_type = self.ty(destination)
        buffer = self.capture_place(self.place(destination), buffer_type, "buffer")
        capacity = self.expr(count)
        element = self.ctype(buffer_type.elem)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        self.line(f"if ({capacity} > {buffer}.capacity) {{")
        self.indent += 1
        fresh = self.fresh("fresh")
        self.line(f"{element} *{fresh} = 0;")
        self.line(f"if ({capacity} <= UNI_ALLOCATION_LIMIT / sizeof({element}))")
        allocation = self.buffer_allocation(buffer, capacity, element, buffer_type)
        self.line(f"    {fresh} = {allocation};")
        self.line(f"if (!{fresh}) {{")
        self.indent += 1
        self.line(f"{self.failure(result, ty, 'allocation failed')}")
        self.indent -= 1
        self.line("} else {")
        self.indent += 1
        old = self.fresh("old")
        self.line(f"{element} *{old} = {buffer}.data;")
        self.line(f"if ({buffer}.len) memcpy({fresh}, {old}, {buffer}.len * sizeof({element}));")
        self.line(f"{buffer}.data = {fresh}; {buffer}.capacity = {capacity};")
        self.line(f"uni_release({self.block_of(old, self.heap_alignment(buffer_type))});")
        self.indent -= 1
        self.line("}")
        self.indent -= 1
        self.line("}")
        return result
    def truncate_buffer(self, destination, count):
        buffer = self.capture_place(self.place(destination), self.ty(destination), "buffer")
        length = self.temporary(Ty("usize"), self.expr(count))
        self.line(f"if ({length} > {buffer}.len) {self.trap('R004', 'Length is outside its buffer')};")
        self.line(f"{buffer}.len = {length};")
        return "0"
    def wasm_line(self, wasm, other):
        """One line for Wasm, where Clang links no C library and makes no call of a loop, and one for the rest."""
        for line in ("#ifdef __wasm__", wasm, "#else", other, "#endif"): self.line(line)
    def fill_loop(self, data, count, value, element, node, loop):
        """loop, which stores value count times from data on. On Wasm one uni_fill where every
        byte is the same: an element of one byte, or zero. Without a node the value is zero."""
        if element.name in INTEGER_TYPES and INTEGER_TYPES[element.name].bits == 8: byte = f"(uni_u8){value}"
        elif element.name in INTEGER_TYPES and (node is None or node.kind == "literal" and node.value == 0): byte = "0"
        else: return self.line(loop)
        self.wasm_line(f"uni_fill({data}, {byte}, {count} * sizeof({self.ctype(element)}));", loop)
    def extend_buffer(self, ty, destination, count, value):
        buffer_type = self.ty(destination)
        buffer = self.capture_place(self.place(destination), buffer_type, "buffer")
        value_node = value
        count, value = [self.temporary(self.ty(n), code) for n, code in zip((count, value), self.eager([count, value]))]
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        self.line(f"if ({count} > {buffer}.capacity - {buffer}.len) {{")
        self.indent += 1
        failure = self.failure(result, ty, "allocation failed")
        self.line(f"if ({count} > UNI_ALLOCATION_LIMIT) {{ {failure} }} else {{")
        self.indent += 1
        self.enlarge_buffer(buffer, buffer_type.elem, f"{buffer}.len + {count}")
        self.line(f"    {failure}")
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.indent -= 1
        self.line("}")
        index = self.fresh("index")
        self.line(f"if (!{result}.failed) {{")
        # Through a local pointer: a store through the buffer could change its own data pointer,
        # as far as the C compiler knows, so it would load that again for every element.
        self.line(f"    {self.ctype(buffer_type.elem)} *{index}_at = {buffer}.data + {buffer}.len;")
        self.fill_loop(f"{index}_at", count, value, buffer_type.elem, value_node,
                       f"    for (uni_u64 {index} = 0; {index} < {count}; ++{index}) {index}_at[{index}] = {value};")
        self.line(f"    {buffer}.len += {count};")
        self.line("}")
        return result
    aligned_records = None  # whether a record has an align(N) field, found at the first heap_alignment
    def heap_alignment(self, buffer_type):
        """The alignment above 16 that the heap block of a buffer type needs, or 0."""
        if self.aligned_records is None:
            from crank_lang.frontend.field_alignment import records_align_fields
            self.aligned_records = records_align_fields(self.ir.records)
        if not self.aligned_records or buffer_type.name != "buffer": return 0
        from crank_lang.frontend.field_alignment import heap_alignment
        return heap_alignment(buffer_type.elem, self.ir.records)
    @staticmethod
    def aligned_block(allocation, alignment):
        return f"uni_align_block({allocation}, {alignment})" if alignment else allocation
    @staticmethod
    def block_of(data, alignment):
        return f"uni_block_of({data})" if alignment else data
    def buffer_allocation(self, buffer, capacity, element, buffer_type):
        """A larger block for a growing buffer, in the domain of its present one."""
        alignment = self.heap_alignment(buffer_type)
        size = f"{capacity} * sizeof({element})" + (f" + {alignment}" if alignment else "")
        if self.arena_enabled: allocation = f"uni_allocate_like({self.block_of(f'{buffer}.data', alignment)}, {size})"
        else: allocation = f"uni_allocate({size})"
        return self.aligned_block(allocation, alignment)
    def copy_bytes(self, destination, source, count):
        """Copy count bytes; a short run moves as two overlapping words inline.

        Appended keys are mostly a few bytes, where a memcpy call costs more
        than the copy. The memcpy of the Wasm runtime moves short runs as words itself.
        """
        self.line("#ifdef __wasm__")
        self.line(f"memcpy({destination}, {source}, {count});")
        self.line("#else")
        self.line(f"{{ unsigned char *uni_cd = (unsigned char *)({destination}); const unsigned char *uni_cs = (const unsigned char *)({source}); __SIZE_TYPE__ uni_cn = (__SIZE_TYPE__)({count});")
        self.line("    if (uni_cn > 16) memcpy(uni_cd, uni_cs, uni_cn);")
        for width, word in ((8, "__UINT64_TYPE__"), (4, "__UINT32_TYPE__"), (2, "__UINT16_TYPE__")):
            self.line(f"    else if (uni_cn >= {width}) {{ {word} uni_a, uni_b; __builtin_memcpy(&uni_a, uni_cs, {width}); __builtin_memcpy(&uni_b, uni_cs + uni_cn - {width}, {width}); __builtin_memcpy(uni_cd, &uni_a, {width}); __builtin_memcpy(uni_cd + uni_cn - {width}, &uni_b, {width}); }}")
        self.line("    else if (uni_cn) uni_cd[0] = uni_cs[0];")
        self.line("}")
        self.line("#endif")
    def append_buffer(self, ty, destination, operand):
        buffer_type = self.ty(destination)
        buffer = self.capture_place(self.place(destination), buffer_type, "buffer")
        source = self.borrow(operand)
        element = self.ctype(buffer_type.elem)
        result = self.temporary(ty, f"({self.ctype(ty)}){{0}}")
        failure = f"{self.failure(result, ty, 'allocation failed')}"
        count = self.temporary(Ty("usize"), f"{source}.len")
        limit = f"(UNI_ALLOCATION_LIMIT / sizeof({element}))"
        # Clang Wasm measured fewer instructions with the overflow test first.
        self.line("#ifdef __wasm__")
        self.line(f"if ({count} > {limit} - {buffer}.len) {{ {failure} }}")
        self.line(f"else if ({count}) {{")
        self.indent += 1
        needed = self.temporary(Ty("usize"), f"{buffer}.len + {count}")
        self.line(f"if ({needed} > {buffer}.capacity) {{")
        self.indent += 1
        self.enlarge_buffer(buffer, buffer_type.elem, needed)
        self.line(f"    {failure}")
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.line(f"if (!{result}.failed) {{")
        self.line(f"    memcpy({buffer}.data + {buffer}.len, {source}.data, {count} * sizeof({element}));")
        self.line(f"    {buffer}.len = {needed};")
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.line("#else")
        # The capacity never passes the limit, so a count that fits the room needs no
        # overflow test: the common case is one comparison before the copy.
        self.line(f"if ({count} > {buffer}.capacity - {buffer}.len) {{")
        self.indent += 1
        self.line(f"if ({count} > {limit} - {buffer}.len) {{ {failure} }} else {{")
        self.indent += 1
        self.enlarge_buffer(buffer, buffer_type.elem, f"{buffer}.len + {count}")
        self.line(f"    {failure}")
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.indent -= 1
        self.line("}")
        self.line(f"if (!{result}.failed) {{")
        self.indent += 1
        self.copy_bytes(f"{buffer}.data + {buffer}.len", f"{source}.data", f"{count} * sizeof({element})")
        self.line(f"{buffer}.len += {count};")
        self.indent -= 1
        self.line("}")
        self.line("#endif")
        return result
    def tag_is(self, value, ty, tag):
        """A C test that the enum value holds the variant with this tag."""
        niche = niche_tag(self.ir.records[ty.name])
        if not niche: return f"({value}).tag == {tag}"
        return f"({value}).payload.v_{niche} {'!=' if tag == niche else '=='} {NICHE_EMPTY}u"
    def payload_check(self, source, ty, tags):
        tests = [f"!({self.tag_is(source, ty, tag)})" for tag in tags]
        self.line(f"if ({' && '.join(tests)}) {self.trap('R006', 'Invalid enum payload access')};")
    def variant_places(self, n, source):
        """[(C test, place)] of what an arm of several variants reads; the test of the last one is not needed.

        Variants that keep it behind fields of the same types share one entry: every payload
        starts at the same address, so there the place is the same.
        """
        enum, places = self.ty(n.children[0]), {}
        if n.attrs.get("tag_known") != "tested": self.payload_check(source, enum, [tag for tag, _ in n.attrs["layouts"]])
        for tag, field in n.attrs["layouts"]:
            payload = self.ir.records[enum.name].children[tag - 1].attrs["type"]
            tests, _ = places.setdefault(self.place_key(payload, field), ([], self.payload_field(source, tag, field)))
            tests.append(self.tag_is(source, enum, tag))
        return [(f"({' || '.join(tests)})", place) for tests, place in places.values()]
    def place_key(self, payload, field):
        """Equal for two payloads only if this field, or for None the whole payload, starts equally far in both."""
        if field is None: return ()
        before = []
        for held in self.ir.records[payload.name].children:
            if held.value == field: return (*before, held.attrs["type"]) if before else ()
            before.append(held.attrs["type"])
    @staticmethod
    def payload_field(source, tag, field):
        return f"({source}).payload.v_{tag}" + ("" if field is None else f".f_{field}")
    def take_shared(self, n):
        """Bind what every variant of an arm gives up, end the owners that its pattern drops, and empty the enum."""
        take = n.children[0]
        source, enum = self.place(take.children[0]), self.ty(take.children[0])
        layouts = take.attrs["layouts"]
        if take.attrs.get("tag_known") != "tested": self.payload_check(source, enum, [tag for tag, *_ in layouts])
        bound = [(b, self.fresh(b.value), b.attrs["resolved"]) for b in n.attrs["bindings"]]
        for _, name, ty in bound: self.line(f"{self.ctype(ty)} {name};")
        groups = {}
        for tag, payload, fields, dropped in layouts:
            held = self.ir.records[enum.name].children[tag - 1].attrs["type"]
            dropped = [(field, ty) for field, ty, _ in dropped if owns(ty, self.ir.records)]
            key = (tuple(self.place_key(held, field) for field in fields), tuple((self.place_key(held, field), ty) for field, ty in dropped))
            groups.setdefault(key, ([], tag, fields, dropped))[0].append(self.tag_is(source, enum, tag))
        for index, (tests, tag, fields, dropped) in enumerate(groups.values()):
            last = index == len(groups) - 1
            self.line(("else " if index else "") + ("{" if last else f"if ({' || '.join(tests)}) {{")); self.indent += 1
            for (_, name, ty), field in zip(bound, fields):
                test = " != 0" if ty == BOOL and self.c_bools else ""
                self.line(f"{name} = {self.payload_field(source, tag, field)}{test};")
            for field, ty in dropped: self.destroy(self.payload_field(source, tag, field), ty)
            self.indent -= 1; self.line("}")
        # The body need not read a name; an owner is read where it ends.
        unread = "".join(f"(void){name}; " for _, name, ty in bound if not owns(ty, self.ir.records))
        if unread: self.line(unread.rstrip())
        if n.attrs["owning"]:
            if take.attrs.get("payload_left"): self.zero(source, enum)  # still tracked (enum_lowering)
            else: self.clear(source, enum)
        for b, name, ty in bound:
            self.env[b.value] = name
            if owns(ty, self.ir.records): self.scopes.current.add_owner(name, ty)
    def clear(self, value, ty):
        """Zero a moved-from owner and stop tracking it."""
        if self.destruction.plan(ty).owns:
            self.zero(value, ty)
            if self.destruction.calls_drop(ty): self.scopes.forget(value)
    def zero(self, value, ty):
        # A destroyed owner is zeroed but stays tracked: one early exit destroys
        # it on that path only, and every later exit must still do so.
        self.line(f"{value} = ({self.ctype(ty)}){{0}};")
    def destroy(self, value, ty):
        self.emit_destruction(value, self.destruction.plan(ty))
    def emit_destruction(self, value, plan):
        if not plan.called(self.failing): return self.emit_destruction_actions(value, plan)
        # An enum that moved away has no tag. Tested here, a call that has nothing to do costs no more than the test.
        test = f"if (({value}).tag) " if isinstance(plan.actions[-1], ClearTag) else ""
        self.line(f"{test}{self.function_symbols[plan.function]}(&({value}));")
    def emit_destruction_actions(self, value, plan):
        for action in plan.actions:
            if isinstance(action, ReleaseNativeProvider):
                closing = self.fresh("closing_provider")
                self.line(f"uint64_t {closing} = {value};")
                self.line(f"{value} = 0;")
                self.line(f"uni_provider_close(&uni_native_provider_runtime, &{closing});")
            elif isinstance(action, ReleaseArena):
                self.line(f"uni_arena_destroy({value});")
                self.zero(value, plan.ty)
            elif isinstance(action, ReleaseBuffer):
                self.line(f"uni_release({self.block_of(f'({value}).data', self.heap_alignment(plan.ty))});")
                self.zero(value, plan.ty)
            elif isinstance(action, OnSuccess):
                self.line(f"if (!({value}).failed) {{"); self.indent += 1
                self.emit_destruction(f"({value}).value", action.payload)
                self.indent -= 1; self.line("}")
            elif isinstance(action, (ForEach, ForEachBuffer)):
                i = self.fresh("drop")
                count = f"({value}).len" if isinstance(action, ForEachBuffer) else action.count
                self.line(f"for (uni_u64 {i}=0; {i}<{count}; ++{i}) {{"); self.indent += 1
                self.emit_destruction(f"({value}).data[{i}]", action.element)
                self.indent -= 1; self.line("}")
            elif isinstance(action, OnVariant):
                self.line(f"if (({value}).tag == {action.tag}) {{"); self.indent += 1
                self.emit_destruction(f"({value}).payload.v_{action.tag}", action.payload)
                self.indent -= 1; self.line("}")
            elif isinstance(action, ClearTag):
                self.line(f"({value}).tag = 0;")
            elif isinstance(action, CallDrop):
                self.line(f"{self.function_symbols[action.function]}(&({value}));")
            elif isinstance(action, DestroyField):
                self.emit_destruction(f"({value}).f_{action.name}", action.plan)
            else:
                raise ValueError(f"Unsupported destruction action: {action}")
    def cleanup(self, depth, pending_first=False, *, site=None, edge="scope exit"):
        if self.audit_ir:
            from crank_lang.ir.exit_verify import exit_actions
            actions = exit_actions(self.scopes, depth, pending_first, self.cleanup_function, site, edge)
        else:
            actions = self.scopes.unwind(depth, pending_first)
        for action in actions:
            if isinstance(action, Deferred):
                old_env, old_caps, old_proven = self.env, self.caps, self.proven
                self.env, self.caps = action.environment, action.capabilities
                # A deferred expression runs at every exit; no guard fact is
                # assumed for it.
                self.proven = frozenset()
                current_scope = self.scopes.current
                start = current_scope.mark()
                try:
                    self.expr(action.expression)
                    self.release_temporaries(current_scope, start)
                finally:
                    self.env, self.caps, self.proven = old_env, old_caps, old_proven
            else:
                self.failing = edge == "typed-error propagation"
                self.destroy(action.value, action.ty)
                self.failing = False
    def block(self, body, initial=None, file_group=None, *, simd_copy=None):
        old_env = self.env
        self.env = dict(old_env)
        if initial: self.env.update(initial)
        self.scopes.push()
        entering = not old_env.get("__entered")
        if entering:
            for name,ty in getattr(self,"owned_params",[]): self.scopes.current.add_owner(name, ty)
            self.env["__entered"]="1"
        self.line("{"); self.indent += 1
        if entering and self.destroys is not None:
            self.failing = True
            self.emit_destruction_actions(self.env[self.destroys.value], self.destruction.plan(self.destroys.attrs["type"]))
            self.failing = False
        if entering and getattr(self, "public_entry", False):
            if self.provider_enabled:
                self.line("uni_provider_entry_guard(&uni_native_provider_runtime);")
            elif self.foreign_functions:
                self.line("if (uni_foreign_depth) uni_trap();")
        if entering:
            facts, self.slice_length_facts = getattr(self, "slice_length_facts", ()), ()
            for expression in facts:
                self.line(f"UNI_ASSUME({expression}.len <= UNI_OBJECT_SIZE_MAX);")
            for node, pointer in getattr(self, "raw_backings", ()):
                self.line(f"unsigned char *{pointer} = __builtin_alloca_with_align(sizeof({self.ctype(node.attrs['resolved'])}), 128);")
        if simd_copy is not None:
            from crank_lang.backends.c.simd_slice import emit_copy
            self.stmt(body[0])
            emit_copy(self, *simd_copy)
            body = body[1:]
        previous_store = None
        single = deadline = None
        if self.task_file_cancel_experiment:
            from crank_lang.backends.c.task_file_single import DeadlineGroup, single_read, emit_single_read
            if isinstance(file_group, DeadlineGroup):
                deadline, file_group = file_group, file_group.group
            elif file_group is None:
                single = single_read(body, self)
        pipe_steps = ()
        if file_group is not None and self.parallel_io:
            from crank_lang.semantics.task_io import native_io_operation, native_pipe_steps, native_fiber_wait
            operations = [native_io_operation(spawn, self.ir) for spawn in file_group[1:]]
            # None selects stackful waits. No call in this group may be replayed.
            pipe_steps = None if native_fiber_wait(operations) else native_pipe_steps(operations)
        group_context = (file_group, [], deadline, pipe_steps) if file_group is not None else None
        none_repeated = frozenset()
        prior = None
        for n in body:
            # Only a plain `=` can be a scalar element store (the first test of scalar_element_store).
            key = self.scalar_element_store(n) if n.kind == "assign" and n.value == "=" else None
            if key is not None and key[:2] == previous_store:
                self.repeated_indexes = frozenset({key[2]})
                if self.bounds_audit_function is not None:
                    from crank_lang.ir import bounds_audit
                    bounds_audit.repeated_store(self.bounds_audit_function, prior, n, self.repeated_indexes)
            else:
                self.repeated_indexes = none_repeated
            previous_store = key and key[:2]
            if single and n is single[0]:
                emit_single_read(self, single)
            else:
                self.stmt(n, file_group=group_context, previous=prior)
            self.repeated_indexes = none_repeated
            prior = n
        # A block ending in return/break/continue already ran its cleanup on
        # that exit; cleanup emitted after it could never execute.
        if not body or body[-1].kind not in {"return", "break", "continue"}:
            self.cleanup(len(self.scopes)-1)
        self.indent -= 1; self.line("}")
        self.scopes.pop(); self.env = old_env
    def scalar_element_store(self, n):
        """(buffer, index, index node id) of `buffer[index].field = scalar`.

        Such a store checks the index and then writes one scalar into the
        element storage, which holds neither the buffer header nor a plain
        local index, so the next statement may reuse the proven bound.
        """
        if n.kind != "assign" or n.value != "=": return None
        lhs, rhs = n.children
        if rhs.kind not in {"name", "literal"} or self.ty(lhs).name not in NUMBERS: return None
        while lhs.kind == "member": lhs = lhs.children[0]
        if lhs.kind != "index": return None
        base, index = lhs.children
        if base.kind != "name" or index.kind != "name" or self.ty(base).name != "buffer": return None
        if self.byte_storage(base) is not None or not str(self.env.get(index.value, "*")).isidentifier(): return None
        return base.value, index.value, id(lhs)
    def release_temporaries(self, scope, start):
        for owner in scope.release_temporaries(start):
            self.destroy(owner.value, owner.ty)

    def counter_value(self, counter):
        """A read of a runtime counter that other threads may change in a concurrent build."""
        return f"UNI_COUNT_READ({counter})" if self.concurrent else counter

    def live_count(self):
        counters = ["uni_live_allocations", *(["uni_native_provider_runtime.live_allocations"] if self.provider_enabled else [])]
        return " + ".join(map(self.counter_value, counters))

    def task_spawn(self, n, file_executor=None, deadline=None, *, pipe_steps=()):
        """A spawn a threaded native build (UNI_THREADS) submits to the pool; elsewhere a direct call.

        An ordinary pooled callee makes no observable effect (semantics/drop_calls.why_on_caller): it may
        allocate from the system heap and return an owned value, so the result is the same on any thread.
        A validated file group instead supplies its executor and waits on the runtime guard. A read-only
        or mut parameter, such as a capture of a closure specialisation, travels as a pointer into
        the caller's frame, which outlives the task. The frame lives in the caller's block, which waits for
        the task before any statement that can leave it (the task_wait attribute)."""
        call = n.children[0]
        name, args = self.ir.call_parts(call)
        fn = self.ir.functions[name]
        ty = n.attrs["resolved"]
        params = [p.attrs["type"] for p in fn.attrs["params"]]
        readonly = [bool(p.attrs.get("readonly")) for p in fn.attrs["params"]]
        lent = [p.attrs["mutable"] for p in fn.attrs["params"]]
        # A guarded file read can capture a whole fixed array or Buffer
        # as a slice; the borrowed descriptor points at the original storage.
        values = [self.borrow(arg.children[0]) if file_executor is not None and mutable and param.name == "slice"
                  else self.lent_address(arg.children[0], param) if mutable else self.readonly_address(arg, param) if by_address
                  else self.adapt(self.expr(arg), self.ty(arg), param)
                  for arg, param, by_address, mutable in zip(args, params, readonly, lent)]
        local = self.fresh(n.value)
        frame = self.fresh("task_frame")
        # Earlier spawns insert their thunks before the function signature.
        # The guarded frames keep the unmodified signature as their key,
        # so equal frame counters in two functions cannot share a thunk name.
        origin = self.current_signature if file_executor is not None else self.lines[0].partition(LINE_MARK)[0]
        key = sha256(f"{origin}|{frame}".encode()).hexdigest()[:12]
        symbol = self.function_symbols[name]
        fields = "".join(f" const {self.ctype(param)} *a{i};" if by_address else
                         f" {self.ctype(param)} *a{i};" if mutable and param.name != "slice" else f" {self.ctype(param)} a{i};"
                         for i, (param, by_address, mutable) in enumerate(zip(params, readonly, lent)))
        def call(arguments):
            passed = (self.passed_argument(fn, p, argument) for p, argument in zip(fn.attrs["params"], arguments))
            return self.internal_call(name, f"{symbol}({', '.join(passed)})")
        forwarded = call([f"f->a{i}" for i in range(len(params))])
        condition = "#if UNI_THREADS" if file_executor is None else "#if UNI_TASK_FILE_PAIR_ENABLED"
        invoke = f"f->result = {forwarded};"
        suspending = False
        if file_executor is not None and self.parallel_io and pipe_steps is not None:
            from crank_lang.semantics.task_io import NETWORK_GRANT_SUSPENDING, native_io_operation
            suspending = native_io_operation(n, self.ir) in (pipe_steps or NETWORK_GRANT_SUSPENDING)
        if suspending:
            fields += " uni_grant_pause pause;"
            invoke = ("uni_grant_pause *previous = uni_grant_active; "
                      "uni_grant_active = f->pause.mask == -1 ? 0 : &f->pause; "
                      + invoke + " uni_grant_active = previous; "
                      "if (f->pause.mask < -1) f->pause.mask = 0;")
        if file_executor is not None and self.task_file_cancel_experiment:
            fields += " uni_task_file_slot slot;"
            invoke = ("uni_task_file_slot previous = uni_task_file_active; uni_task_file_active = f->slot; "
                      + invoke + " uni_task_file_active = previous;")
        self.lines.insert(0, "\n".join([
            condition,
            f"typedef struct {{ uni_task task;{fields} {self.ctype(ty)} result; }} uni_task_frame_{key};",
            f"static void uni_task_run_{key}(uni_task *t) {{ uni_task_frame_{key} *f = (uni_task_frame_{key} *)t; "
            f"{invoke} }}",
            TASK_THUNK_END]))
        self.line(f"{self.ctype(ty)} {local};")
        self.line(condition)
        initial = "".join(f", .a{i}={value}" for i, value in enumerate(values))
        if suspending: initial += ", .pause={-1, 0}"
        self.line(f"uni_task_frame_{key} {frame} = {{.task={{uni_task_run_{key}, 0}}{initial}}};")
        # A library can receive either executor at runtime. A sequential
        # spawn must finish before the next spawn evaluates its arguments.
        if file_executor is None:
            executor = self.env[n.attrs["task_parallel"]]
            self.line(f"if (!{executor}) uni_task_run_{key}(&{frame}.task);")
        # In the private experiment, no host control means a call at this spawn,
        # before the next deadline refresh. Never replay it at the wait.
        if deadline and not self.file_read_deadlines:
            self.line(f"if (!uni_task_file_requested) {local} = {call(values)};")
        self.line("#else")
        self.line(f"{local} = {call(values)};")
        self.line("#endif")
        for value, param, by_address, mutable in zip(values, params, readonly, lent):
            if not by_address and not mutable: self.clear(value, param)  # the frame or the callee owns a moved argument now
        self.env[n.value] = local
        # Registered here, so owners end in reverse spawn order as on the interpreter. Every
        # exit waits for the group first, so none destroys the local before it is written.
        if owns(ty, self.ir.records): self.scopes.current.add_owner(local, ty)
        if file_executor is not None:
            return frame, local, file_executor
        self.__dict__.setdefault("task_frames", {})[n.value] = (frame, local, executor)

    def lent_address(self, node, target):
        """What a mut parameter takes: the address of the place, or a descriptor of a slice."""
        if target.name == "slice": return self.temporary(target, self.expr(node) if node.kind == "slice" else self.place(node))
        pointer = self.fresh("lent")
        self.line(f"{self.ctype(target)} *{pointer} = &({self.place(node)});")
        return pointer

    def task_wait(self, handles):
        """Submit a parallel group once. Sequential frames already hold their results."""
        frames = [self.task_frames.pop(handle) for handle in handles]
        executor = frames[0][2]
        group = self.fresh("task_group")
        self.line("#if UNI_THREADS")
        self.line(f"uni_task *{group}[] = {{{', '.join(f'&{frame}.task' for frame, _, _ in frames)}}};")
        self.line(f"if ({executor}) uni_task_group({group}, {len(frames)}, {executor});")
        for frame, local, _ in frames:
            self.line(f"{local} = {frame}.result;")
        self.line("#endif")

    # The unified scheduler selects rights separately for each operation.
    parallel_io = False
    parallel_file_writes = False
    windows_files = False
    task_file_target = "!defined(_WIN32) && !defined(__wasm__) && (defined(__linux__) || defined(__APPLE__))"

    def task_file_identity(self):
        if self.windows_files:
            return self.runtime_text("c_process_windows_prelude.h") + "\n" + self.runtime_text("c_task_file_windows.h")
        return self.runtime_text("c_task_file_identity.h")

    def task_file_cancel_runtime(self):
        if self.windows_files:
            return ("\n#define UNI_TASK_WIN_PIPE 1\n#define UNI_TASK_WIN_FILE_DEADLINES 1\n"
                    + self.runtime_text("c_process_windows_prelude.h")
                    + "\n" + self.runtime_text("c_cancel_windows_pipe.h"))
        return "\n" + self.runtime_text("c_cancel_file_read.h")

    def task_file_groups(self, fn):
        if self.parallel_io:
            from crank_lang.semantics.task_io import native_io_groups
            return native_io_groups(fn.children, self.ir, windows_files=self.windows_files)
        if self.parallel_file_writes:
            from crank_lang.semantics.task_file_writes import native_file_write_groups
            return native_file_write_groups(fn.children, self.ir)
        from crank_lang.semantics.task_file_candidates import native_file_read_groups
        deadline_group = None
        if self.task_file_cancel_experiment:
            from crank_lang.backends.c.task_file_single import deadline_group
        return native_file_read_groups(fn.children, self.ir, deadline_group=deadline_group)

    def task_file_wait(self, frames, spawns, deadline=None, *, pipe_steps=()):
        """Finish all operations and publish every result before the first implicit join."""
        self.line("#if UNI_TASK_FILE_PAIR_ENABLED")
        count = len(frames)
        if deadline and self.file_read_deadlines:
            # Lend a fresh caller-owned control through the synchronous group wait.
            # A frozen test clock needs no host checks and retains ordinary reads.
            control, previous = self.fresh("read_group"), self.fresh("previous_group")
            self.line(f"uni_task_file_control {control} = {{0}};")
            self.line(f"uni_task_file_control *{previous} = "
                      f"uni_task_file_group_enter(&{control}, {self.env[deadline.clock]});")
        elif deadline:
            self.line("if (uni_task_file_requested) {")
            self.indent += 1
        # The generated deadline gate prepends its captured expiry flag.
        argument = "a1" if deadline else "a0"
        fiber_wait = None
        grant_pauses = []
        network_mask = 0
        file_sites = [(frame, spawn, argument) for frame, spawn in zip(frames, spawns, strict=True)]
        if self.parallel_io:
            from crank_lang.semantics.task_io import NETWORK_GRANT_STEPS, NETWORK_GRANT_SUSPENDING, native_io_operation, native_fiber_wait
            operations = [native_io_operation(spawn, self.ir) for spawn in spawns]
            fiber_wait = native_fiber_wait(operations)
            resumable = () if fiber_wait else pipe_steps or NETWORK_GRANT_SUSPENDING
            if any(operation in resumable for operation in operations):
                grant_pauses = [f"&{frame}.pause" if operation in resumable else "0"
                                for (frame, _, _), operation in zip(frames, operations, strict=True)]
            network_mask = sum(1 << i for i, operation in enumerate(operations)
                               if operation.startswith("net.") and operation not in NETWORK_GRANT_STEPS)
            if not network_mask:
                first_step = next((i for i, operation in enumerate(operations) if operation in NETWORK_GRANT_STEPS), None)
                if first_step is not None: network_mask = 1 << first_step
            from crank_lang.semantics.task_io_functions import user_file_index
            file_sites = [(frame, spawn, f"a{user_file_index(spawn, self.ir)}" if operation == "user_file" else arg)
                          for (frame, spawn, arg), operation in zip(file_sites, operations, strict=True)
                          if operation != "compute" and not operation.startswith("net.")]
        files = [self.temporary(Ty("i32"), f"{frame}.{argument}->f_handle")
                 for (frame, _, _), _, argument in file_sites]
        # Check all rights before a single identity query. On refusal each
        # bundled function still performs its own rights check in spawn order.
        if self.parallel_io:
            from crank_lang.semantics.task_io import io_right
            # A common bitwise mask would reject a legal mix of read-only
            # and write-only grants. Test each captured handle separately.
            rights = " && ".join(f"(({frame}.{arg}->f_rights & {mask}u) == {mask}u)"
                                 for (frame, _, _), spawn, arg in file_sites
                                 for mask in (io_right(spawn, self.ir),))
            executor = f"({frames[0][2]} && {rights})" if rights else frames[0][2]
        else:
            rights = " & ".join(f"{frame}.{argument}->f_rights" for frame, _, _ in frames)
            executor = f"({frames[0][2]} && ({rights} & {2 if self.parallel_file_writes else 1}u))"
        if self.task_file_cancel_experiment:
            slots = ", ".join(f"&{frame}.slot" for frame, _, _ in frames)
            clock, limit = "0", "0"
            if deadline:
                clock, limit = self.env[deadline.clock], self.env[deadline.limit]
                live = " && ".join(f"!{frame}.a0" for frame, _, _ in frames)
                executor = f"({live} && {executor})"
            scope_only = int(deadline is not None and self.file_read_deadlines)
            executor = (f"uni_task_file_prepare((uni_task_file_slot *[]){{{slots}}}, {count}, {executor}, "
                        f"{clock}, {limit}, {scope_only})")
        # Windows uses the same all-or-caller guard for pairs and larger groups.
        if count == len(files) == 2 and not self.windows_files and not network_mask:
            first, second = (frame for frame, _, _ in frames)
            self.line(f"uni_task_file_pair(&{first}.task, {files[0]}, &{second}.task, {files[1]}, {executor});")
        else:
            group = self.fresh("file_group")
            tasks = ", ".join(f"&{frame}.task" for frame, _, _ in frames)
            self.line(f"uni_task *{group}[] = {{{tasks}}};")
            descriptors = f"(int[]){{{', '.join(files)}}}" if files else "0"
            if fiber_wait:
                if files:
                    executor = f"({executor} && uni_task_files_distinct({descriptors}, {len(files)}))"
                self.line(f"uni_task_io_mixed({group}, {count}, {executor}, {fiber_wait}, {network_mask:#x}u);")
            elif grant_pauses:
                pauses = ", ".join(grant_pauses)
                if files:
                    executor = f"({executor} && uni_task_files_distinct({descriptors}, {len(files)}))"
                wait = "uni_net_pipe_wait" if pipe_steps else "uni_net_grant_wait"
                self.line(f"uni_task_grant_group({group}, (uni_grant_pause *[]){{{pauses}}}, {count}, {executor}, {wait});")
            elif not network_mask and len(files) < count:
                self.line(f"uni_task_file_compute_group({group}, {descriptors}, {len(files)}, {count}, {executor});")
            elif not network_mask:
                self.line(f"uni_task_file_group({group}, {descriptors}, {count}, {executor});")
            else:
                self.line(f"uni_task_mixed_group({group}, {descriptors}, {len(files)}, {count}, {network_mask:#x}u, {executor});")
        for i, (frame, local, _) in enumerate(frames):
            self.line(f"{local} = {frame}.result;")
            if deadline:
                cancelled, expired = deadline.tags[i]
                self.line(f"{local}.failed = uni_task_file_outcome({frame}.slot, {local}.failed, {cancelled}u, {expired}u);")
        if deadline and self.file_read_deadlines:
            self.line(f"uni_task_file_requested = {previous};")
        elif deadline:
            self.indent -= 1
            self.line("}")
        self.line("#endif")

    def stmt(self, n, file_group=None, previous=None):
        enclosing = self.trap_site
        if self.no_trap or self.trap_reports: self.trap_site = n
        # A loop that only steps keeps its check, which Clang removes itself. Without one, Clang makes
        # `while c { i += 1 }` add 0 or 1 and test c twice.
        self.exact_step = n if self.steps_exactly(n) and n is not self.only_step else None
        if self.exact_step is n and self.bounds_audit_function is not None:
            from crank_lang.ir import loop_verify
            loop_verify.increment(self.bounds_audit_function, n, self.proven)
        entry = self.proven
        stepped = self.stepped_facts(n)
        kept = self.drop_written_facts(n)
        outer = self.enter_statement(n)
        scope = self.scopes.current
        start = scope.mark()
        try:
            self.emit_statement(n, file_group=file_group, previous=previous)
            if self.debug_lines:
                if n.kind == "bind":
                    self.debug_binding(n)
                elif n.kind == "destructure":
                    for binding in n.attrs["bindings"]:
                        self.debug_binding(binding)
            # With no owner past the mark the release would select nothing.
            if scope.mark() != start and n.kind not in {"return", "break", "continue"}:
                self.release_temporaries(scope, start)
        finally:
            learned = self.leave_statement(n, outer)
            # What follows a nested statement, such as a cleanup, belongs to the enclosing one.
            if self.debug_lines: self.trap_site = enclosing
        # Facts found inside a nested body never outlive it.
        self.learn_after_statement(n, kept | learned | stepped)
        if n.kind == "while":
            self.learn_after_loop(n, entry)

    def emit_statement(self, n, file_group=None, previous=None):
        if file_group is not None:
            group, frames, deadline, pipe_steps = file_group
            if any(n is spawn for spawn in group[1:]):
                frames.append(self.task_spawn(n, file_executor=self.env[group[0].value], deadline=deadline,
                                              pipe_steps=pipe_steps))
                if n is group[-1]:
                    self.task_file_wait(frames, group[1:], deadline, pipe_steps=pipe_steps)
                return
        k = n.kind
        waited = n.attrs.get("task_wait", ())
        if waited and file_group is not None:
            completed = {spawn.value for spawn in group[1:]}
            waited = [handle for handle in waited if handle not in completed]
        if waited:
            self.task_wait(waited)
        if k == "bind" and n.attrs.get("task_parallel"):
            self.task_spawn(n)
            return
        if k == "bind":
            ty = n.attrs["resolved"]
            if n.attrs.get("borrow_alias"):
                raw = self.byte_storage(n.children[0])
                if raw is not None:
                    self.raw_arrays[n.attrs["binding"]] = raw
                    self.env[n.value] = self.raw_array_lvalue(n, raw)
                    return
                place = self.place(n.children[0])
                self.env[n.value] = self.capture_place(place, ty, n.value,
                                                      readonly=not n.attrs.get("alias_mutable"))
                return
            if self.element_alias(n, ty):
                # Fields are read through the element in place: the shared
                # slice cannot change during this call, so no copy is needed.
                self.env[n.value] = self.capture_place(self.place(n.children[0]), ty, n.value, readonly=True)
                return
            initializer = n.children[0]
            if (initializer.kind == "array" and initializer.attrs.get("filled")
                    and not n.attrs.get("arena_backing_storage") and self.ty(initializer) == ty
                    and not owns(ty, self.ir.records)):
                # Construct large repetitions in their final local. Keeping
                # a second array live can exhaust a fixed worker stack.
                name = self.fresh(n.value)
                self.filled_array(initializer, ty, destination=name)
                self.env[n.value] = name
                return
            value = self.borrow(n.children[0]) if ty.name == "slice" else self.expr(n.children[0])
            if n.attrs.get("arena_backing_storage"):
                raw = self.raw_arrays[n.attrs["binding"]]
                snapshot = self.temporary(ty, self.adapt(value, self.ty(n.children[0]), ty), track=False)
                self.line(f"memcpy({raw}, &{snapshot}, sizeof({self.ctype(ty)}));")
                self.env[n.value] = self.raw_array_lvalue(n, raw)
                return
            name = self.fresh(n.value)
            self.line(f"{self.ctype(ty)} {name} = {self.adapt(value,ty if ty.name == 'slice' else self.ty(n.children[0]),ty)};")
            self.env[n.value] = name
            if owns(ty,self.ir.records):
                self.scopes.current.add_owner(name, ty)
                self.clear(value,self.ty(n.children[0]))
        elif k == "destructure" and "layouts" in n.children[0].attrs: self.take_shared(n)
        elif k == "destructure":
            # Evaluate the source once, copy every field, then disarm the whole
            # source once; only afterwards do the bound owners become cleanup entries.
            source = self.expr(n.children[0])
            record = n.attrs["resolved"]
            bound = []
            for b in n.attrs["bindings"]:
                fty = b.attrs["resolved"]
                name = self.fresh(b.value)
                test = " != 0" if fty == BOOL and self.c_bools else ""
                self.line(f"{self.ctype(fty)} {name} = ({source}).f_{b.attrs['field']}{test};")
                bound.append((b, name, fty))
            if n.attrs["owning"]:
                self.clear(source, record)
            for b, name, fty in bound:
                self.env[b.value] = name
                if owns(fty, self.ir.records):
                    self.scopes.current.add_owner(name, fty)
        elif k == "drop" and "arm_tags" in n.attrs:
            # The tag goes to zero with the owners, so the end of the match finds nothing left. Where no path joins, it need not ask.
            value, (tag, plan) = self.env[n.value], self.destruction.ignored(n)
            if tag is None: self.emit_destruction(value, plan)
            else:
                self.emit_destruction(f"({value}).payload.v_{tag}", plan); self.line(f"({value}).tag = 0;")
            if n.attrs["forgotten"]: self.scopes.forget(value)
        elif k == "drop":
            if not self.destruction.calls_drop(n.attrs["type"]):
                self.destroy(self.env[n.value], n.attrs["type"])
            elif not self.scopes.forgotten(self.env[n.value]):
                # A last-use drop after a move finds the owner forgotten: it ran in the callee.
                self.destroy(self.env[n.value], n.attrs["type"]); self.scopes.forget(self.env[n.value])
        elif k == "assign" and n.attrs.get("replaces_owner"):
            lhs, rhs = n.children
            ty = self.ty(lhs)
            offered = self.expr(rhs)
            if lhs.kind == "name":
                name = self.env[lhs.value]
                # A Cleanup value that was moved is gone; any other moved owner is empty, so this frees nothing.
                gone = self.destruction.calls_drop(ty) and self.scopes.forgotten(name)
                if not gone: self.destroy(name, ty)
                self.line(f"{name} = {offered};")
                self.clear(offered, ty)
                if gone: self.scopes.renew(name)
                return
            place = self.capture_place(self.place(lhs), ty, "owner")
            self.destroy(place, ty)
            self.line(f"{place} = {offered};")
            self.clear(offered, ty)
        elif k == "assign":
            lhs, rhs = n.children
            raw = self.byte_storage(lhs)
            if raw is not None:
                if n.value != "=": self.fail(n, "Raw array assignment requires =")
                value = self.expr(rhs)
                snapshot = self.temporary(self.ty(lhs), self.adapt(value, self.ty(rhs), self.ty(lhs)), track=False)
                self.line(f"memcpy({raw}, &{snapshot}, sizeof({self.ctype(self.ty(lhs))}));")
                return
            if id(n) in self.unchecked_sums or self.exact_step is n or (self.no_trap and "step_proof" in n.attrs):
                self.wrapping_add += 1
                try: self.sequence(plan_assignment(self.ty(rhs), self.ty(lhs), n.value), n.children)
                finally: self.wrapping_add -= 1
                return
            self.sequence(plan_assignment(self.ty(rhs), self.ty(lhs), n.value), n.children)
        elif k == "return":
            source = self.ty(n.children[0]) if n.children else None
            steps = plan_return(source, self.return_type)
            if self.audit_ir:
                from crank_lang.ir.exit_verify import return_steps
                return_steps(steps, self.cleanup_function, n)
            self.sequence(steps, n.children, exit_site=n)
        elif k == "expr":
            expr = n.children[0]
            value = self.expr(expr)
            # A discarded short-circuit expression still assigns a join
            # temporary in both branches. Acknowledge the final assignment.
            if expr.kind == "binary" and expr.value in {"catch", "and", "or"} and self.ty(expr) != VOID:
                self.line(f"(void){value};")
        elif k == "defer": self.scopes.current.defer(n.children[0], self.env, self.caps)
        elif k == "if" and n.attrs.get("match_scope"):
            latched = n.attrs.get("latched")
            if latched: self.loops[-1].latch = (len(self.scopes), self.fresh("loop_latch"))
            self.block(n.attrs["body"], file_group=self.file_groups.get(id(n)) if self.file_groups else None)
            if latched: self.line(f"{self.loops[-1].latch[1]}: ;")
        elif k == "if":
            condition = self.expr(n.children[0]); self.line(f"if ({condition})")
            outer = self.proven
            self.proven = outer | self.guard_facts(n.children[0])
            before = self.scopes.snapshot()
            joined = self.joined is not None and self.joined[0] is n
            if joined:
                self.joined_exit = self.fresh("joined_exit")
                macro = self.result_macro(self.return_type, "RES")
                self.line("{"); self.indent += 1
                self.lines.append("#ifndef __wasm__")
                self.line(f"{macro}({self.ctype(self.return_type)}) joined_result;"); self.lines.append("#endif")
            self.block(n.attrs["body"])
            after_body = self.scopes.snapshot()
            if joined:
                self.lines.append("#ifndef __wasm__")  # Wasm has no registers to save: it goes on to the last return
                self.stmt(self.joined[1])
                macro = self.result_macro(self.return_type, "JOIN")
                self.line(f"{self.joined_exit}: {macro}(joined_result); return joined_result;")
                self.lines.append("#endif")
                self.indent -= 1; self.line("}"); self.joined_exit = None
            self.scopes.restore(before)
            if n.attrs["else"]:
                self.proven = (outer | self.guard_facts(n.children[0], holds=False)
                               | self.refuted_facts(n.children[0], n))
                self.line("else"); self.block(n.attrs["else"])
            self.proven = outer
            self.scopes.restore(owners_after(n, after_body, self.scopes.snapshot()))
        elif k == "while":
            self.copy_rounds(n)
            if len(n.attrs["body"]) == 1: self.only_step = n.attrs["body"][0]
            def rounds():
                condition = self.range_end(n)
                self.line("while (1) {"); self.indent += 1
                self.tested_loop = n
                condition = condition or self.sequence(plan_condition(self.ty(n.children[0])), n.children)[0]
                self.tested_loop = None
                self.line(f"if (!{condition}) break;")
                # The body starts right after the condition held; each body
                # statement drops the facts it may invalidate.
                self.proven = outer | self.guard_facts(n.children[0])
                self.loop_body(n, n.attrs["body"])
            outer = self.proven
            sums = range_sums(n)
            if sums and all(re.fullmatch(r"u_\w+_\d+", self.env.get(name, "")) for name in sums):
                if self.bounds_audit_function is not None:
                    from crank_lang.backends.c.sum_audit import range_updates
                    range_updates(self.bounds_audit_function, n, sums)
                # Clang unrolls neither copy on Wasm, where the second would only cost bytes.
                self.lines.append("#ifndef __wasm__")
                end = self.expr(n.children[0].children[1])
                proof = " && ".join(f"(uni_u64){end} <= ({limit}ULL - (uni_u64){self.env[name]}) / {step}ULL"
                                    for name, (limit, step, _) in sums.items())
                self.line(f"if ({proof}) {{"); self.indent += 1
                checked = self.unchecked_sums
                self.unchecked_sums = checked | {key for _, _, keys in sums.values() for key in keys}
                rounds()
                self.unchecked_sums, self.proven = checked, outer
                self.indent -= 1; self.line("} else")
                self.lines.append("#endif")
                self.line("{"); self.indent += 1
                rounds()
                self.indent -= 1; self.line("}")
            else: rounds()
            self.note_loop_end(n)
            self.proven = outer
        elif k == "for":
            source = n.children[0]; ty = self.ty(source)
            alias = n.attrs.get("borrow_alias")
            raw = self.byte_storage(source) if n.attrs["mutable"] else None
            if alias and ty.name == "slice":
                # Only the descriptor is copied; element aliases use its original
                # backing storage, including a descriptor returned by a helper.
                value = self.expr(source)
            else:
                # A static table never changes, so the loop reads it in place.
                in_place = n.attrs["mutable"] or alias or source.kind == "static_table"
                value = raw if raw is not None else self.place(source) if in_place else self.expr(source)
            if alias:
                value = self.capture_place(value, ty, "collection", readonly=not n.attrs["mutable"])
            length = self.length(value, ty)
            protect_end = False
            if self.loops and ty.name == "slice":
                from crank_lang.semantics.arena_provenance import walk
                protect_end = any(node.kind == "break" for stmt in n.attrs["body"] for node in walk(stmt))
            if alias or protect_end:
                length = self.temporary(Ty("usize"), length)
            if protect_end:
                self.line(f"UNI_SLICE_END({length});")
            def loop():
                i = self.fresh("index")
                total = self.wrapping_byte_sum(n)
                initial = f"uni_u64 {i}=0"
                if total is not None:
                    self.byte_sum_prefix(total, value, length, i)
                    initial = ""
                self.line(f"for ({initial}; {self.below(i, length)}; ++{i}) {{"); self.indent += 1
                element = f"{raw}[{i}]" if raw is not None else f"({value}).data[{i}]"
                if alias:
                    element = self.capture_place(element, ty.elem, n.value, readonly=not n.attrs["mutable"])
                elif not n.attrs["mutable"]:
                    element = self.temporary(ty.elem, element)
                self.loop_body(n, n.attrs["body"], {n.value: element})
            bounded = None if alias or raw is not None or n.attrs["mutable"] else self.bounded_accumulators(n, value)
            if bounded and self.bounds_audit_function is not None:
                from crank_lang.backends.c.sum_audit import bounded_updates
                bounded_updates(self.bounds_audit_function, n, bounded)
            if not bounded:
                summed = None if alias or raw is not None or n.attrs["mutable"] else self.magnitude_sum(n, value)
                if summed is None:
                    loop()
                    return
                name, sum_type = summed
                row = INTEGER_TYPES[sum_type.name]
                wide = row.bits == 64
                unsigned, integer = ("unsigned __int128", "__int128") if wide else ("uni_u64", "uni_i64")
                maximum = 1 << 31
                if self.bounds_audit_function is not None:
                    from crank_lang.backends.c.sum_audit import magnitude
                    magnitude(self.bounds_audit_function, n, summed, self._magnitude64, unsigned, integer, maximum)
                total, signed = self.env[name], row.signed
                length = self.temporary(Ty("usize"), length)
                done, size, part, i = (self.fresh(text) for text in ("summed", "size", "part", "index"))
                # Wasm has no vector instructions here, so a second pass would only cost.
                self.line("#if defined(__SIZEOF_INT128__) && !defined(__wasm__)" if wide else "#ifndef __wasm__")
                self.line(f"int {done} = 0;")
                self.line(f"if ({length} >= 16 && {length} <= {maximum}ULL) {{"); self.indent += 1
                self.line(f"{unsigned} {size} = 0;" + (f" {integer} {part} = 0;" if signed else ""))
                element = f"({value}).data[{i}]"

                def absolute(x):
                    # Widen before negation, including the minimum signed seed.
                    return f"({unsigned})({x} < 0 ? -({integer}){x} : ({integer}){x})"

                add = (f"{part} += {element}; {size} += {absolute(element)};" if signed else f"{size} += {element};")
                self.line(f"for (uni_u64 {i}=0; {i}<{length}; ++{i}) {{ {add} }}")
                start = absolute(total) if signed else f"({unsigned}){total}"
                self.line(f"if ({size} + {start} <= {row.high}ULL) {{ "
                          f"{total} = ({self.ctype(sum_type)})({total} + {part if signed else size}); {done} = 1; }}")
                self.indent -= 1; self.line("}")
                self.line(f"if (!{done})")
                self.line("#endif")
                self.line("{"); self.indent += 1
                loop()
                self.indent -= 1; self.line("}")
                return
            # The trip count is fixed at entry and each listed sum grows by a
            # bounded step, so one entry test proves those additions cannot
            # overflow; the checked loop still runs whenever the test fails.
            length = self.temporary(Ty("usize"), length)
            terms = []
            for name, (limit, step, _) in bounded.items():
                if limit < 0:
                    current = self.env[name]
                    terms.append(f"{current} >= {limit}LL && {current} < {-limit}LL && {length} <= {-limit // step}ULL")
                    continue
                if isinstance(name, tuple):
                    current = self.counter_array_maximum(name, previous, source)
                else:
                    current = f"(uni_u64){self.env[name]}"
                terms.append(f"{length} <= ({limit}ULL - {current}) / {step}ULL")
            proof = " && ".join(terms)
            self.line(f"if ({proof}) {{"); self.indent += 1
            outer = self.unchecked_sums
            self.unchecked_sums = outer | {key for _, _, keys in bounded.values() for key in keys}
            loop()
            self.unchecked_sums = outer
            self.indent -= 1; self.line("} else {"); self.indent += 1
            loop()
            self.indent -= 1; self.line("}")
        elif k == "unsafe":
            self.block(n.attrs["body"])
        elif k == "with":
            value = self.expr(n.children[0]); self.caps.append((n.value, f"&{value}"))
            self.block(n.attrs["body"]); self.caps.pop()
        elif k in {"break", "continue"}:
            frame = next(frame for frame in reversed(self.loops) if n.value in {None, frame.label})
            if k == "continue" and frame.latch is not None:
                self.cleanup(frame.latch[0], site=n, edge=k); self.line(f"goto {frame.latch[1]};"); return
            self.cleanup(frame.scope, site=n, edge=k)
            if frame is self.loops[-1]: self.line(k + ";")
            else: self.line(f"goto {frame.goto(k, self.fresh)};")
        else: self.fail(n, f"Unsupported statement {k}")
    def range_end(self, n):
        """The condition of a range loop that only counts rounds up to a variable,
        whose value goes into a local of its own (UNI_LOOP_END), or None.

        A body that reads the index keeps the end as it is: what Clang knows
        about it removes checks there."""
        from crank_lang.semantics.arena_provenance import walk
        if not (n.attrs["body"] and "step_proof" in n.attrs["body"][-1].attrs): return None
        # a..=b keeps its own condition: the test below is the strict one.
        if n.children[0].value != "<": return None
        index, end = n.children[0].children
        if end.kind != "name": return None
        if any(node.kind == "name" and node.value == index.value
               for statement in n.attrs["body"][:-1] for node in walk(statement)): return None
        held = self.fresh("end")
        self.line(f"{self.ctype(self.ty(end))} {held} = {self.expr(end)}; UNI_LOOP_END({held});")
        return f"({self.place(index)} < {held})"
    def copy_rounds(self, n):
        """On Wasm, in front of a loop that only copies elements: all rounds at once where that is the same (copy_loops)."""
        loop = copy_loop(n)
        if loop is None or self.byte_storage(loop.to.run) is not None or self.byte_storage(loop.source.run) is not None: return
        self.lines.append("#ifdef __wasm__")
        self.line("{"); self.indent += 1
        index, end = self.place(loop.index), self.temporary(Ty("usize"), self.expr(loop.end))
        # Signed: one test, false too where the index is behind the end.
        self.line(f"if ((uni_i64)({end} - {index}) >= {BULK_ROUNDS}) {{"); self.indent += 1
        test, addresses = [], []
        for side in (loop.to, loop.source):
            ty, run = self.ty(side.run), self.place(side.run)
            first, last = index, end
            if side.offset is not None:
                offset = self.temporary(Ty("usize"), self.expr(side.offset))
                last = self.temporary(Ty("usize"), f"{end} {side.sign} {offset}")
                first = f"{index} {side.sign} {offset}"
                # No round's index wraps: neither the last sum nor the first difference does.
                test.append(f"{last if side.sign == '+' else index} >= {offset}")
            if not within(side, loop): test.append(f"{last} <= {self.length(run, ty)}")
            # An address, not a pointer: it may lie outside until the test has passed.
            addresses.append(self.temporary(Ty("u32"), f"(uni_u32)({run}).data + (uni_u32)({first}) * (uni_u32)sizeof({self.ctype(ty.elem)})"))
        to, source = addresses
        size = f"(uni_u32)({end} - {index}) * (uni_u32)sizeof({self.ctype(ty.elem)})"
        # to - source wraps when to is lower: then no store reaches what a later round reads.
        test.append(f"{to} - {source} >= {size}")
        self.line(f"if ({' && '.join(test)}) {{ uni_copy_long((uni_u8 *){to}, (const uni_u8 *){source}, {size}); {index} = {end}; }}")
        self.indent -= 1; self.line("}")
        self.indent -= 1; self.line("}")
        self.lines.append("#endif")
    def loop_body(self, n, body, bindings=None):
        """Emit a loop body and close the loop opened by the caller.

        A labelled break or continue that leaves an inner loop jumps to a C
        label placed here; a loop nobody leaves that way gets no label."""
        frame = LoopFrame(len(self.scopes), n.attrs.get("label"))
        self.loops.append(frame)
        with self.scopes.unchanged_owners(): self.block(body, bindings)
        self.loops.pop()
        if "continue" in frame.targets: self.line(f"{frame.targets['continue']}: ;")
        self.indent -= 1; self.line("}")
        if "break" in frame.targets: self.line(f"{frame.targets['break']}: ;")
    def access_helpers(self):
        lines = []
        for name, plan in (("index", plan_index()), ("range", plan_range())):
            params = ", ".join(f"{'uni_i64' if signed else 'uni_u64'} {param}"
                               for param, signed in plan.parameters)
            result_type = "uni_u64" if plan.result else "void"
            if self.trap_reports: params += " UNI_SITE_PARAMETER"
            failed = ("uni_trap()" if not self.trap_reports else "uni_trap_index(index, length, uni_site)" if name == "index"
                      else 'uni_trap_at("R004", "Range is outside its backing storage", uni_site)')
            lines.append(f"static __attribute__((unused)) {result_type} uni_{name}({params}) {{")
            tests = []
            for check in plan.checks:
                left, right = check.left, str(check.right)
                if check.unsigned:
                    left, right = f"(uni_u64){left}", f"(uni_u64){right}"
                tests.append(f"{left} {check.relation} {right}")
            # One test and one trap let native Clang drop a start <= end test a
            # guard already proved (log-summary: 2.3% of native instructions).
            # On Wasm the joined test reshapes the loop that computed the end
            # (identifier-intern: 5% more instructions), so it keeps two.
            joined, apart = f"    if ({' || '.join(tests)}) {failed};", [f"    if ({test}) {failed};" for test in tests]
            if len(tests) > 1: lines += ["#ifdef __wasm__", *apart, "#else", joined, "#endif"]
            else: lines.append(joined)
            if plan.result: lines.append(f"    return (uni_u64){plan.result};")
            lines.append("}")
        return "\n".join(lines)
    def helper_source(self):
        texts = self.helper_texts = {}  # by C name
        forms = {checked_forms.SUM_BELOW, checked_forms.SUM_AT_MOST, checked_forms.SHORT_SHIFT}
        arithmetic = sorted(helper for helper in self.helpers if helper != WIDE_MULTIPLY and helper not in CLANG_BUILTINS and helper[1] not in forms)
        texts.update((f"uni_{kind}_{name}", text) for (kind, name), text in CLANG_BUILTINS.items() if (kind, name) in self.helpers)
        if WIDE_MULTIPLY in self.helpers or any(operator == "*" and plan_arithmetic(operator, ty).result.bits == 64 for ty, operator in arithmetic):
            texts["__multi3"] = WASM_MULTI3
        for ty, operator in arithmetic:
            plan = plan_arithmetic(operator, ty)
            op, c = plan.kind.value, CTYPES[ty]
            checks = {check.kind: check for check in plan.checks}
            site_parameter = " UNI_SITE_PARAMETER" if self.trap_reports else ""
            def trap(code, message):
                return f'uni_trap_at("{code}", "{message}", uni_site)' if self.trap_reports else "uni_trap()"
            overflow = trap("R002", f"Integer overflow for {ty}")
            if plan.kind == OperationKind.MULTIPLY and plan.result.bits == 64:
                high = self.numeric_literal(plan.result.bounds.upper - 1, Ty(ty))
                if plan.result.signed:
                    low = self.numeric_literal(plan.result.bounds.lower, Ty(ty))
                    body = (f"if (a > 0) {{ if ((b > 0 && a > {high}/b) || (b < 0 && b < {low}/a)) {overflow}; }} "
                            f"else if (a < 0) {{ if ((b > 0 && a < {low}/b) || (b < 0 && a < {high}/b)) {overflow}; }} ")
                else:
                    body = f"if (b && a > {high}/b) {overflow}; "
                body += "return a * b;"
            elif plan.kind == OperationKind.SUBTRACT and not plan.result.signed:
                # As a comparison the C compiler knows a >= b afterwards, which the
                # overflow builtin does not tell it: a bounds test that follows goes.
                body = f"if (a < b) {overflow}; return ({c})(a - b);"
            elif plan.kind in {OperationKind.ADD, OperationKind.SUBTRACT, OperationKind.MULTIPLY}:
                body = f"{c} out; if (__builtin_{op}_overflow(a,b,&out)) {overflow}; return out;"
            elif CheckKind.SHIFT_COUNT in checks:
                bounds = checks[CheckKind.SHIFT_COUNT].bounds
                # An unsigned count needs no lower check (-Wtype-limits).
                low_check = f"b < {bounds.lower} || " if plan.result.signed or bounds.lower > 0 else ""
                body = f"if ({low_check}b >= {bounds.upper}) {{ {trap('R007', f'Shift amount must be in 0..{bounds.upper - 1}')}; }} "
                if CheckKind.OVERFLOW in checks:
                    high = self.numeric_literal((plan.result.bounds.upper - 1) // 2, Ty(ty))
                    bad = f"a > {high}"
                    if plan.result.signed:
                        low = self.numeric_literal(plan.result.bounds.lower // 2, Ty(ty))
                        bad += f" || a < {low}"
                    if bounds.lower >= 0 and bounds.upper <= plan.result.bits:
                        # a * 2**b fits exactly when a lies within the type's
                        # bounds shifted right by b; no doubling loop needed.
                        top = self.numeric_literal(plan.result.bounds.upper - 1, Ty(ty))
                        overflows = f"a > ({top} >> b)"
                        if plan.result.signed:
                            overflows += f" || a < -({top} >> b) - 1"
                        # Clang Wasm keeps the loop: the shorter body shifts
                        # its inlining of callers and costs more there.
                        body += ("\n#ifdef __wasm__\n"
                                 f"for ({c} i=0; i<b; ++i) {{ if ({bad}) {overflow}; a *= 2; }} return a;"
                                 "\n#else\n"
                                 f"if ({overflows}) {{ {overflow}; }} return ({c})((unsigned long long)a << b);"
                                 "\n#endif\n")
                    else:
                        body += f"for ({c} i=0; i<b; ++i) {{ if ({bad}) {overflow}; a *= 2; }} return a;"
                else:
                    body += "return a >> b;"
            elif CheckKind.DIVISION_ZERO in checks:
                body = f"if (b == 0) {trap('R005', 'Division by zero')}; "
                if CheckKind.DIVISION_MIN_NEG_ONE in checks or plan.min_neg_one_result is not None:
                    low = self.numeric_literal(plan.result.bounds.lower, Ty(ty))
                    body += f"if (a == {low} && b == -1) "
                    body += f"return {plan.min_neg_one_result}; " if plan.min_neg_one_result is not None else f"{overflow}; "
                body += f"return a {operator} b;"
            else:
                raise ValueError(f"Unsupported checked operation: {plan.kind}")
            name = f"uni_checked_{ty}_{op}"
            texts[name] = f"static {c} {name}({c} a, {c} b{site_parameter}) {{ {body} }}"
        for ty, form in sorted(helper for helper in self.helpers if helper[1] in forms):
            overflow = f'uni_trap_at("R002", "Integer overflow for {ty}", uni_site)' if self.trap_reports else "uni_trap()"
            name, text = checked_forms.helper_text(ty, form, CTYPES[ty], overflow, " UNI_SITE_PARAMETER" if self.trap_reports else "",
                                                   " UNI_AT(uni_site)" if self.trap_reports else "")
            texts[name] = text
        return "\n".join(texts.values())
    def foreign_header(self):
        """Exact C prototypes for compiling trusted foreign definitions."""
        from crank_lang.frontend.c_interop import declared_c_type, foreign_prototype
        declarations = [declared_c_type(foreign_prototype(fn, fn.attrs["c_symbol"])) + ";" for fn in self.foreign_functions.values()]
        has_sizes = any("size_t" in line for line in declarations)
        if self.provider_enabled:
            declarations = ['#include "uni_allocator_provider.h"', *declarations,
                            *(f"extern const uni_allocator_provider_v1 {n.attrs['c_symbol']};"
                              for n in self.native_providers.values())]
        from crank_lang.frontend.c_interop import c_records_of
        records = c_records_of(self.foreign_functions.values(), self.c_records)
        standard_headers = "#include <stdint.h>\n" + ("#include <stddef.h>\n" if has_sizes or records else "")
        if records:
            # module.c asserts the layout; C++ has no _Static_assert.
            from crank_lang.frontend.c_interop import c_header_records
            declarations = [*c_header_records(records), *declarations]
        if any("bool" in line for line in declarations): standard_headers += "#include <stdbool.h>\n"
        return ("#pragma once\n" + standard_headers + "#ifdef __cplusplus\nextern \"C\" {\n#endif\n"
                + "\n".join(dict.fromkeys(declarations)) + "\n#ifdef __cplusplus\n}\n#endif\n")

    def c_export_wrappers(self):
        """The entry points of export extern "C" fn: C symbols natively, exports of the same name in a Wasm module."""
        from crank_lang.frontend.c_interop import (COMPONENT_REALLOC, WASM_EXPORT_ALLOCATOR, component_export_wrapper, c_error_function, c_export_wrapper,
                                                   c_trap_hook_prototype,
                                                   wasm_export_uses_memory, wasm_export_wrapper)
        component = self.world.exports if self.component else None
        silent_guard = ("uni_provider_entry_guard(&uni_native_provider_runtime);" if self.provider_enabled else
                        "if (uni_foreign_depth) uni_trap();" if self.foreign_functions else "")
        functions = self.surface.functions
        native, wasm = [], []
        for position, function in enumerate(functions):
            self.trap_site = self.ir.functions[function.name]
            reentry = self.trap("R013", "A C export was called during a foreign call of the same thread")
            guard = ((f"if (uni_foreign_depth) {reentry}; " if self.foreign_functions else "")
                     + ("uni_provider_entry_guard(&uni_native_provider_runtime);" if self.provider_enabled else "")
                     if self.trap_reports else silent_guard)
            # A --no-trap build has no checks of addresses: they become the caller's precondition (SPEC.md, "C exports").
            trap = None if self.no_trap else lambda message: self.trap("R012", message)
            def call(arguments, name=function.name): return self.internal_call(name, f"{self.function_symbols[name]}({arguments})")
            native.append(c_export_wrapper(function, call, self.ctype, guard, trap))
            # Pointers, and so C imports, are native-only.
            if component: wasm.append(component_export_wrapper(self.ir.functions[function.name], call, self.ctype, component[position], self.ir.records))
            elif not self.foreign_functions: wasm.append(wasm_export_wrapper(function, call, self.ctype, trap))
            self.trap_site = None
        if component:
            from crank_lang.backends.shared.wasm_component import needs_realloc
            if needs_realloc(component): wasm.append(COMPONENT_REALLOC)
        elif self.profile != "freestanding" and any(map(wasm_export_uses_memory, functions)): wasm.append(WASM_EXPORT_ALLOCATOR)
        includes = [FREESTANDING_C_TYPES] if self.profile == "freestanding" else ["#include <stddef.h>", "#include <stdint.h>"]
        if self.trap_hook:
            native.append(f"{c_trap_hook_prototype(self.ir.c_library)} {{ __atomic_store_n(&uni_trap_hook, hook, __ATOMIC_RELEASE); }}")
        return "\n".join([*includes, "#ifndef __wasm__", *native, "#else", *wasm, "#endif",
                          *(c_error_function(error, c_string) for error in self.surface.errors)])

    def generate(self):
        measure = getattr(self._function_emission_reuse, "generation_timer", None)
        if self.watch_stack is None: self.watch_stack = watches_stack(self, profile=self.profile)
        if measure: measure("stack watch")
        fragments = getattr(self._function_emission_reuse, "fragments", None)
        render = getattr(fragments, "signature_headers", None)
        headers = render() if render else [self.signature(fn) for fn in self.ir.functions.values()]
        signatures = [header + ";" for header in headers]
        if measure: measure("signatures")
        bodies = []
        search = _BodySearch(bodies)
        native_modules = {}
        self.debug_functions = {}
        self.debug_texts = {}  # function -> its body, and the same with names for a debugger
        emission_environment = None
        if self._function_emission_reuse is not None:
            # Module fragments record these dependencies by callee. Only the
            # whole-environment path needs a second walk of every parameter.
            tables = () if getattr(fragments, "records_function_tables", False) else (
                tuple(self.function_symbols.items()), tuple(sorted(self.external_functions)), self.passed_positions())
            emission_environment = (
                self.profile, self.region_enabled, self.region_only,
                self.arena_enabled, self.authority_enabled, self.provider_enabled,
                *tables,
                self.trap_reports, self.release_reports, self.source_folder, self.concurrent,
                tuple(sorted(self.preserved_recursive_functions)),
                self.task_file_pair_experiment, self.task_file_cancel_experiment, self.file_read_deadlines,
                self.parallel_file_writes, self.parallel_io, self.windows_files, self.windows_slice_abi)
            self._function_emission_reuse.set_environment(emission_environment)
        for fn, signature in zip(self.ir.functions.values(), headers, strict=True):
            cached = None
            if self._function_emission_reuse is not None and not self.audit_ir:
                cached = self._function_emission_reuse.lookup(
                    fn, signature,
                    disabled=(self.region_enabled or self.arena_enabled
                              or self.authority_enabled or self.provider_enabled))
            if cached is not None:
                body = cached.text
                self.helpers.update(cached.helpers)
                # The call ABI is identical. Select the correct process
                # runtime for this request, even on a reused body.
                if cached.uses_network:
                    self.uses_network = True
                if cached.uses_process:
                    self.uses_files = self.uses_process = True
            else:
                if self._function_emission_reuse is not None:
                    # Only a miss needs an isolated set to record this body.
                    # Hits contribute their saved helpers directly above.
                    helper_accumulator, self.helpers = self.helpers, set()
                    self._body_uses_process = self._body_uses_network = False
                self.counter = 0
                self.lines=[]; self.env={}; self.caps=[]; self.scopes=CleanupScheduler(); self.loops=[]; self.indent=0
                self.raw_arrays = {}
                self.raw_backings = []
                # One walk for every scan before the body. Nothing up to
                # monotone_offsets changes the IR; emission never sees the index.
                body_index = FunctionIndex(fn)
                if self.region_enabled:
                    for node in body_index.binds:
                        if node.attrs.get("arena_backing_storage"):
                            pointer = self.fresh("region_storage")
                            self.raw_arrays[node.attrs["binding"]] = pointer
                            self.raw_backings.append((node, pointer))
                    for parameter in fn.attrs["params"]:
                        ty = parameter.attrs["type"]
                        if (parameter.attrs["mutable"] or parameter.attrs.get("readonly")) and ty.name == "array" and ty.elem == Ty("u8"):
                            qualifier = "const " if parameter.attrs.get("readonly") else ""
                            self.raw_arrays[parameter.attrs["binding"]] = f"(({qualifier}unsigned char *)arg_{parameter.value})"
                self.return_type=fn.attrs["return"]
                if self.audit_ir:
                    self.cleanup_function = fn
                    self.index_sites = {}
                    if self.kept_checks is None:
                        self.kept_checks = []
                    first_check = len(self.kept_checks)
                from crank_lang.semantics.place_addresses import address_taken_bindings
                self.address_taken = address_taken_bindings(fn, self.ir, index=body_index)
                self.reset_bounds_facts(fn, body_index)
                self.shared_slices = {p.attrs["binding"] for p in fn.attrs["params"]
                                      if p.attrs["type"].name == "slice" and not p.attrs["mutable"]
                                      and not p.attrs.get("readonly") and p.attrs["binding"] not in self.address_taken}
                self.call_count_sums = call_count_additions(fn, self.ir.functions, self.ir.call_parts)
                if self.audit_ir and self.call_count_sums:
                    from crank_lang.ir import call_count_audit
                    call_count_audit.verify(self.ir.functions, self.call_count_sums, owner=fn)
                self.accumulator_operations = bounded_accumulator_operations(fn, self.ir.functions, self.ir.call_parts)
                if self.audit_ir and self.accumulator_operations:
                    from crank_lang.ir import accumulator_audit
                    accumulator_audit.verify(self.ir, (fn,), self.accumulator_operations)
                # It proves differences of two names only: a body without one has no answer.
                self.monotone_differences = monotone_offsets(fn) if body_index.differences else frozenset()
                del body_index
                if self.audit_ir and self.monotone_differences:
                    from crank_lang.ir import loop_verify
                    loop_verify.offsets((fn,), self.monotone_differences)
                self.internal_result = (fn.value in self.typed_void_results
                                        or fn.value in self.typed_word_results)
                self.owned_params=[(f"arg_{p.value}",p.attrs["type"]) for p in fn.attrs["params"] if not p.attrs["mutable"] and not p.attrs.get("readonly") and owns(p.attrs["type"],self.ir.records)]
                for p in fn.attrs["params"]:
                    self.env[p.value] = f"(*arg_{p.value})" if p.attrs.get("readonly") or (p.attrs["mutable"] and p.attrs["type"].name != "slice") else f"arg_{p.value}"
                self.slice_length_facts = [self.env[p.value] for p in fn.attrs["params"] if p.attrs["type"].name == "slice"]
                descriptors = []
                snapshots = self.windows_slice_locals(fn)
                for p in fn.attrs["params"]:
                    if p.attrs["binding"] in self.passed_buffers(fn):
                        self.env[p.value] = f"arg_{p.value}"
                        descriptors.append(f"    const {self.ctype(p.attrs['type'])} arg_{p.value} __attribute__((unused)) = "
                                           f"{{.data=data_{p.value}, .len=len_{p.value}}};")
                    elif p.value in snapshots:
                        descriptors.append(f"    {self.ctype(p.attrs['type'])} arg_{p.value} __attribute__((unused)) = "
                                           f"incoming_{p.value};")
                if fn.attrs.get("using"): self.caps=[(fn.attrs["using"],"u_context")]
                self.public_entry = fn.value in self.external_functions
                self.destroys = fn.attrs["params"][0] if "destroys" in fn.attrs else None
                if self.debug_lines:
                    self.trap_site = fn
                    self.debug_bindings = []
                    self.debug_functions[self.function_symbols[fn.value]] = dict(
                        name=self.names.text(fn.value), file=str(fn.token.file), line=fn.token.line,
                        bindings=self.debug_bindings)
                    for param in fn.attrs["params"]:
                        self.debug_binding(param, parameter=True)
                self.line(signature)
                self.current_signature = signature
                header = self.lines[-1]
                self.joined, self.joined_exit = self.joined_arm(fn.children), None
                self.file_groups = None
                if self.task_file_pair_experiment and self.memory_limit is None:
                    self.file_groups = self.task_file_groups(fn)
                vector_body = self._native_simd_int and self.native_simd_body(fn)
                plan = None
                if (self._native_simd and not vector_body and not self.audit_ir and not self.debug_lines
                        and not self.no_trap and fn.attrs.get("specialization_identity")):
                    from crank_lang.backends.c.simd_slice import transfer
                    plan = transfer(fn, self.ir)
                if plan is not None:
                    self.block(fn.children, simd_copy=(fn.attrs["params"], plan))
                else:
                    self.block(fn.children)
                if vector_body:
                    self.line("#endif")
                if descriptors:
                    if self.debug_lines: descriptors = map(self.mark_line, descriptors)
                    body_start = self.lines.index(header) + 2  # a spawn puts its thunk before the header
                    self.lines[body_start:body_start] = descriptors
                if self.return_type != VOID and diverges(fn.children) and not diverges(fn.children, loops=False):
                    # Only a while true keeps control from the end, which C cannot see through the emitted test.
                    self.lines.insert(-1, "    __builtin_unreachable();")
                body = mark_unused_names("\n".join(self.lines))
                if self._function_emission_reuse is not None:
                    cached = self._function_emission_reuse.capture(
                        fn, signature, body, self.helpers, uses_process=self._body_uses_process,
                        uses_network=self._body_uses_network,
                        disabled=(self.region_enabled or self.arena_enabled
                                  or self.authority_enabled or self.provider_enabled))
                    helper_accumulator.update(self.helpers)
                    self.helpers = helper_accumulator
            atomic = self.atomic_body(fn, signature)
            if atomic is not None:
                body = self.lower_atomic(fn, body, atomic)
            if self.audit_ir:
                from crank_lang.tooling.bounds_report import verify_emitted_checks
                verify_emitted_checks(fn, body, self.index_sites, self.kept_checks[first_check:])
            search.append(body, cached)
            module = str(fn.token.file or "<memory>")
            native_modules.setdefault(module, []).append((fn, body, signature))
        if measure: measure("bodies")
        changing = search.directory_changes(self.ir.functions.values()) if getattr(self, "uses_dirs", False) else ()
        if changing:
            # Under --wasi a directory asks for the right to change it only when the program can.
            from crank_lang.semantics.host_uses import library_roots
            self.changes_dirs = not changing.isdisjoint(self.host_uses().reachable(library_roots(self.ir)[1]))
        function_body_count = len(bodies)
        from crank_lang.frontend.c_interop import callback_wrapper
        for name, fn in self.foreign_functions.items():
            if fn.attrs.get("callback") and name in self.function_symbols:
                bodies.append(callback_wrapper(fn, self.function_symbols[name]))
        if self.c_exports: bodies.append(self.c_export_wrappers())
        manifest = {}
        if self.c_exports:
            from crank_lang.frontend.export_surface import manifest as export_manifest
            manifest.update(export_manifest(self.surface))
        if "main" in self.ir.functions:
            fn=self.ir.functions["main"]
            if fn.attrs["params"] or fn.attrs.get("using") or not entry_result(fn.attrs["return"]):
                self.fail(fn,"main must take no parameters/capability and return void, i32, E!void or E!i32")
            ret=fn.attrs["return"]
            main_call = self.internal_call("main", self.function_symbols["main"] + "()")
            if ret == VOID: entry=main_call + "; return 0;"
            elif ret.name=="error":
                if self.profile == "freestanding": report = ""  # it has no output
                else:
                    # The only reader of the messages: the table exists for a fallible main alone.
                    table = ", ".join(self.text(message) for message in error_messages(self.ir.records, ret))
                    report = (f" static const uni_str messages[] = {{{table}}};"
                              f" uni_write(messages[r.failed - 1]); uni_write({self.text(chr(10))});")
                entry=f"{self.ctype(ret)} r={main_call}; if(r.failed) {{{report} return 1; }} return " + ("r.value;" if ret.elem!=VOID else "0;")
            else: entry="return " + main_call + ";"
            guard = ("uni_provider_entry_guard(&uni_native_provider_runtime); " if self.provider_enabled else
                     "if (uni_foreign_depth) uni_trap(); " if self.foreign_functions else "")
            bodies.append("int uni_run(void) { " + guard + entry + " }")
            startup = "UNI_WATCH_MAIN(0); " if self.watch_stack else ""
            if search.has(LISTEN_CALL):
                # Before anything else: the grant leaves the environment (c_listener_runtime.h).
                hide = "#if defined(_WIN32) && defined(_MSC_VER)\n    uni_listen_hide(envp, \"crank_listen=\");\n#endif\n" if search.os_host() else ""
                startup = "\n#ifdef UNI_LISTEN_START\n" + hide + "    uni_listen_start();\n#endif\n" + startup
            if search.has(SERVE_CALL):
                hide = "#if defined(_WIN32) && defined(_MSC_VER)\n    uni_listen_hide(envp, \"crank_serve=\");\n#endif\n" if search.os_host() else ""
                startup = "\n#ifdef UNI_SERVE_START\n" + hide + "    uni_serve_start();\n#endif\n" + startup
            if self.profile == "hosted":
                # Register once in main, even when the workload allocates nothing.
                startup += "\n#ifdef UNI_ALLOC_PROFILE\n    if (atexit(uni_alloc_profile_dump)) return 1;\n#endif\n"
                startup += "\n#ifdef _WIN32\n    uni_binary_stdio();\n#endif\n"
            if search.os_host():
                bodies.append("#ifndef __wasm__\n#if defined(_WIN32) && defined(_MSC_VER)\n"
                              "int wmain(int argc, unsigned short **argv, unsigned short **envp) {\n"
                              "    uni_os_envp = envp;\n#else\nint main(int argc, char **argv) {\n#endif\n"
                              + startup + "uni_os_argc = argc; uni_os_argv = argv; return uni_run(); }\n#endif")
            else:
                bodies.append("#ifndef __wasm__\nint main(void) { " + startup + "return uni_run(); }\n#endif")
            manifest["__run"]={"symbol":"uni_run","params":[],"return":"i32"}
        for i,fn in enumerate(self.ir.tests):
            manifest[f"__test_{i}"]={"symbol":"uni_"+fn.value,"params":[],"return":"void","test_name":fn.attrs["test_name"]}
        if self.ir.tests and self.profile != "freestanding":
            # crank test reads these around a test that returns; __wasm__ exports them by name.
            readers = [("crank_live_allocations", self.live_count())]
            if self.memory_limit is not None: readers.append(("crank_live_bytes", self.counter_value("uni_live_bytes")))
            for reader, value in readers:
                bodies.append(f'#ifdef __wasm__\n__attribute__((export_name("{reader}")))\n#endif\n'
                              f"uni_u64 {reader}(void) {{ return {value}; }}")
        if self.watch_stack and self.ir.tests:
            # A test runs inside its host, not under main, and crank test asks for the same watch.
            bodies.append(r"""#if !defined(__wasm__) && !defined(UNI_MACOS_TEST_WATCH)
void crank_watch_stack(void) { UNI_WATCH_MAIN(1); }
#if defined(_WIN32) && defined(_MSC_VER)
/* Report after SEH unwinds to the runner frame. All other exceptions
   continue to ctypes, including access violations and ordinary traps. */
void crank_run_guarded(void (*test)(void)) {
    __try { test(); }
    __except (_exception_code() == 0xc00000fdUL) {
        fputs("error[R011]: Stack overflow\n", stderr);
        fflush(stderr);
        fflush(stdout);
        __builtin_trap();
    }
}
#endif
#endif""")
        if measure: measure("entry and wrappers")
        header=self.runtime_text("c_runtime.h")
        if self.preserved_recursive_functions:
            header = PRESERVE_RECURSIVE + header
        if self.memory_limit is not None:
            header = apply_memory_limit("c_runtime.h", header)
        if self.concurrent:
            self.note_runtime("c_arena_slots_runtime.h")
            header = c_concurrent.concurrent_runtime(header, self.memory_limit is not None)
        if self.trap_hook:
            header = with_trap_hook(header)
            self.note_runtime("c_trap_hook.h")
        if self.release_reports: header = "#define UNI_RELEASE_REPORTS 1\n" + header
        if self.trap_reports:
            marker = "/* Runtime identity namespace;"
            if marker not in header: raise ValueError("c_runtime.h has no place for c_trap_report.h")
            report = self.runtime_text("c_trap_report.h")
            self.note_runtime("c_wasm_stack_report.h")
            report = report.replace("/* c_wasm_stack_report.h */\n", wasm_stack_report(), 1)
            header = header.replace(marker, report + marker, 1)
        elif self.wasm_stack_report:
            marker = "/* Runtime identity namespace;"
            if marker not in header: raise ValueError("c_runtime.h has no place for c_wasm_stack_report.h")
            self.note_runtime("c_wasm_stack_report.h")
            report = f"#ifdef __wasm__\n#define UNI_WASM_STACK_REPORT_ONLY 1\n{wasm_stack_report()}#endif\n"
            header = header.replace(marker, report + marker, 1)
        if self.watch_stack: header = "#define UNI_WATCH_STACK 1\n" + header
        if self.arena_enabled:
            arena_runtime = self.runtime_text("c_arena_runtime.h")
            if self.memory_limit is not None:
                arena_runtime = apply_memory_limit("c_arena_runtime.h", arena_runtime)
            if self.concurrent:
                arena_runtime = c_concurrent.concurrent_arena_runtime(arena_runtime, self.memory_limit is not None)
            if self.provider_enabled:
                for name in ("uni_release", "uni_allocate_from", "uni_allocate_like"):
                    arena_runtime = arena_runtime.replace(name + "(", "uni_builtin_" + name[4:] + "(")
                self.provider_abi_header = self.runtime_text("uni_allocator_provider.h")
                abi = self.provider_abi_header
                provider = self.runtime_text("c_provider_runtime.h")
                if self.trap_hook:
                    silent = "uni_provider_trap(void) { abort(); }"
                    if silent not in provider: raise ValueError("c_provider_runtime.h has no place for the trap hook")
                    provider = provider.replace(silent, "uni_provider_trap(void) { uni_trap(); }")
                domains = self.runtime_text("c_provider_domains.h")
                if self.concurrent:
                    provider = c_concurrent.concurrent_provider_runtime(provider)
                    domains = c_concurrent.concurrent_provider_domains(domains)
                arena_runtime += "\n" + provider.replace('#include "uni_allocator_provider.h"', abi) + "\n" + domains
            if self.region_only:
                header = "#define UNI_FREESTANDING 1\n" + header + "\n#define UNI_REGION_ONLY 1\n" + arena_runtime
            else:
                start = header.index("#define UNI_ALLOCATION_LIMIT")
                end = header.index('#ifdef __wasm__\n__attribute__((import_module("env"), import_name("read")))', start)
                header = header[:start] + arena_runtime + "\n" + header[end:]
        if self.profile == "freestanding" and not self.region_only:
            header = "#define UNI_FREESTANDING 1\n" + header
        if self.no_trap:
            # The arena runtime refuses instead of trapping (c_arena_runtime.h).
            header = "#define UNI_NO_TRAP 1\n" + header
        if any(self.carries_data(fn.attrs["return"]) for fn in self.ir.functions.values()): header += c_error_data.RUNTIME
        if self.arena_enabled and not self.region_only:
            arena_read = self.runtime_text("c_arena_read_runtime.h")
            header += "\n" + (c_concurrent.concurrent_arena_read_runtime(arena_read) if self.concurrent else arena_read)
        has_fibers = self.parallel_io and any(
            re.search(r"(?m)^[ \t]*uni_task_io_mixed\(", body) for body in bodies)
        if has_fibers:
            marker = "/* A debug build reports the first trap in source order"
            trap = "void uni_trap_turn(void) {"
            if header.count(marker) != 1 or header.count(trap) != 1:
                raise ValueError("missing native I/O scheduler hooks")
            header = header.replace(marker, "#define UNI_TASK_IO_FIBERS 1\n" +
                                    self.runtime_text("c_task_io_fibers.h") + "\n" + marker)
            header = header.replace(trap, trap + "\n    uni_task_io_trap_turn();")
            header = ("#if defined(__APPLE__)\n#define _DARWIN_C_SOURCE 1\n#define _XOPEN_SOURCE 700\n"
                      "#elif defined(__linux__) && !defined(_GNU_SOURCE)\n#define _GNU_SOURCE 1\n#endif\n" + header)
        has_grant_group = self.task_file_pair_experiment and any(
            re.search(r"(?m)^[ \t]*uni_task_grant_group\(", body) for body in bodies)
        if getattr(self, "uses_network", False):
            # Include on cached body hits too. The launcher creates these
            # private pipe ends before compiling its temporary guest.
            if getattr(self, "_network_pipes", None) is not None:
                source, sink = self._network_pipes
                header += f"\n#define UNI_NET_INPUT {source}\n#define UNI_NET_OUTPUT {sink}\n"
                if self._network_request:
                    header += f"#define UNI_NET_REQUEST {int(self._network_request)}\n"
            if getattr(self, "_network_grants", None) is not None:
                descriptors = ", ".join(map(str, self._network_grants))
                header += f"\n#define UNI_NET_GRANTS {descriptors}\n"
            if getattr(self, "_windows_network_grants", None) is not None:
                handle, count = self._windows_network_grants
                header += f"\n#define UNI_NET_WIN_CONFIG {handle}ULL\n#define UNI_NET_WIN_COUNT {count}\n"
                header += self.runtime_text("c_process_windows_prelude.h")
                header += "\n" + self.runtime_text("c_network_grants_windows.h")
            if has_grant_group or has_fibers:
                header += "\n#define UNI_NET_SUSPEND 1\n"
            grant_header = ("c_worker_grants.h" if getattr(self, "worker_network", False) == "slots"
                            else "c_network_grants.h")
            if getattr(self, "wasi_socket", False) != "grants":
                header += "\n" + self.listener_runtime(self.runtime_text(grant_header), search, has_grant_group or has_fibers)
            elif search.has(LISTEN_CALL):
                header += "\n" + LISTEN_ABSENT
            if getattr(self, "wasi_socket", False) == "grants" and search.has(SERVE_CALL): header += "\n" + SERVE_ABSENT
            # -std=c11 hides unsetenv unless this precedes the first include.
            if getattr(self, "listens", False): header = "#define _DEFAULT_SOURCE 1\n" + header
            # Expose accept4 on Linux and kevent64 on Darwin before libc headers.
            if getattr(self, "serves", False):
                header = ("#if defined(__APPLE__) && !defined(_DARWIN_C_SOURCE)\n#define _DARWIN_C_SOURCE 1\n"
                          "#elif defined(__linux__) && !defined(_GNU_SOURCE)\n#define _GNU_SOURCE 1\n#endif\n" + header)
            if getattr(self, "wasi_socket", False):
                mode = WASI_SOCKET_MODES[self.wasi_socket][0]
                header += f"\n#define UNI_SOCKET_MODE {mode}\n" + self.runtime_text("c_wasi_socket.h")
                if self.wasi_socket == "grants":
                    header += "\n" + self.runtime_text("c_wasi_grants.h")
            else:
                network = self.runtime_text("c_network_runtime.h")
                header += "\n" + network.replace('#include "c_network_windows.h"', self.runtime_text("c_network_windows.h"))
        timed_file = getattr(self, "uses_files", False) and search.has("uni_file_read_cancel(")
        if getattr(self, "uses_files", False):
            # -std=c11 hides openat, fsync and O_NOFOLLOW unless this precedes the first include.
            header = "#define _DEFAULT_SOURCE 1\n" + header
            if getattr(self, "changes_dirs", False): header = "#define UNI_DIR_CHANGES 1\n" + header
            if getattr(self, "reads_at", False):
                header = "#define UNI_FILE_AT 1\n" + header
            nowait = (timed_file or self.task_file_cancel_experiment or self.file_read_deadlines
                      or (getattr(self, "reads_at", False) and search.has("uni_file_read_at_cancel(")))
            if nowait or search.has("uni_file_writeback("):
                header = ("#if defined(__linux__) && !defined(__wasm__) && !defined(_GNU_SOURCE)\n"
                          "#define _GNU_SOURCE 1\n#endif\n" + header)
            if nowait:
                header += "\n" + self.runtime_text("c_nowait_read.h")
            if getattr(self, "reads_at", False) or getattr(self, "uses_file_time", False):
                header += "\n#ifdef _WIN32\n" + self.runtime_text("c_process_windows_prelude.h") + "\n#endif\n"
            if getattr(self, "uses_file_time", False):
                header += "\n#ifndef __wasm__\n" + self.runtime_text("c_file_time_runtime.h") + "\n#endif\n"
            header += "\n" + self.runtime_text("c_files_runtime.h")
        # Token-aware streams need Linux host declarations even without
        # the file runtime or any file grant.
        timed_stdin = search.has("uni_stdin_read_cancel(")
        timed_stdout = search.has("uni_stream_write_cancel(")
        if (timed_file or timed_stdin or timed_stdout) and not getattr(self, "uses_files", False):
            header = "#if defined(__linux__) && !defined(__wasm__)\n#define _DEFAULT_SOURCE 1\n#endif\n" + header
        if timed_stdout:
            header += "\n" + self.runtime_text("c_cancel_stream_write.h")
        if timed_file or timed_stdin:
            header += "\n#if defined(__linux__) && !defined(__wasm__)\n"
            if timed_file: header += "#define UNI_TOKEN_FIFO_READ 1\n"
            if timed_stdin: header += "#define UNI_TOKEN_STDIN_READ 1\n"
            header += self.runtime_text("c_cancel_file_read.h") + "\n#endif\n"
        has_pair = self.task_file_pair_experiment and any(
            re.search(r"(?m)^[ \t]*uni_task_file_pair\(", body) for body in bodies)
        has_group = has_grant_group or has_fibers or (self.task_file_pair_experiment and any(
            re.search(r"(?m)^[ \t]*uni_task_(?:file|file_compute|mixed)_group\(", body) for body in bodies))
        has_single = self.task_file_cancel_experiment and any(
            re.search(r"(?m)^[ \t]*uni_task_file_slot \w+ = uni_task_file_single_enter\(\);", body) for body in bodies)
        if self.parallel_io and not (has_pair or has_group):
            raise ValueError("--parallel-io requires 2 to 32 adjacent independent I/O tasks "
                             "in a supported parallel join_all scope")
        if self.parallel_file_writes and not (has_pair or has_group):
            raise ValueError("--parallel-file-writes requires 2 to 8 adjacent direct fs.write literal spawns "
                             "in a top-level parallel join_all scope with implicit joins")
        if self.file_read_deadlines and self.task_file_pair_experiment:
            if not any(re.search(r"(?m)^[ \t]*uni_task_file_control \*\w+ = uni_task_file_group_enter\(", body)
                       for body in bodies):
                raise ValueError("--file-read-deadlines with --parallel-file-reads requires a time.cancel_after "
                                 "parallel group of 2 to 8 implicitly joined tasks forwarding fs.read or fs.read_at")
        if self.file_read_deadlines and not self.task_file_pair_experiment:
            if not any(re.search(r"(?m)^[ \t]*uni_task_file_slot \w+ = uni_task_file_deadline_enter\(", body)
                       for body in bodies):
                raise ValueError("--file-read-deadlines requires a time.cancel_after scope with one implicitly joined "
                                 "task forwarding fs.read or fs.read_at")
            header += self.task_file_cancel_runtime()
            header += "\n" + self.runtime_text("c_task_file_cancel.h")
        elif has_pair or has_group or has_single:
            # Keep source without eligible file calls unchanged, including on an emitted-body
            # cache hit. The alternate branch at each spawn is an immediate call.
            # A caller-only executor still needs the cancellation slots. The
            # runtime skips the identity guard and pool with fewer than two threads.
            minimum = 1 if self.task_file_cancel_experiment else 2
            target = "defined(_WIN32) && !defined(__wasm__)" if self.windows_files else self.task_file_target
            header += (f"\n#if {target}"
                       f" && UNI_THREADS >= {minimum} && !defined(UNI_MEMORY_LIMIT)\n"
                       "#define UNI_TASK_FILE_PAIR_ENABLED 1\n")
            if has_group:
                if self.parallel_io:
                    from crank_lang.semantics.task_io import MAX_IO_GROUP as limit
                else:
                    from crank_lang.semantics.task_file_candidates import MAX_FILE_READS as limit
                header += f"#define UNI_TASK_FILE_LIMIT {limit}\n"
            if self.task_file_cancel_experiment:
                header += self.task_file_cancel_runtime()
            if has_single:
                # The Windows adapter borrows a synchronous byte pipe. Keep
                # pair dispatch disabled even in a module with both shapes.
                header += ("\n#elif defined(_WIN32) && UNI_THREADS >= 1 && !defined(UNI_MEMORY_LIMIT)\n"
                           "#define UNI_TASK_FILE_PAIR_ENABLED 0\n#define UNI_TASK_WIN_PIPE 1\n")
                header += self.runtime_text("c_process_windows_prelude.h")
                header += "\n" + self.runtime_text("c_cancel_windows_pipe.h")
            header += "\n#else\n#define UNI_TASK_FILE_PAIR_ENABLED 0\n#endif\n"
            if self.task_file_cancel_experiment:
                header += "\n#if UNI_TASK_FILE_PAIR_ENABLED || defined(UNI_TASK_WIN_PIPE)\n"
                header += self.runtime_text("c_task_file_cancel.h") + "\n#endif\n"
            if has_pair or has_group:
                header += "#if UNI_TASK_FILE_PAIR_ENABLED\n" + self.task_file_identity()
                if has_group:
                    header += "\n" + self.runtime_text("c_task_file_group.h")
                    if has_grant_group:
                        header += "\n" + self.runtime_text("c_task_grant_group.h")
                header += "\n#endif\n"
        if getattr(self, "uses_dirs", False):
            directories = self.runtime_text("c_dir_runtime.h")
            windows_directories = self.runtime_text("c_process_windows_prelude.h")
            windows_directories += "\n" + self.runtime_text("c_dir_windows.h")
            header += "\n" + directories.replace('#include "c_dir_windows.h"', windows_directories)
            if search.has("uni_dir_lock("):
                header += "\n" + self.runtime_text("c_file_locks_runtime.h")
                header += "\n" + self.runtime_text("c_dir_lock_runtime.h")
        # Inspect emitted bodies so cached function emission retains the dependency.
        self.uses_random = search.has("uni_random_fill(")
        if self.uses_random:
            header += "\n" + self.runtime_text("c_random_runtime.h")
        if getattr(self, "uses_process", False):
            # POSIX_SPAWN_SETSID for Linux group timeouts.
            header = "#if defined(__linux__) && !defined(_GNU_SOURCE)\n#define _GNU_SOURCE 1\n#endif\n" + header
            header += "\n#ifdef _WIN32\n" + self.runtime_text("c_process_windows_prelude.h")
            for runtime in ("c_process_windows_args.h", "c_process_windows_spawn.h", "c_process_windows_runtime.h"):
                header += self.runtime_text(runtime) + "\n"
            header += "#else\n" + self.runtime_text("c_process_runtime.h") + "\n#endif\n"
            if search.has("uni_process_pipeline("):
                header += self.runtime_text("c_process_pipeline.h") + "\n"
            if search.has("uni_process_inherit("):
                header += self.runtime_text("c_process_inherit.h") + "\n"
            # A program that stops children need not start any: it may only hold an empty process.Children.
            if any(search.has(marker) for marker in ("uni_process_start(", "uni_process_stop(", "uni_process_wait_any(")):
                header += self.runtime_text("c_process_children.h") + "\n"
        if search.has("uni_enlarge("):
            header += ENLARGE_C.replace("ALLOCATE(", "uni_allocate_like(now.data, " if self.arena_enabled else "uni_allocate(")
        if search.os_host():
            header += OS_HOST_C
        if measure: measure("runtime selection")
        structs = ""
        if self.c_records:
            from crank_lang.frontend.c_interop import c_struct_definitions
            structs = "#include <stddef.h>\n" + "\n".join(c_struct_definitions(self.c_records, self.c_arrays)) + "\n"
        if self.foreign_functions:
            if not self.provider_enabled:
                header += "\n#include <stdint.h>\n#include <errno.h>\n#if defined(__wasm__) && !defined(__wasm_atomics__)\n#define UNI_FOREIGN_DEPTH_STORAGE UNI_RUNTIME_STORAGE\n#else\n#define UNI_FOREIGN_DEPTH_STORAGE UNI_RUNTIME_STORAGE _Thread_local\n#endif\n/* Foreign calls this runtime is inside on this thread (INTEROP-DESIGN A.3). */\nUNI_FOREIGN_DEPTH_STORAGE unsigned uni_foreign_depth UNI_RUNTIME_INIT(= 0);\n"
            from crank_lang.frontend.c_interop import import_declarations
            prototypes = import_declarations(self.foreign_functions.values())
            if "size_t" in prototypes: header += "#include <stddef.h>\n"
            header += structs + prototypes
        elif structs and self.profile == "freestanding":
            header += "\n" + FREESTANDING_C_TYPES + structs.removeprefix("#include <stddef.h>")
        elif structs:
            header += "\n#include <stdint.h>\n" + structs
        if self.provider_enabled:
            header += "\n" + "\n".join(f"extern const uni_allocator_provider_v1 {n.attrs['c_symbol']};" for n in self.native_providers.values()) + "\n"
        tables = self.static_table_definitions()
        tables = {name: tables[name] for name in sorted(tables)}
        self.types = self.ordered_types()
        declared = "\n".join([*(v[1] for v in self.types.values()), *tables.values()]) + "\n"
        access_helpers = self.access_helpers() + "\n"
        helpers = access_helpers+self.helper_source()+"\n"
        emitted = [declared, helpers, *signatures]
        self.small_integers = frozenset(name for name, c_name in _SMALL_INTEGERS.items()
                                        if any(c_name in text for text in emitted) or search.has(c_name))
        # Declaration order and the small integer set are now fixed. Both
        # targets, fragment replay and the native scalar checks use this order.
        layout_types = self.layout_types()
        if self._function_emission_reuse is not None:
            reuse_layouts = getattr(fragments, "reuse_layouts", None)
            if reuse_layouts is not None: reuse_layouts(layout_types)
        support=small_integer_typedefs(self.small_integers)+declared+self.layout_assertions(layout_types)+"\n"+helpers
        prints_floats = "uni_float(" in support or search.has("uni_float(")
        # Clang can fold the formatter's 64-bit arithmetic into a 128-bit
        # multiply, which on wasm32 calls __multi3.
        if prints_floats and WASM_MULTI3 not in support: support = WASM_MULTI3+"\n"+support
        runtime = include_float_formatter(header, prints_floats) + "\n"
        if prints_floats: self.note_runtime("c_pow5_tables.h", "c_float_ryu.h")
        if self.debug_lines: runtime += HIDDEN_LOCAL
        prelude = runtime + support
        if self.debug_lines: self.macro_words = macro_words(prelude)
        if measure: measure("declarations")
        # The order of a unit comes from its source alone: specialisations are
        # created in the order in which the program meets them.
        for parts in native_modules.values():
            parts.sort(key=lambda part: (part[0].token.line, part[0].token.col, self.function_symbols[part[0].value]))
        # Native units are split per source module. A function referenced only
        # inside its own unit keeps static linkage so Clang can inline and drop
        # it; one referenced from another unit, the shared prelude or the entry
        # stays hidden with external linkage.
        native_entry = "\n".join(bodies[function_body_count:]) + "\n"
        # A text refers to functions, by IR name, and to definitions, by C name.
        definitions = self.unit_definitions(tables)
        named = {self.function_symbols[fn.value]: fn.value for fn in self.ir.functions.values()} | {name: name for name in definitions}
        # The names are the same for every text of this program, so their form is judged once.
        generated = all(map(_GENERATED_PREFIXES, named))
        def referenced(text): return referenced_names(text, named, generated)
        if self._function_emission_reuse is not None:
            referenced = self._function_emission_reuse.references(named, referenced)
        # Host capability functions (core.host) are a few field copies and
        # masks called once per process from main; separate units would keep
        # Clang from inlining them, so every unit gets them as static inline.
        capability_inline = [(fn, body, signature) for parts in native_modules.values()
                             for fn, body, signature in parts
                             if fn.attrs.get("capability_module") and fn.value not in self.external_functions]
        inlined = {fn.value for fn, _, _ in capability_inline}
        native_modules = {name: kept for name, parts in native_modules.items()
                          if (kept := [part for part in parts if part[0].value not in inlined])}
        # Each text is scanned once: the cost must not grow with units times bodies.
        needs = {name: referenced(text) for name, text in definitions.items()}
        runtime_references = referenced(runtime) - definitions.keys()
        entry_references = referenced(native_entry)
        references = {fn.value: referenced(body) for parts in native_modules.values() for fn, body, _ in parts}
        unit_of = {fn.value: name for name, parts in native_modules.items() for fn, _, _ in parts}
        pinned = set(self.external_functions) | self.native_shared_functions | runtime_references.union(entry_references, *needs.values())
        shared = pinned - inlined
        _share_cross_unit_calls(shared, references, unit_of)
        # Each unit is compiled alone (no LTO by default), so a call into another
        # unit cannot be inlined. A small leaf that other units call is instead
        # defined static inline in each unit that calls it: every caller can
        # inline it. Only bundled core leaves qualify: an edit of a user leaf
        # would recompile every caller and would drop the UNI_SINGLE_CALL mark
        # that keeps its inlining under ThinLTO.
        leaf_bodies = {fn.value: body for parts in native_modules.values() for fn, body, _ in parts
                       if fn.value in shared and fn.value not in pinned and fn.attrs.get("core_module")}
        # A context function with one call (io.read_all) is a leaf even when it
        # calls capability functions, which every unit has inline. Copied and
        # marked UNI_SINGLE_CALL, it is inlined before its caller is optimized,
        # as the builtin it replaced was; inlined only at link time it cost
        # nbody 4.5% and packets 0.6%. Stream and file functions stay shared:
        # copying fs.read_at cost kv 2.4%.
        def context_leaf(name):
            return name in self.single_call_functions() and bool(self.ir.functions[name].attrs.get("using"))
        header_inline = {name for name, body in leaf_bodies.items()
                         if references[name] - definitions.keys() - (inlined if context_leaf(name) else set()) <= {name}
                         and body.count("\n") <= NATIVE_HEADER_INLINE_LINES}
        def native_linkage(fn, text):
            thunks, end, text = text.rpartition(TASK_THUNK_END + "\n")
            return thunks + end + function_linkage(fn, text)
        def function_linkage(fn, text):
            # Only a unit-local copy can be forced inline; a symbol another
            # unit links against keeps an ordinary definition.
            forced = text.startswith(ALWAYS_INLINE)
            text = text.removeprefix(ALWAYS_INLINE).removeprefix("static inline ").removeprefix("static ")
            single = "UNI_SINGLE_CALL " if fn.value in self.single_call_functions() else ""
            if fn.value in header_inline:
                return single + "static inline " + text
            if fn.value in self.external_functions:
                return text
            if fn.value in shared:
                return single + '__attribute__((visibility("hidden"))) ' + text
            return (ALWAYS_INLINE if forced else "static ") + text
        # The common header is the runtime, which only a change of what the
        # program asks of it changes (arena, files, float printing, threads, C
        # imports). Every unit brings the types, tables, helpers and inline
        # functions it uses and declares the shared functions it defines or
        # calls, so a new or changed one changes only the units that use it,
        # not every object key.
        shared_signatures = {fn.value: native_linkage(fn, signature) + ";"
                             for fn, signature in zip(self.ir.functions.values(), signatures)
                             if fn.value in shared and fn.value not in header_inline}
        needs |= {name: referenced(text) for name, text in shared_signatures.items()}
        if self._function_emission_reuse is not None:
            keep_support = getattr(fragments, "keep_support", None)
            if keep_support is not None:
                keep_support(runtime, definitions.values(), shared_signatures.values(), native_entry)
        # The declaration and the body of each function that its callers inline.
        inline_functions = {fn.value: ("", self.debug_names(fn, native_linkage(fn, body))) for parts in native_modules.values()
                            for fn, body, _ in parts if fn.value in header_inline}
        inline_functions |= {fn.value: (signature + ";", self.debug_names(fn, body)) for fn, body, signature in capability_inline}
        needs |= {name: references[name] if name in references else referenced(body) for name, (_, body) in inline_functions.items()}
        if measure: measure("native references and linkage")
        def prologue(names, given=frozenset()):
            return _native_prologue(names, given, needs, inline_functions, definitions,
                                    shared_signatures, self.function_symbols)
        pointers = '_Static_assert(sizeof(void *) == 8 && _Alignof(void *) == 8, "unsupported pointer ABI");'
        scalars = [line for ty in layout_types if ty not in self.types and ty.name not in self.small_integers
                   for line in self.layout_assertion(ty, "native64")]
        common, given = prologue(runtime_references)
        self.native_header = self.with_debug_lines(runtime + "\n".join([pointers, *scalars, access_helpers]) + common)
        self.native_modules = {}
        # A name for each unit that holds no folder: its first C name, which is stable.
        self.unit_names = {name: min(self.function_symbols[part[0].value] for part in parts)
                           for name, parts in native_modules.items()}
        for name, parts in native_modules.items():
            parts = [part for part in parts if part[0].value not in header_inline]
            used = {fn.value for fn, _, _ in parts}.union(*(references[fn.value] for fn, _, _ in parts))
            local = [native_linkage(fn, signature) + ";" for fn, _, signature in parts if fn.value not in shared]
            local.extend(self.placed(fn, native_linkage(fn, body)) for fn, body, _ in parts)
            self.native_modules[name] = self.with_debug_lines(_c_lines(prologue(used, given)[0], local))
        self.native_entry = self.with_debug_lines(prologue(entry_references, given)[0] + native_entry)
        # A harness that replaces the entry needs what its own text uses.
        self.declare_shared_for = lambda text: self.with_debug_lines(prologue(referenced(text), given)[0])
        if measure: measure("native units")
        written = {name: (signature, self.placed(fn, body))
                   for (name, fn), signature, body in zip(self.ir.functions.items(), signatures, bodies)}
        ordered = [written[name] for name in function_order(self.ir, self.function_symbols)]
        source = _c_lines("/* Generated from unified.typed-ir.v2. */\n" + prelude,
                          [signature for signature, _ in ordered] + [body for _, body in ordered] + bodies[function_body_count:])
        source = self.with_debug_lines(source)
        if measure: measure("source assembly")
        return source, manifest

def _c_lines(prefix, lines):
    """Assemble a unit once, preserving the final newline even for a blank unit."""
    pieces = [prefix]
    for line in lines:
        pieces.extend((line, "\n"))
    if not lines: pieces.append("\n")
    return "".join(pieces)


def _share_cross_unit_calls(shared, references, unit_of):
    """Only references to functions in other units require external linkage."""
    lookup = unit_of.get
    for caller, names in references.items():
        local = unit_of[caller]
        for name in names:
            if lookup(name, local) != local:
                shared.add(name)


def _native_prologue(names, given, needs, inline_functions, definitions, shared_signatures, symbols):
    """Emit dependencies before users and inline bodies after declarations.

    Most leaves refer to themselves or to types already declared. Skip their
    set difference and sort. Only branching dependencies need symbol order.
    """
    declared, bodies, seen = [], [], set(given)
    def symbol(name): return symbols.get(name, name)
    def schedule(names):
        remaining = names - seen
        if len(remaining) < 2:
            pending.extend(remaining)
        else:
            pending.extend(reversed(sorted(remaining, key=symbol)))

    pending = []
    schedule(names)
    while pending:
        item = pending.pop()
        if type(item) is tuple:
            # Return to the declaration after its dependencies.
            name, = item
        else:
            name = item
            if name in seen: continue
            seen.add(name)
            children = needs.get(name)
            if children and not children.issubset(seen):
                pending.append((name,))
                schedule(children)
                continue
        if name in inline_functions:
            declaration, body = inline_functions[name]
            if declaration: declared.append(declaration)
            bodies.append(body)
        elif name in definitions or name in shared_signatures:
            declared.append(definitions.get(name) or shared_signatures[name])
    return "\n".join([*declared, *bodies, ""]), seen


_DECLARED_TYPES = re.compile(r"\buni_(?:type|cfn)_\w+").findall
# Only function symbols use u_ in a native unit's name table. Looking
# for that whole prefix skips every temporary and local on the cold scan.
_FUNCTION_WORDS = _NameScan("u_function_")
_GENERATED_PREFIXES = operator.methodcaller("startswith", ("u_function_", "uni_"))

def referenced_names(text, named, generated=None):
    """What `named` holds for each C name that occurs in `text`.

    A caller with many texts passes whether every name in `named` has a generated prefix."""
    if generated is None: generated = all(map(_GENERATED_PREFIXES, named))
    # C_IDENTIFIER and IDENTIFIER split a text alike unless it holds a letter outside ASCII.
    if generated and text.isascii():
        words = {*_FUNCTION_WORDS(text), *_RUNTIME_WORDS(text)}
    else:
        words = C_IDENTIFIER.findall(text)
    return {named[word] for word in words if word in named}

def reject_trapping_operations(checker, profile):
    """Raise E720 for the first operation a no-trap build cannot prove safe.

    Other backends call this so one emitter decides what counts as proven."""
    emitter = CBackend(checker, profile=profile, whole=True)
    emitter.no_trap = True
    emitter.expr = emitter.site_expr
    with phase("no-trap check"):
        emitter.generate()

# How a body names the listener; a program without this text gets no line of it.
LISTEN_CALL = "uni_net_listen("
LISTEN_ABSENT = ("/* This build has no listener: core/listener.crk reads -5 as ListenerUnavailable. */\n"
                 "static __attribute__((unused)) int uni_net_listen(int operation) { (void)operation; return -5; }\n")
# The same for core:server; uni_net_serve_read and uni_net_serve_write begin with this name as well.
SERVE_CALL = "uni_net_serve"
SERVE_ABSENT = """/* This build has no server: core/server.crk reads -5 as NoBackend. */
static __attribute__((unused)) uni_i64 uni_net_serve(int operation, uni_u64 *table, uni_u64 words, uni_u64 name, uni_i64 value) {
    (void)operation; (void)table; (void)words; (void)name; (void)value; return -5; }
static __attribute__((unused)) int uni_net_serve_read(int operation, const uni_u64 *table, uni_u64 words, uni_u64 name, uni_u8 *into, uni_u64 len) {
    (void)operation; (void)table; (void)words; (void)name; (void)into; (void)len; return -5; }
static __attribute__((unused)) int uni_net_serve_write(const uni_u64 *table, uni_u64 words, uni_u64 name, const uni_u8 *from, uni_u64 len) {
    (void)table; (void)words; (void)name; (void)from; (void)len; return -5; }
"""


class _BodySearch:
    """Substring queries over the current bodies, including wrappers appended after the functions.

    A module fragment remembers which markers it checked and which matched. Its
    facts apply to the exact body before atomic lowering. Other emitters and
    queries outside this list always have the ordinary text search available.
    """
    markers = (LISTEN_CALL, SERVE_CALL, *OS_HOST_SYMBOLS, "uni_file_read_cancel(",
               "uni_stdin_read_cancel(", "uni_random_fill(", "uni_enlarge(",
               "uni_float(", *_SMALL_INTEGERS.values(), "uni_stream_write_cancel(",
               "uni_file_read_at_cancel(", "uni_process_pipeline(", "uni_process_inherit(",
               "uni_process_start(", "uni_process_stop(", "uni_process_wait_any(",
               "uni_file_writeback(", "uni_dir_lock(")

    bits = {marker: 1 << index for index, marker in enumerate(markers)}
    directory_bit = 1 << len(markers)

    def __init__(self, bodies):
        self.bodies = bodies
        self.present = 0
        self.known = -1  # intersection of answers available on all indexed bodies
        self.indexed = []
        # Ordinary, legacy and parallel emission have no marker index.
        self.unchecked = bodies
        self.functions = 0

    def append(self, text, cached):
        if cached is not None and text is cached.text and getattr(cached, "markers", None) is not None:
            if self.unchecked is self.bodies:
                self.unchecked = self.bodies.copy()
            self.indexed.append(cached)
            self.present |= cached.markers.present
            self.known &= cached.markers.known
        elif self.unchecked is not self.bodies:
            self.unchecked.append(text)
        self.bodies.append(text)
        self.functions += 1

    def has(self, marker):
        if not self.indexed or marker not in self.bits:
            return any(marker in text for text in self.bodies)
        bit = self.bits[marker]
        if self.present & bit: return True
        if not self.known & bit:
            # Stop at the first witness. If a later edit removes that body,
            # the unexamined suffix still has no answer for this marker.
            for body in self.indexed:
                facts = body.markers
                if not facts.known & bit:
                    if marker in body.text: facts.present |= bit
                    facts.known |= bit
                if facts.present & bit:
                    self.present |= bit
                    return True
            self.known |= bit
        return (any(marker in text for text in self.unchecked)
                or any(marker in text for text in self.bodies[self.functions:]))

    def directory_changes(self, functions):
        """Find every directory writer before wrappers are added.

        Reachability can change across edits. Cache the text predicate only,
        and collect the current function names even on a complete replay.
        """
        bit = self.directory_bit
        changing = set()
        if not self.unchecked and self.known & bit and not self.present & bit:
            return changing
        # Indexed bodies form an ordered subsequence. Skip gaps for
        # uncached and rewritten text without building a second index.
        indexed = iter(self.indexed)
        record = next(indexed, None)
        for fn, text in zip(functions, self.bodies, strict=True):
            facts = None
            if record is not None and text is record.text:
                facts = record.markers
                record = next(indexed, None)
                if facts.known & bit:
                    if facts.present & bit: changing.add(fn.value)
                    continue
            writes = ("uni_dir_create(" in text or "uni_dir_change(" in text or "uni_dir_rename(" in text)
            if writes: changing.add(fn.value)
            if facts is not None:
                if writes: facts.present |= bit
                facts.known |= bit
        return changing

    def os_host(self):
        return any(self.has(symbol) for symbol in OS_HOST_SYMBOLS)


def stack_watch_source():
    return runtime_files.read("c_stack_watch.h")


FLOAT_FORMATTER_MARKER = "/* UNI_FLOAT_FORMATTER:"


def include_float_formatter(header, prints_floats):
    """Put the Ryu tables and formatter into the runtime only for a program that prints a float."""
    start = header.index(FLOAT_FORMATTER_MARKER)
    end = header.index("\n", start) + 1
    if not prints_floats:
        return header[:start] + header[end:]
    formatter = runtime_files.read("c_pow5_tables.h") + runtime_files.read("c_float_ryu.h")
    return header[:start] + formatter + header[end:]


def target_cpu_option(target_cpu, target, optimize):
    """Clang flag selecting an opt-in native CPU for release builds, or none."""
    if target_cpu is None:
        return []
    if not isinstance(target_cpu, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", target_cpu):
        raise ValueError(f"Invalid --target-cpu name: {target_cpu!r}")
    if target == "wasm" or not optimize:
        raise ValueError("--target-cpu requires --release and --target native or both")
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64", "i386", "i686"}:
        return ["-march=" + target_cpu]
    if machine in {"aarch64", "arm64"}:
        return ["-mcpu=" + target_cpu]
    raise ValueError(f"--target-cpu is not supported on host architecture {machine}")


# Set only by crank profile --alloc; the define selects the runtime hook.
NATIVE_ALLOC_PROFILE = False
# Native pool threads for spawns (uni build --threads N); 0 keeps the sequential executor.
NATIVE_THREADS = 0
# Ends the task thunks a function body carries ahead of its signature.
TASK_THUNK_END = "#endif /* uni task thunks */"


def _foreign_scan(program, foreign, paths):
    """Whether the program declares anything foreign, and the files its tokens name.

    paths=False leaves the file set empty: the caller has the loaded source text
    instead. Nothing else is then asked, so a foreign answer ends the walk.
    """
    from crank_lang.frontend.frontend import expression_children
    token_paths = set()
    if foreign and not paths:
        return foreign, token_paths
    pending = list(getattr(program, "children", ())) + list(getattr(program, "functions", {}).values())
    while pending:
        node = pending.pop()
        attrs = node.attrs
        if paths and node.token.file:
            token_paths.add(str(node.token.file))
        if attrs.get("foreign"):
            if not paths: return True, token_paths
            foreign = True
        pending.extend(expression_children(node))
        pending.extend(attrs.get("body", ()))
        pending.extend(attrs.get("else", ()))
    return foreign, token_paths


def build(checker, output, target="both", optimize=False, *, native_artifact=None,
          profile="hosted", wasm_memory_pages=None, native_lto="none",
          foreign_objects=(), source_inputs=None, _owned_lowering=False, target_cpu=None,
          foreign_headers=(), foreign_bitcode=(), no_trap=False, memory_limit=None, wasi=False, wasi_socket=False,
          trap_reports=None, link_libraries=(), emit=None, hardening=None, component=False, build_facts=None,
          native_simd=None, borrowed_dispatch=None, parallel_file_threads=None, file_read_deadlines=False,
          parallel_write_threads=None, parallel_io_threads=None, _network_pipes=None, _network_request=False, _network_grants=None, _windows_network_grants=None, _native_lines=None,
          experimental_simd=False, experimental_narrow_compare=False, experimental_wide_compare=False,
          experimental_add32=False, experimental_add64=False, experimental_simd_int=False, experimental_file_threads=None,
          compiler_jobs=1, _module_store=None, _publish=None, _reproduce_output=None, _watch_libraries=None):
    """Compile a checked program into output; returns the files written and the export manifest.

    _publish(staged, output) is for a native build that must leave the last one in place until all of the new
    one is there (crank build --watch): it moves the staged files into output and returns their places.
    _module_store is the producer of a joined program passed in by that watcher. In scalar builds it can
    also keep the text of emitted functions.

    build_facts writes build.json; by default a release (optimize) build writes it and
    a debug build does not, since its evidence is for the program that is shipped.

    emit="c" writes module.c, module.h and the dependency file module.d, and runs no C
    compiler: the build system that asked compiles them (docs/guides/calling-crank.md).

    compiler_jobs is an experiment: the most processes that may write the C, this one included. The
    result is the same, and what the parallel emitter refuses is emitted here.
    """
    if parallel_io_threads is not None and (parallel_file_threads is not None or parallel_write_threads is not None
                                            or file_read_deadlines):
        raise ValueError("--parallel-io cannot be combined with --parallel-file-reads, "
                         "--parallel-file-writes or --file-read-deadlines")
    if file_read_deadlines:
        if target != "native" or emit is not None or profile != "hosted":
            raise ValueError("--file-read-deadlines requires hosted --target native without --emit c")
        if experimental_file_threads is not None:
            raise ValueError("--file-read-deadlines cannot be combined with experimental_file_threads")
        if memory_limit is not None:
            raise ValueError("--file-read-deadlines cannot be combined with --memory-limit")
    if parallel_write_threads is not None and (parallel_file_threads is not None or file_read_deadlines):
        raise ValueError("--parallel-file-writes cannot be combined with --parallel-file-reads or --file-read-deadlines")
    if parallel_io_threads is not None:
        file_flag, file_threads = "--parallel-io", parallel_io_threads
    elif parallel_write_threads is not None:
        file_flag, file_threads = "--parallel-file-writes", parallel_write_threads
    else:
        file_flag, file_threads = "--parallel-file-reads", parallel_file_threads
    if file_threads is not None:
        if experimental_file_threads is not None:
            raise ValueError(f"{file_flag} conflicts with experimental_file_threads")
        if target != "native" or emit is not None or profile != "hosted":
            raise ValueError(f"{file_flag} requires hosted --target native without --emit c")
        if type(file_threads) is not int or not 2 <= file_threads <= 0x7fffffff:
            raise ValueError(f"{file_flag} requires --threads N with 2 <= N <= 2147483647")
        if memory_limit is not None:
            raise ValueError(f"{file_flag} cannot be combined with --memory-limit")
    # Private, build-local read-pair experiment. No change to CLI defaults or
    # to the thread budget of a later build in the same process.
    if experimental_file_threads is not None:
        if type(experimental_file_threads) is not int or not 0 <= experimental_file_threads <= 0x7fffffff:
            raise ValueError("experimental_file_threads must be a nonnegative signed 32-bit integer")
        if target != "native" or emit is not None or profile != "hosted":
            raise ValueError("experimental file reads require hosted native compilation")
    if type(experimental_simd) is not bool:
        raise ValueError("experimental_simd must be a bool")
    if type(experimental_narrow_compare) is not bool:
        raise ValueError("experimental_narrow_compare must be a bool")
    if type(experimental_wide_compare) is not bool:
        raise ValueError("experimental_wide_compare must be a bool")
    if type(experimental_add32) is not bool:
        raise ValueError("experimental_add32 must be a bool")
    if type(experimental_add64) is not bool:
        raise ValueError("experimental_add64 must be a bool")
    if type(experimental_simd_int) is not bool:
        raise ValueError("experimental_simd_int must be a bool")
    if native_simd is not None and type(native_simd) is not bool:
        raise ValueError("native_simd must be a bool")
    experimental = (experimental_simd or experimental_narrow_compare or experimental_wide_compare
                    or experimental_add32 or experimental_add64 or experimental_simd_int)
    explicit_native_simd = native_simd is True
    if target == "native" and emit is None and profile == "hosted":
        machine = platform.machine().lower()
        supported_simd = machine in {"x86_64", "amd64", "aarch64", "arm64"}
        if native_simd is True and not supported_simd:
            raise ValueError(f"--native-simd is not supported on host architecture {machine}")
        if native_simd is None:
            native_simd = supported_simd and not experimental
    elif native_simd:
        raise ValueError("--native-simd requires hosted --target native without --emit c")
    if native_simd and experimental:
        raise ValueError("--native-simd cannot be combined with experimental SIMD options")
    if experimental and (target != "native" or emit is not None or profile != "hosted"):
        raise ValueError("experimental SIMD requires hosted native compilation")
    if emit not in {None, "c"}: raise ValueError(f"Unknown output to emit: {emit}")
    outside = emit == "c" or native_artifact == "static"  # somebody else links the result
    if outside:
        what = "--emit c" if emit else "--native-artifact static"
        if target != "native" or profile != "hosted": raise ValueError(f"{what} requires --target native and the hosted profile")
        for library in getattr(checker, "c_inputs", ()):
            raise ValueError(f"{what} links nothing, and {library.name} brings C inputs that must be linked")
        if foreign_objects or foreign_bitcode or link_libraries:
            raise ValueError(f"{what} links nothing: give objects and libraries to the build that links the program")
        if native_lto not in {"auto", "none"}: raise ValueError(f"{what} requires --native-lto none")
        native_lto = "none"
    if emit and (native_artifact or foreign_headers or target_cpu):
        raise ValueError("--emit c runs no C compiler: drop --native-artifact, --foreign-header and --target-cpu")
    if target not in {"both", "native", "wasm"}:
        raise ValueError(f"Unknown build target: {target}")
    from crank_lang.frontend.target_files import require_target
    require_target(checker, target, wasi=wasi, wasi_socket=wasi_socket, profile=profile, component=component)
    validate_profile(profile, target)
    validate_memory_bound(profile, memory_limit, wasm_memory_pages)
    bounded = profile == "bounded"
    profile = emitted_profile(profile)
    from crank_lang.backends.shared.wasi_target import validate_wasi
    validate_wasi(wasi, target, profile)
    target_cpu_option(target_cpu, target, optimize)
    validate_wasm_memory_pages(wasm_memory_pages, target)
    validate_memory_limit(memory_limit)
    wasm_memory_pages = resolve_wasm_memory_pages(wasm_memory_pages, memory_limit, target)
    if native_artifact not in {None, "exe", "shared", "both", "static"}:
        raise ValueError("native_artifact must be exe, shared, both, or static")
    if native_artifact is not None and target == "wasm":
        raise ValueError("--native-artifact requires --target native or both")
    from crank_lang.backends.c.native_build import resolve_native_lto
    native_lto = resolve_native_lto(native_lto, optimize=optimize, target=target)
    if native_lto != "none" and target == "wasm":
        raise ValueError("--native-lto requires --target native or both")
    from crank_lang.backends.c.native_build import (lto_link_options, foreign_object_inputs, stage_foreign_objects,
                              verify_foreign_inputs, digest_file)
    from crank_lang.frontend.frontend import reject_foreign_features
    program = checker if hasattr(checker, "exports") else checker.program
    foreign = bool(getattr(checker, "foreign_functions", {}) or getattr(checker, "native_providers", {}))
    source_inputs = source_inputs if source_inputs is not None else getattr(checker, "source_inputs", None)
    # Token paths stand in for loaded source text only: with source_inputs every later
    # reader takes those, so the scan then answers one question and stops once it has.
    foreign, token_paths = _foreign_scan(program, foreign, not source_inputs)
    declarations = foreign
    if profile == "freestanding" and target == "native" and no_trap:
        reject_kernel_providers(program, getattr(checker, "native_providers", None))
    if target != "native":
        reject_foreign_features(program, target)
    foreign_objects = tuple(foreign_objects)
    foreign_bitcode = tuple(foreign_bitcode)
    if foreign_bitcode and target != "native":
        raise ValueError("E320: --foreign-bitcode requires --target native")
    link_libraries = tuple(link_libraries)
    if (foreign or foreign_objects or link_libraries) and target != "native":
        raise ValueError("C imports, foreign objects and link libraries require --target native")
    c_inputs = getattr(checker, "c_inputs", ())
    if c_inputs:
        from crank_lang.backends.c.native_build import c_input_target
        c_target = c_input_target(c_inputs)
        if target != "native" or c_target is None:
            reject_foreign_features(program, f"--target {target}" if target != "native" else f"{sys.platform} on {platform.machine()}")
        if profile == "freestanding": raise ValueError(f"{c_inputs[0].name} brings C inputs: a freestanding object is not linked")
    if link_libraries and profile == "freestanding":
        raise ValueError("--link-library needs a hosted build: a freestanding object is not linked")
    if declarations and not foreign_objects and not foreign_bitcode and not link_libraries and not c_inputs and not outside:
        raise ValueError("C imports require an explicit native opt-in: --foreign-object, or --link-library (c for libc)")
    for option, names in (("--foreign-object", foreign_objects), ("--foreign-bitcode", foreign_bitcode),
                          ("--link-library", link_libraries)):
        if names:
            from crank_lang.frontend.permissions import require_extern
            require_extern(getattr(checker, "permissions", None), option, names[0])
    foreign_inputs = foreign_object_inputs(foreign_objects)
    if c_inputs:
        from crank_lang.backends.c.native_build import c_input_files
        foreign_inputs = [*foreign_inputs, *c_input_files(c_inputs, c_target)]
    snapshots = {}
    if foreign or foreign_inputs:
        byte_digests = getattr(checker, "source_byte_digests", {})
        for path, text in (source_inputs or {}).items():
            digest = byte_digests.get(str(path))
            if digest and getattr(checker, "source_inputs", {}).get(str(path)) != text:
                raise ValueError(f"Source changed during build: {path}")
            snapshots[str(Path(path).resolve())] = (digest.removeprefix("sha256:") if digest
                                                   else sha256(text.encode()).hexdigest())
        if not source_inputs:
            snapshots.update((str(Path(path).resolve()), digest_file(path))
                             for path in token_paths if Path(path).is_file())
    lto_link_options(native_lto)
    compiler=shutil.which("clang")
    if not compiler and not emit: raise ValueError("clang is required for compilation")
    from crank_lang.backends.c.native_build import system_libraries
    libraries = system_libraries(compiler, link_libraries, c_inputs, _watch_libraries)
    bitcode_inputs, bitcode_pin = (), None
    if foreign_bitcode:
        from crank_lang.backends.c.native_build import foreign_bitcode_inputs
        bitcode_inputs, bitcode_pin = foreign_bitcode_inputs(foreign_bitcode, compiler, native_lto)
    emitter_type = CBackend
    if _native_lines is not None:
        if target != "native" or not getattr(checker, "include_tests", False):
            raise ValueError("native coverage requires a native test build")
        emitter_type = _native_lines.emitter(CBackend)
    if parallel := compiler_jobs != 1 and emitter_type is CBackend:
        # Imported on request only: a serial build pays nothing for the experiment.
        from crank_lang.backends.c.parallel_emit import MAX_WORKERS, ParallelCBackend
        from crank_lang.support.parallel_budget import budget
        emitter_type = ParallelCBackend
    emission, emitter_input = None, checker
    if _module_store is not None:
        # A fresh native build has already left unchecked core bodies out of its IR. If
        # joined IR brings those bodies into the arena survey, it can also prune unrelated code.
        emitter_input = without_unused_library(checker, preserve_frontend_roots=True)
        if emitter_input is not checker:
            emitter_input.lock_sha256 = checker.lock_sha256
        if not (native_simd or experimental or parallel):
            from crank_lang.incremental.module_c import Emission
            emission = Emission(_module_store, emitter_input)
    emitter=emitter_type(emitter_input, profile=profile, _owned_lowering=_owned_lowering,
                     _function_emission_reuse=None if emission is None else emission.transaction,
                     borrowed_dispatch=borrowed_dispatch,
                     experimental_narrow_add=native_simd or experimental_simd,
                     experimental_narrow_compare=native_simd or experimental_narrow_compare,
                     experimental_wide_compare=native_simd or experimental_wide_compare,
                     experimental_add32=native_simd or experimental_add32,
                     experimental_add64=native_simd or experimental_add64,
                     experimental_simd_int=native_simd or experimental_simd_int)
    if parallel: emitter.workers = min(MAX_WORKERS, budget(compiler_jobs))
    emitter.borrowed_dispatch = borrowed_dispatch
    emitter._native_simd = native_simd
    emitter._explicit_native_simd = explicit_native_simd
    emitter.wasi_socket = wasi_socket
    emitter.native_lines = _native_lines
    if _network_grants is not None:
        if (target != "native" or profile != "hosted" or sys.platform not in ("linux", "darwin") or emit or native_artifact
                or _network_pipes is not None or not 1 <= len(_network_grants) <= 8
                or any(type(fd) is not int or not 2 < fd <= 2147483647 for fd in _network_grants)
                or len(set(_network_grants)) != len(_network_grants)):
            raise ValueError("network grant table requires distinct private Linux or macOS TCP descriptors")
        emitter._network_grants = _network_grants
    if _windows_network_grants is not None:
        handle, count = _windows_network_grants
        if (target != "native" or profile != "hosted" or sys.platform != "win32" or emit or native_artifact
                or _network_pipes is not None or _network_grants is not None
                or type(handle) is not int or not 2 < handle < 1 << 64
                or type(count) is not int or not 2 <= count <= 8):
            raise ValueError("Windows network grants require a private bootstrap pipe and two to eight sockets")
        emitter._windows_network_grants = _windows_network_grants
    if _network_pipes is not None:
        if (target != "native" or profile != "hosted" or emit or native_artifact or len(_network_pipes) != 2
                or any(type(fd) is not int or fd <= 2 for fd in _network_pipes)
                or _network_pipes[0] == _network_pipes[1]):
            raise ValueError("network grant requires two distinct private native pipe ends")
        emitter._network_pipes = _network_pipes
        emitter._network_request = _network_request
    emitter.input_roots = (getattr(checker, "source_folder", None), getattr(checker, "source_collections", ()))
    emitter.no_trap = no_trap
    if component and target != "wasm": raise ValueError("--component requires --target wasm")
    emitter.component = component
    if no_trap:
        emitter.expr = emitter.site_expr
        if emitter.ir is not emitter.program: reject_trapping_operations(emitter.program, profile)
    if profile == "freestanding" and target == "native" and no_trap:
        reject_kernel_atomics(emitter.ir)
    emitter.memory_limit = memory_limit
    if file_read_deadlines:
        if sys.platform not in ("linux", "darwin", "win32"):
            raise ValueError("--file-read-deadlines requires Linux, macOS or Windows")
        emitter.windows_files = sys.platform == "win32"
        emitter.file_read_deadlines = True
        emitter.task_file_cancel_experiment = True
        emitter.task_file_pair_experiment = False
    if file_threads is not None:
        # Lowering checks manifest permissions first, including on unsupported hosts.
        if sys.platform not in ("linux", "darwin", "win32"):
            raise ValueError(f"{file_flag} requires Linux, macOS or Windows")
        emitter.windows_files = sys.platform == "win32"
        emitter.file_threads = file_threads
        emitter.parallel_io = parallel_io_threads is not None
        emitter.parallel_file_writes = parallel_write_threads is not None
        emitter.task_file_pair_experiment = True
        emitter.task_file_cancel_experiment = file_read_deadlines
    elif experimental_file_threads is not None:
        emitter.file_threads = experimental_file_threads
        minimum = 1 if TASK_FILE_CANCEL_EXPERIMENT else 2
        emitter.task_file_pair_experiment = (experimental_file_threads >= minimum and memory_limit is None
                                             and sys.platform in ("linux", "darwin"))
        emitter.task_file_cancel_experiment = emitter.task_file_pair_experiment and TASK_FILE_CANCEL_EXPERIMENT
    if target == "wasm":
        emitter.task_file_pair_experiment = False
        emitter.windows_slice_abi = False
    emitter.export_source = (getattr(checker, "source_folder", None), getattr(checker, "source_collections", ()))
    if component and target != "wasm": raise ValueError("--component requires --target wasm")
    emitter.component = component
    if c_inputs:
        from crank_lang.backends.c.c_input_objects import refuse_two_definitions
        names = {*emitter.ir.exports, *(fn.attrs["c_symbol"] for fn in emitter.ir.foreign_functions.values() if fn.attrs.get("callback"))}
        try: refuse_two_definitions(foreign_inputs, libraries, names)
        except ValueError as error: raise Fault("E823", str(error), c_inputs[0].token) from None
        emitter.c_input_facts = _c_input_facts(foreign_inputs, libraries)
    if native_artifact == "exe" and not (foreign_objects or foreign_bitcode or link_libraries or c_inputs):
        # No C code that could start a thread and call an export is in this program.
        emitter.concurrent = False
    # crank test is its own host and shows what a test printed before a trap.
    if (emitter.c_exports and profile == "hosted" and target != "wasm" and not getattr(checker, "testing", False)
            and (native_artifact in {"shared", "static"} or native_artifact is None and "main" not in emitter.ir.functions)):
        emitter.trap_hook = True
        emitter.release_reports = optimize and not no_trap and trap_reports is None
        emitter.source_folder = getattr(checker, "source_folder", None)
        emitter.source_collections = getattr(checker, "source_collections", ())
    # Hosted debug code reports, and a library with C exports always does: its host has no
    # other sign of what failed. The text of a release executable never changes, and a
    # freestanding object has no stderr.
    if trap_reports is None:
        trap_reports = (not optimize or emitter.release_reports) and profile == "hosted" and not no_trap
    emitter.wasm_stack_report = (optimize and not trap_reports and profile == "hosted" and not no_trap
                                 and not emit and target in {"wasm", "both"})
    if trap_reports:
        emitter.report_traps()
        # C for another build system and release code name no place for a debugger.
        emitter.debug_lines = not optimize and not emit
    emitter.watch_stack = watches_stack(emitter, profile=profile, target=target, native_artifact=native_artifact,
                                        no_trap=no_trap, emit=emit)
    with phase("emission"):
        if emission is None:
            source, manifest = emitter.generate()
        else:
            emitted = emission.generate(emitter)
            source, manifest = emitted.source, emitted.manifest
    if emit and emitter.watch_stack:
        emitter.note_runtime("c_stack_watch.h")
        source = stack_watch_source() + source
    if wasi:
        if wasi_socket and getattr(emitter, "uses_files", False):
            if wasi_socket is not True:
                _, flag = WASI_SOCKET_MODES[wasi_socket]
                raise ValueError(f"E214 {flag} cannot share the WASI filesystem descriptor table")
            raise ValueError("E214 --wasi-socket and WASI filesystem access both require descriptor 3")
        if not wasi_socket and getattr(emitter, "uses_network", False):
            raise ValueError("E209 core:net on WASI requires --wasi-socket, --wasi-requests, --wasi-batch or --wasi-grants")
        from crank_lang.backends.shared.wasi_target import wasi_c_source
        source = wasi_c_source(source, manifest)
        if trap_reports: source = "#define UNI_TRAP_WASI 1\n" + source
        # A check in each function: up to half as much time again in a program of small calls, so in debug builds alone.
        if reports_wasm_stack(emitter) and not optimize: source += emitter.runtime_text("c_wasi_stack_report.h")
    if memory_limit is not None:
        # In the source, not only the command, so every build cache keys on it.
        define = f"#define UNI_MEMORY_LIMIT {memory_limit}ULL\n"
        source = define + source
        # Native objects compile against the split runtime header, not module.c.
        emitter.native_header = define + emitter.native_header
    if native_artifact in {"exe", "both"} and "__run" not in manifest:
        raise ValueError(f"--native-artifact {native_artifact} requires a main entry point")
    if native_artifact == "static" and "__run" in manifest:
        raise ValueError("--native-artifact static is for a library: remove main, or build an executable")
    if outside:
        dependencies = dependency_file(output, ["module.c", "module.h"] if emit else [STATIC_LIBRARY],
                                       source_inputs or token_paths)
    output = Path(output).resolve()
    # A repeat keeps a separate cache and writes only to output. Mach-O still
    # needs the original destination's install name and debugger object paths.
    emitter.reproduce_output = _reproduce_output
    if build_facts is None: build_facts = optimize
    def with_build_facts(artifacts):
        if target in {"wasm", "both"}:
            (output / "module.features.json").unlink(missing_ok=True)  # Clang replaces any Direct SIMD module.
        if not build_facts:
            (output / "build.json").unlink(missing_ok=True)  # left by an earlier build that asked
            return artifacts
        read = source_inputs or {path: None for path in sorted(token_paths) if Path(path).is_file()}
        return _with_build_facts(emitter, output, artifacts, read)
    if emit:
        output.mkdir(parents=True, exist_ok=True)
        artifacts = []
        # Clang may fuse a * b + c inside one expression even under -std=c11, where GCC
        # does not; the other products of a build get -ffp-contract=off instead.
        source = "#ifdef __clang__\n#pragma STDC FP_CONTRACT OFF\n#endif\n" + source
        for name, text in (("module.h", module_header(emitter)), *([("module.hpp", cxx_module_header(emitter))] if emitter.c_exports else []),
                           ("module.c", source), ("module.d", dependencies)):
            (output / name).write_text(text)
            artifacts.append(output / name)
        if build_facts:
            from crank_lang.backends.c.build_facts import host_triple
            emitter.build_facts = {"host": host_triple(), "target": "native", "emit": emit,
                                   "profile": profile, "optimize": bool(optimize), "trap_reports": bool(trap_reports)}
        return with_build_facts(artifacts), manifest
    if profile == "freestanding" and target == "native":
        artifacts = build_freestanding_native(emitter, source, manifest, compiler, output, optimize, no_trap=no_trap)
        if emitter.c_exports:
            (output / "module.h").write_text(module_header(emitter))
            (output / "module.hpp").write_text(cxx_module_header(emitter))
            (output / "module_ctypes.py").write_text(python_module(emitter))
            artifacts += [output / "module.h", output / "module.hpp", output / "module_ctypes.py"]
        if build_facts:
            from crank_lang.backends.c.build_facts import host_triple
            from crank_lang.backends.c.native_build import tool_identity
            tool = tool_identity(compiler)
            emitter.build_facts = {"host": host_triple(), "target": tool["target"], "native_artifact": "object",
                                   "clang": {"version": tool["version"], "target": tool["target"]},
                                   "profile": profile, "optimize": bool(optimize), "no_trap": bool(no_trap),
                                   "compile": emitter.freestanding_command}
        return with_build_facts(artifacts), manifest
    if (foreign and not outside) or foreign_inputs or bitcode_inputs or libraries or foreign_headers or _publish is not None:
        staging_parent = output.parent
        while not staging_parent.is_dir():
            staging_parent = staging_parent.parent
        with TemporaryDirectory(dir=staging_parent, prefix=".uni-native-build-") as staging:
            staged_inputs = stage_foreign_objects([*foreign_inputs, *bitcode_inputs], staging)
            staged = _build_artifacts(emitter, source, manifest, compiler, Path(staging),
                                      target, optimize, native_artifact, debug_dir=output,
                                      native_lto=native_lto, foreign_objects=staged_inputs,
                                      foreign_inputs=foreign_inputs, target_cpu=target_cpu,
                                      foreign_headers=foreign_headers,
                                      foreign_bitcode=bitcode_inputs, bitcode_pin=bitcode_pin, libraries=libraries,
                                      hardening=hardening)
            verify_foreign_inputs([*foreign_inputs, *bitcode_inputs, *libraries])
            for path, digest in snapshots.items():
                if digest_file(path) != digest:
                    raise ValueError(f"Source changed during build: {path}")
            output.mkdir(parents=True, exist_ok=True)
            from crank_lang.backends.c.native_build import publish_cache
            publish_cache(staging, output)
            if _publish is not None and native_artifact == "shared" and target == "native" and not bounded:
                # The shared watcher installs the complete interface and its
                # receipt together. A failed digest must leave the old library
                # usable. The installer retires an unrequested prior receipt.
                if build_facts:
                    read = source_inputs or {path: None for path in sorted(token_paths) if Path(path).is_file()}
                    staged = _with_build_facts(emitter, Path(staging), staged, read)
                return _publish(staged, output), manifest
            if _publish is not None: artifacts = _publish(staged, output)
            else: artifacts = [artifact.replace(output / artifact.name) for artifact in staged]
        if bounded:
            artifacts.append(write_bounded_evidence(output, target=target, memory_limit=memory_limit,
                                                    artifacts=artifacts))
        return with_build_facts(artifacts), manifest
    output.mkdir(parents=True, exist_ok=True)
    preserve_previous = target in {"wasm", "both"} and has_wasm_evidence(output)
    wasm_limit = memory_limit if target in {"wasm", "both"} else None
    if profile == "freestanding" or wasm_memory_pages is not None or wasm_limit is not None or preserve_previous:
        with TemporaryDirectory(dir=output, prefix=".wasm-build-") as staging:
            staged = _build_artifacts(emitter, source, manifest, compiler, Path(staging),
                                      target, optimize, native_artifact, debug_dir=output,
                                      wasm_memory_pages=wasm_memory_pages, native_lto=native_lto,
                                      target_cpu=target_cpu, memory_limit=wasm_limit, wasi=wasi,
                                      hardening=hardening)
            from crank_lang.backends.c.native_build import publish_cache
            publish_cache(staging, output)
            artifacts = [artifact.replace(output / artifact.name) for artifact in staged]
    else:
        artifacts = _build_artifacts(emitter, source, manifest, compiler, output,
                                     target, optimize, native_artifact, native_lto=native_lto,
                                     target_cpu=target_cpu, wasi=wasi, hardening=hardening)
    if bounded:
        artifacts.append(write_bounded_evidence(output, target=target, memory_limit=memory_limit,
                                                artifacts=artifacts,
                                                wasm_backend="clang" if target != "native" else None))
    elif profile == "hosted":
        (output / PROFILE_ARTIFACT).unlink(missing_ok=True)
    if target in {"wasm", "both"}:
        if wasm_memory_pages is None and wasm_limit is None:
            (output / MEMORY_ARTIFACT).unlink(missing_ok=True)
    # Before module.d: a make rule names the folders of this machine, and build.json names none.
    artifacts = with_build_facts(artifacts)
    if outside:
        (output / "module.d").write_text(dependencies)
        artifacts.append(output / "module.d")
    return artifacts, manifest


def _guarded_file_facts(emitter, facts):
    """Report only the native arm compiled by the recorded driver command.

    The generated source also contains an immediate-call fallback. Its mere
    presence does not mean the preprocessor enabled the threaded path.
    """
    target = facts["target"]
    supported = r"-windows(?:-|$)" if emitter.windows_files else r"-(?:linux(?:-|$)|apple-(?:darwin|macos))"
    if target.startswith("wasm") or not re.search(supported, target): return []
    threads = next((flag.partition("=")[2] for flag in facts["compile"] if flag.startswith("-DUNI_THREADS=")), "")
    if not threads.isdecimal() or int(threads) < 2: return []
    from crank_lang.semantics.task_report import report
    # Pruning unused runtime features may remove functions from the emitted IR.
    ir = emitter.ir
    emitted = replace(ir, task_functions=ir.task_functions & ir.functions.keys())
    query = None
    if emitter.file_read_deadlines:
        from crank_lang.backends.c.task_file_single import deadline_group
        query = deadline_group
    if emitter.parallel_io:
        tasks = report(emitted, experimental_file_pairs=True, io_groups=True, windows_files=emitter.windows_files)
    else:
        tasks = report(emitted, experimental_file_pairs=True, deadline_group=query,
                       write_groups=emitter.parallel_file_writes, windows_files=emitter.windows_files)
    entries = [entry for entry in tasks if "conditional" in entry]
    if emitter.task_file_cancel_experiment and not emitter.file_read_deadlines:
        for entry in entries:
            entry["conditional"]["condition"] += ", no observed cancellation or expired deadline"
    return entries


def _c_input_facts(objects, libraries):
    """What build.json says of the C that libraries bring. Paths of this machine stay in module.native.json."""
    files = [{"kind": "file", "name": item["file"], **{key: item[key] for key in ("library", "version", "license", "sha256", "replaces")}}
             for item in objects if "library" in item]
    return files + [{"kind": "system", "name": item["name"], "soname": item["soname"], "sha256": item["sha256"], **owner}
                    for item in libraries for owner in item.get("libraries", ())]


def _with_build_facts(emitter, output, artifacts, sources):
    """artifacts and build.json of a native build: its tool and flags, and the digest of every module read,
    every runtime file held and every file written. sources maps a path to its text, or to None to read it."""
    facts, wasm = getattr(emitter, "build_facts", None), getattr(emitter, "wasm_facts", None)
    if facts is None and wasm is None: return artifacts
    if facts is not None and getattr(emitter, "c_input_facts", None): facts = {**facts, "c_inputs": emitter.c_input_facts}
    if facts is not None and getattr(emitter, "file_read_deadlines", False):
        facts = {**facts, "file_read_deadlines": True}
        if emitter.task_file_pair_experiment:
            facts["file_read_deadline_groups"] = True
    if facts is not None and {"c_task_file_identity.h", "c_task_file_windows.h"}.intersection(
            getattr(emitter, "runtime_headers", ())):
        groups = _guarded_file_facts(emitter, facts)
        if emitter.parallel_file_writes and groups:
            facts = {**facts, "guarded_file_writes": groups}
        if emitter.parallel_io and groups:
            facts = {**facts, "guarded_io": groups}
        reads = [] if emitter.parallel_file_writes or emitter.parallel_io else groups
        deadlines = [entry for entry in reads if entry["conditional"].get("deadline")]
        ordinary = [entry for entry in reads if not entry["conditional"].get("deadline")]
        if deadlines: facts = {**facts, "guarded_deadline_reads": deadlines}
        if ordinary: facts = {**facts, "guarded_file_reads": ordinary}
    from crank_lang.backends.c.build_facts import input_digests, wasm_only_facts, write_build_facts
    if facts is None: facts = wasm_only_facts(wasm)
    elif wasm is not None: facts = {**facts, "wasm": wasm}
    from crank_lang.backends.c.native_build import digest_file
    folder, collections = getattr(emitter, "input_roots", (None, ()))
    inputs = input_digests(sources, lambda path: release_source_name(path, folder, collections))
    runtime = runtime_files.ROOT
    inputs.update(("runtime:" + name, digest_file(runtime / name)) for name in getattr(emitter, "runtime_headers", ()))
    selection = getattr(emitter, "borrowed_dispatch", None)
    return [*artifacts, write_build_facts(output, facts, inputs, artifacts, borrowed_dispatch=selection,
                                          lock_sha256=emitter.lock_sha256)]


def _build_emitted_native(emitter, source, manifest, output, *, native_artifact,
                          optimize, native_lto, source_inputs, validate_runtime,
                          target_cpu=None, input_roots=(None, ()), build_facts=False):
    """Publish a session-produced C emission through a staged hosted-native build.

    This private path is called only by CEmissionSession while it still owns the
    emitter. It does not accept a public prebuilt-emitter option on ``build``.
    """
    if type(emitter) is not CBackend:
        raise TypeError("emitted native build requires a producer-owned CBackend")
    if emitter.profile != "hosted":
        raise ValueError("Session-native builds currently require the hosted profile")
    if native_artifact not in {"exe", "shared", "both"}:
        raise ValueError("Session-native builds require native_artifact exe, shared, or both")
    if emitter.foreign_functions or emitter.native_providers or emitter.provider_enabled:
        raise ValueError("Session-native builds do not support foreign functions or providers")
    if not isinstance(source_inputs, dict) or not source_inputs:
        raise ValueError("Session-native builds require the exact loaded source_inputs mapping")
    if native_artifact in {"exe", "both"} and "__run" not in manifest:
        raise ValueError(f"--native-artifact {native_artifact} requires a main entry point")

    from crank_lang.backends.c.native_build import lto_link_options, publish_cache, resolve_native_lto
    native_lto = resolve_native_lto(native_lto, optimize=optimize, target="native")

    def verify_sources():
        for path, text in source_inputs.items():
            if type(path) is not str or type(text) is not str:
                raise TypeError("Loaded source_inputs must map string paths to source text")
            try:
                current = Path(path).read_text()
            except OSError as error:
                raise ValueError(f"Source changed during build: {path}") from error
            if current != text:
                raise ValueError(f"Source changed during build: {path}")

    verify_sources()
    validate_runtime()
    lto_link_options(native_lto)
    target_cpu_option(target_cpu, "native", optimize)
    compiler = shutil.which("clang")
    if not compiler:
        raise ValueError("clang is required for compilation")
    output = Path(output).resolve()
    staging_parent = output.parent
    while not staging_parent.is_dir():
        staging_parent = staging_parent.parent
    emitter.input_roots = input_roots
    with TemporaryDirectory(dir=staging_parent, prefix=".uni-session-native-build-") as staging:
        staged = _build_artifacts(
            emitter, source, manifest, compiler, Path(staging), "native", optimize,
            native_artifact, debug_dir=output, native_lto=native_lto, target_cpu=target_cpu)
        verify_sources()
        validate_runtime()
        native_objects_reused = emitter.native_objects.reused
        output.mkdir(parents=True, exist_ok=True)
        # Source/compiler guards precede both persistent-cache and artifact
        # publication. Compilation/link failures leave the destination intact.
        publish_cache(staging, output)
        artifacts = [artifact.replace(output / artifact.name) for artifact in staged]
    if not build_facts:
        (output / "build.json").unlink(missing_ok=True)
        return artifacts, native_objects_reused
    return _with_build_facts(emitter, output, artifacts, source_inputs), native_objects_reused


def _record_native_facts(emitter, output, links, hardening, native_artifact, optimize, native_lto,
                         macho_output=None, debug_options=()):
    """Keep the tool, flags and hardening of this native build for build.json."""
    from crank_lang.backends.c.build_facts import native_facts
    command = emitter.native_objects.command
    if macho_output is not None:
        # Keep the effective install name and object arguments in build.json.
        # The mirror and its prefix flag are transport details of this link.
        mirror = str(output / ".debug-map")
        recorded_links = []
        for link in links:
            link = link.copy()
            if debug_options:
                start = link.index("-oso_prefix") - 1
                del link[start:start + len(debug_options)]
            recorded_links.append([word[len(mirror):] if word.startswith(mirror + os.sep) else word
                                   for word in link])
        links = recorded_links
    emitter.build_facts = native_facts(output, tool=getattr(emitter, "native_tool", {}), compile_command=command,
                                       links=links, hardening=hardening, native_artifact=native_artifact,
                                       optimize=optimize, native_lto=native_lto, published=macho_output)


def _shared_link_options(native, emitter, manifest, *, require_defined, published_dir):
    """Keep target-specific shared library options in the link cache key."""
    from crank_lang.backends.c.native_build import COFF, MACHO
    if native == MACHO:
        # ld64 otherwise records the temporary output path in LC_ID_DYLIB.
        # Each published library needs its own identity, even when two
        # module.so files are linked into one host without any run paths.
        options = ["-install_name", str(published_dir / "module.so")]
        if require_defined:
            options.append("-Wl,-undefined,error")
        return options
    if native != COFF:
        return ["-Wl,--no-undefined"] if require_defined else []
    # lld-link already rejects unresolved symbols. Publish just module.so,
    # without generating an untracked import library next to it.
    names = [entry["symbol"] for entry in manifest.values()]
    if emitter.c_exports:
        names.extend(f"{error.c_name}_message" for error in emitter.surface.errors)
        if emitter.surface.trap_hook:
            names.append(f"{emitter.surface.library}_on_trap")
    if emitter.ir.tests:
        if emitter.profile != "freestanding":
            names.append("crank_live_allocations")
            if getattr(emitter, "native_lines", None) is not None: names.append("crank_set_test_hits")
            if emitter.memory_limit is not None:
                names.append("crank_live_bytes")
        if emitter.watch_stack:
            names.extend(("crank_watch_stack", "crank_run_guarded"))
    return ["-Wl,/noimplib", *(f"-Wl,/export:{name}" for name in names)]


def _macho_staged_objects(objects, staging, published, *, foreign=()):
    """Give ld64 the published object paths in its debug map.

    ld64 records the link inputs in N_OSO for LLDB and dsymutil. Mirror the
    final paths under a disposable root and strip just that root at link
    time. Reused objects already at their published paths need no alias.
    """
    root = staging / ".debug-map"
    inputs = []
    for path in (*objects, *foreign):
        destination = published / path.parent.name / path.name
        if path != destination:
            alias = root / destination.relative_to("/")
            alias.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(path, alias)
            except OSError:
                shutil.copy2(path, alias)
            path = alias
        inputs.append(path)
    # Pass paths containing commas intact. Leave the leading slash on the
    # published name so debug tools can open it from any working directory.
    return inputs, ["-Xlinker", "-oso_prefix", "-Xlinker", str(root)]


def _coff_unit_alias(obj, staging, index):
    """Keep transient cache names out of CodeView records."""
    alias = Path(staging) / f"unit-{index}.o"
    try:
        os.link(obj, alias)
    except OSError:
        shutil.copyfile(obj, alias)
    return alias.name


def _coff_foreign_link_inputs(objects, foreign_objects, staging):
    """Use the same relative input names for both links and their receipt."""
    inputs = [_coff_unit_alias(obj, staging, i) for i, obj in enumerate(objects)]
    inputs.extend(str(path.relative_to(staging)) for path in foreign_objects)
    return inputs


def _foreign_receipt_key(receipt, staging, published):
    """Key the actual link by its published paths, independent of cache hits."""
    from crank_lang.backends.c.native_build import content_key
    mirror = str(staging / ".debug-map")

    def canonical(arg):
        # A fresh Darwin object is mirrored under the temporary root. A
        # cached one is already at the absolute path ld64 records for both.
        if arg.startswith(mirror + os.sep):
            return str(Path(published.anchor) / arg[len(mirror) + 1:])
        return arg.replace(str(staging), str(published))

    return content_key({**receipt,
                        "link_options": [canonical(arg) for arg in receipt["link_options"]],
                        "commands": [[canonical(arg) for arg in cmd] for cmd in receipt["commands"]]})


def _build_native(emitter, source, manifest, compiler, output, target, optimize, common, native_artifact,
                  debug_dir, native_lto, foreign_objects, foreign_inputs, target_cpu,
                  foreign_bitcode, bitcode_pin, libraries=(), hardening=None):
    """Compile, cache and link the native objects; returns the native artifacts."""
    artifacts = []
    cfile = output/"module.c"
    from crank_lang.backends.c.native_build import (COFF, ELF, MACHO, Hardening, SharedObjectCache, build_objects,
                                                    host_target, lto_link_options, run_links)
    if hardening is None: hardening = Hardening()
    native = host_target()
    native_common = common.copy()
    native_common.remove(str(cfile))
    if optimize:
        # -O3 fully unrolls short fixed-count loops (n-body pairs); IEEE results
        # are unchanged because fast-math and contraction stay off.
        native_common[native_common.index("-O2")] = "-O3"
    # The flag is part of every object's compile command, so it is part of
    # every object cache key; the default stays a portable build.
    native_common += target_cpu_option(target_cpu, target, optimize)
    # Keep explicit SIMD selections and probes in the compile facts and cache
    # keys. Automatic selection with no vector emission can share scalar objects.
    if emitter._native_simd:
        if emitter._explicit_native_simd or emitter._native_vectors_emitted:
            native_common.append("-DUNI_NATIVE_SIMD=1")
    else:
        if 8 in emitter._native_vector_add_widths:
            native_common.append("-DUNI_EXPERIMENTAL_SIMD_NARROW_ADD=1")
        if 32 in emitter._native_vector_add_widths:
            native_common.append("-DUNI_EXPERIMENTAL_SIMD_ADD32=1")
        if 64 in emitter._native_vector_add_widths:
            native_common.append("-DUNI_EXPERIMENTAL_SIMD_ADD64=1")
        if 8 in emitter._native_vector_compare_widths:
            native_common.append("-DUNI_EXPERIMENTAL_SIMD_NARROW_COMPARE=1")
        if 32 in emitter._native_vector_compare_widths:
            native_common.append("-DUNI_EXPERIMENTAL_SIMD_WIDE_COMPARE=1")
        if emitter._native_simd_int:
            native_common.append("-DUNI_EXPERIMENTAL_SIMD_INT=1")
    native_common += hardening.compile_options(program_only=native_artifact == "exe")
    if NATIVE_ALLOC_PROFILE: native_common.append("-DUNI_ALLOC_PROFILE")
    threads = getattr(emitter, "file_threads", NATIVE_THREADS)
    if threads: native_common += native.thread_options(threads)
    link_options = lto_link_options(native_lto)
    if native_lto != "none":
        native_common.append("-flto=" + native_lto)
    with phase("native objects"):
        # Release builds without LTO compile module.c as one unit: Clang
        # inlines only within a unit, and small library calls in hot loops
        # (core.map increment, core.text hashing and comparison) otherwise
        # cost a frame each. Debug and LTO builds keep per-module objects.
        # A static library is always one unit: only its exports are global then, so
        # two of them link into one program.
        # Coverage probes share a translation-unit-local pointer set by the test child.
        whole = native_artifact == "static" or (optimize and native_lto == "none") or emitter.native_lines is not None
        watch = emitter.runtime_text("c_stack_watch.h") if emitter.watch_stack and sys.platform == "linux" else None
        if emitter.watch_stack and emitter.ir.tests and sys.platform == "darwin":
            # The isolated child installs its own hook. No signal handlers in macOS programs.
            native_common.append("-DUNI_MACOS_TEST_WATCH=1")
            watch = emitter.runtime_text("c_macos_test_stack.h")
        objects = build_objects(emitter, debug_dir or output, native_common,
                                whole_program=source if whole else None,
                                stack_watch=watch,
                                cache_output=output if debug_dir is not None else None,
                                link_options=link_options, shared=SharedObjectCache.from_environment())
    if native_artifact == "static":
        archive = output / STATIC_LIBRARY
        archive.unlink(missing_ok=True)
        archiver = shutil.which("llvm-ar") or shutil.which("ar")
        if not archiver: raise ValueError("ar or llvm-ar is required for --native-artifact static")
        with phase("link"), TemporaryDirectory(dir=output, prefix=".archive-") as members:
            # The archive keeps the file name of its one object, and the cache names objects by machine.
            [built] = objects
            if TOOLS[0] is not None: TOOLS[0].ran(archiver)
            member = shutil.copyfile(built, Path(members) / "module.o")
            subprocess.run([archiver, "rcsD", str(archive), str(member)], check=True, capture_output=True, text=True, timeout=60)
        _record_native_facts(emitter, output, [], hardening, native_artifact, optimize, native_lto)
        return [archive]
    links = []
    macho_output = (getattr(emitter, "reproduce_output", None) or debug_dir or output) if native == MACHO else None
    debug_options = []
    link_cwd = output if native == COFF and foreign_objects and not libraries else None
    if macho_output is not None and macho_output != output:
        link_inputs, debug_options = _macho_staged_objects(objects, output, macho_output, foreign=foreign_objects)
        link_options += debug_options
    elif link_cwd is not None:
        link_inputs = _coff_foreign_link_inputs(objects, foreign_objects, output)
    else:
        link_inputs = [*objects, *foreign_objects]
    # ThinLTO keeps per-module objects and still inlines across modules at
    # link time; LLD's persistent backend cache then skips optimizing and
    # code-generating modules whose bitcode and imports are unchanged.
    # Staged builds link against a seeded copy and publish new entries
    # with the object cache.
    from crank_lang.backends.c.native_build import thinlto_cache_options, thinlto_cache_entries, seed_thinlto_cache
    from crank_lang.support.compiler_profile import active as active_profile
    if native_lto == "thin" and debug_dir is not None:
        seed_thinlto_cache(debug_dir, output)
    cache_options = thinlto_cache_options(native_lto, output)
    cached_before = thinlto_cache_entries(output) if cache_options else set()
    # Explicit LTO already selects a linker, including lld-link for COFF.
    driver_options = [] if link_options else native.link_options()
    link_options = [*link_options, *cache_options]
    if native == COFF and not libraries:
        # Keep the linker's default source root out of the PDB and PE GUID.
        link_options.append("-Wl,/pdbsourcepath:.")
    # After the objects that need them, in command-line order.
    library_options = native.library_options(libraries)
    if getattr(emitter, "uses_random", False):
        library_options += native.random_library()
    if native_artifact != "exe":
        dest=output/"module.so"
        # The pool's workers never end, so dlclose must not unmap their code.
        resident = ["-Wl,-z,nodelete"] if threads and native == ELF else []
        shared = _shared_link_options(native, emitter, manifest, published_dir=macho_output or debug_dir or output,
                                      require_defined=bool(foreign_inputs or foreign_bitcode or libraries))
        links.append([*native_common,*driver_options,*link_options,*map(str,link_inputs),"-shared",*hardening.link_options(program=False),*resident,*library_options,*shared,*native.math_library(),"-o",str(dest)])
        artifacts.append(dest)
    if native_artifact != "shared" and "__run" in manifest:
        dest=output/native.program_name
        # Preserve library loading for foreign code. Only the executable
        # link can omit unused libm, even when also producing a library.
        standalone = optimize and not (foreign_objects or foreign_inputs or foreign_bitcode or libraries
                                       or emitter.foreign_functions or emitter.provider_enabled)
        links.append([*native_common, *driver_options, *link_options, *map(str, link_inputs),
                      *hardening.link_options(program=True), *library_options,
                      *native.math_library(standalone=standalone), "-o", str(dest)])
        artifacts.append(dest)
    if link_cwd is not None:
        for command in links:
            dest_index = command.index("-o") + 1
            command[dest_index] = Path(command[dest_index]).name
    # The shared and executable links read the same objects and write
    # distinct files, so they run concurrently; errors surface in order.
    with phase("link"):
        # Staged Linux links can hit the last published receipt after an edit
        # that left the generated units unchanged. Keep LTO links separate
        # until their plugin inputs and temporary paths are accounted for.
        published = debug_dir if native in (COFF, MACHO) else None
        generated = None
        if native == ELF and debug_dir is not None and native_lto == "none":
            published, generated = debug_dir, emitter.native_objects.digests

        def link(command):
            return _link_reusing(command, output, reusable=not foreign_objects and not libraries,
                                 published=published, link_cwd=link_cwd, generated=generated,
                                 driver=emitter.native_tool.get("driver"), linking=emitter.native_linking,
                                 digests=getattr(emitter, "native_digests", None))
        # On an ordinary Linux driver -### reads the same inputs as the
        # actual link and prints its jobs without creating any outputs. Run
        # that exact query alongside the link. A wrapper, config, custom
        # linker or LTO job keeps its existing serial order.
        probe = None
        if (sys.platform == "linux" and generated and links and (foreign_inputs or libraries)
                and native_common[0] == compiler):
            from crank_lang.backends.c.native_build import link_driver_trace, staged_elf_linker
            if staged_elf_linker(links[0], Path(compiler).resolve(), emitter.native_tool.get("driver"),
                                 emitter.native_linking) is not None:
                probe = link_driver_trace
        linker_trace = run_links(links, link, probe)
    if native == COFF:
        # Both -g and -gline-tables-only produce a PDB beside each image.
        # Publish it with the image before the staging folder is removed.
        artifacts.extend([image.with_suffix(".pdb") for image in artifacts])
    _record_native_facts(emitter, output, links, hardening, native_artifact, optimize, native_lto,
                         macho_output, debug_options)
    if cache_options:
        added = len(thinlto_cache_entries(output) - cached_before)
        if active_profile(): active_profile().add_counter("native_thinlto_backends_compiled", added)
    if foreign_inputs or foreign_bitcode or libraries:
        from crank_lang.backends.c.native_build import tool_identity, link_tool_identity, digest_file
        # build_objects has asked this compiler in this build, and its objects are keyed by that answer.
        # Only another compiler is asked again: one more driver process and one more read of the binary.
        tool = getattr(emitter, "native_tool", None) if native_common[0] == compiler else None
        if not isinstance(tool, dict) or "binary" not in tool: tool = tool_identity(compiler)
        receipt = {"format": "unified.native-foreign.v1", "foreign_objects": list(foreign_inputs),
                   "tool": {name: value for name, value in tool.items() if name != "linking"}, "link_options": link_options,
                   "target": "native", "optimize": optimize, "native_artifact": native_artifact,
                   "linker": link_tool_identity(links[0], cwd=link_cwd, trace=linker_trace),
                   "commands": links, "generated_objects": [digest_file(p) for p in objects]}
        if foreign_bitcode:
            # Recorded only for bitcode builds: receipts without it keep their key.
            receipt["foreign_bitcode"] = list(foreign_bitcode)
            receipt["bitcode_pin"] = bitcode_pin
            receipt["native_lto"] = native_lto
        if libraries: receipt["link_libraries"] = list(libraries)
        if emitter.provider_enabled:
            receipt["native_providers"] = {"abi_version": 1,
                "descriptor_symbols": [n.attrs['c_symbol'] for n in emitter.native_providers.values()],
                "abi_header_sha256": digest_file(output / "uni_allocator_provider.h")}
        receipt["key"] = _foreign_receipt_key(receipt, output, debug_dir or output)
        path = output / "module.native.json"
        path.write_text(json.dumps(receipt, indent=2) + "\n")
        artifacts.append(path)
    return artifacts


def _link_reusing(command, output, *, reusable, published=None, link_cwd=None, linking=None, digests=None,
                  generated=None, driver=None):
    """Link once per content key; an unchanged link keeps its published output.

    Generated objects are content-addressed, so the command names their exact
    contents. The key adds the compiler and system linker binaries and the
    tool environment; the receipt pins the produced file's digest, so an
    edited or replaced output is linked again. Foreign inputs always relink.
    linking is how Clang says it links on Linux. There the receipt also holds
    the libraries and scripts that the linker read (LinkInputs), and a link
    whose inputs are not known is done again. digests has the tool binaries
    that this build has already read (native_build.tool_digest): the links of
    one build read the compiler and the linker once, the next build reads them again.
    A staged Linux link also supplies generated, mapping its object paths to the
    digests taken by the current object validation or compilation.
    """
    import os
    from crank_lang.backends.c.native_build import (COFF, COMPILER_SECONDS, ELF, LINK_ENV, MACHO, TOOL_ENV, LinkInputs, compiler_limit,
                                                    content_key, digest_file, host_target, tool_digest, write_atomic)
    dest = Path(command[command.index("-o") + 1])
    native = host_target()
    # ld64 writes object modification times into N_OSO. The object names
    # already identify their contents, so use deterministic debug maps.
    # Limit the override to this linker process, including its children.
    link_env = dict(os.environ, ZERO_AR_DATE="1") if native == MACHO else None
    def link(options=()):
        with compiler_limit(f"linking {dest.name}"):
            if link_cwd is not None:
                compiler_process.run(command, check=True, capture_output=True, text=True,
                                     timeout=COMPILER_SECONDS, cwd=link_cwd)
            elif native == COFF and "-Wl,/pdbsourcepath:." in command:
                # The PDB records object names. Cache keys include PATH and
                # other machine inputs, so use stable aliases in link order
                # for both new and previously published objects. Keep the
                # original keys for reuse checks and isolate concurrent links.
                from crank_lang.backends.c.native_build import coff_published_command
                with TemporaryDirectory(dir=output, prefix=".coff-") as cwd:
                    invocation = coff_published_command(command, output, Path(".."))
                    unit = 0
                    for index, word in enumerate(command):
                        if not word.endswith(".o") or Path(word).parent.name != ".native-cache":
                            continue
                        invocation[index] = _coff_unit_alias(word, cwd, unit)
                        unit += 1
                    compiler_process.run(invocation, check=True, capture_output=True, text=True,
                                         timeout=COMPILER_SECONDS, cwd=cwd)
            else:
                at = command.index("-o")
                compiler_process.run([*command[:at], *options, *command[at:]], check=True, capture_output=True, text=True,
                                     timeout=COMPILER_SECONDS, env=link_env)
    if not reusable: return link()
    compiler = Path(shutil.which(command[0]) or command[0]).resolve()
    if native == ELF and published is not None:
        from crank_lang.backends.c.native_build import staged_elf_linker
        linker = staged_elf_linker(command, compiler, driver, linking)
        if not generated or linker is None:
            if TOOLS[0] is not None: TOOLS[0].link(None)
            return link()
    else:
        linker = shutil.which(native.system_linker)
        if linker: linker = Path(linker).resolve()
    environment = {name: os.environ.get(name) for name in TOOL_ENV}
    if link_env is not None:
        environment["ZERO_AR_DATE"] = link_env["ZERO_AR_DATE"]
    if native == ELF: environment |= {name: os.environ.get(name) for name in LINK_ENV}
    keyed_command = command
    if native == MACHO and published is not None:
        # Keep fresh and reused ld64 inputs identical in the receipt. The
        # mirror root is removed by -oso_prefix, so only the published
        # object name matters. Preserve every other flag and tool path.
        mirror = str(output / ".debug-map")
        keyed_command = []
        for word in command:
            if word.startswith(mirror + os.sep):
                word = word[len(mirror):]
            elif word == mirror or word.startswith(str(output) + os.sep):
                word = str(published) + word[len(str(output)):]
            keyed_command.append(word)
    elif native == ELF and published is not None:
        # Only relocate objects validated by build_objects and the destination.
        # Include the bytes observed this build. A recompiled object can have
        # a new digest under the same name after a unit-specific include edit.
        keyed_command = [[str(published / ".native-cache" / Path(word).name), generated[word]]
                         if word in generated else word for word in command]
        keyed_command[command.index("-o") + 1] = str(published / dest.name)
    elif published is not None:
        from crank_lang.backends.c.native_build import coff_published_command
        keyed_command = coff_published_command(command, output, published)
    link_format = "unified.coff-link.v2" if native == COFF else "unified.native-link.v1"
    key = content_key({"format": link_format, "command": keyed_command,
                       "compiler": [str(compiler), tool_digest(compiler, digests)],
                       "linker": [str(linker), tool_digest(linker, digests)] if linker else None,
                       "environment": environment, **({"linking": linking, "umask": umask()} if native == ELF else {})})
    def receipt_for_outputs():
        record = {"key": key, "output": digest_file(dest)}
        if native == ELF: record["mode"] = dest.stat().st_mode  # a program that lost its x bits is linked again
        if native == COFF:
            record["pdb"] = digest_file(dest.with_suffix(".pdb"))
        return record

    receipt_path = Path(output) / ".native-cache" / ("link-" + dest.name + ".json")
    images = (dest, dest.with_suffix(".pdb")) if native == COFF else (dest,)
    previous = receipt_path if published is None else Path(published) / ".native-cache" / receipt_path.name
    try:
        receipt = json.loads(previous.read_text())
        if receipt["key"] == key:
            if published is not None:
                # Check the copies that will be published, not the originals.
                # A failed build must never modify the last good image or PDB.
                for path in images:
                    original = Path(published) / path.name
                    if native == ELF and original.lstat().st_mode != receipt["mode"]:
                        raise ValueError("published image mode changed")
                    shutil.copyfile(original, path)
                    if native in (ELF, MACHO):
                        path.chmod(original.stat().st_mode & 0o777)
            inputs = receipt.pop("inputs", None)
            if receipt == receipt_for_outputs() and (native != ELF or inputs is not None and LinkInputs.unchanged(inputs)):
                if inputs is not None and TOOLS[0] is not None: TOOLS[0].link(inputs)
                return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if published is not None:
        for path in images:
            path.unlink(missing_ok=True)
    receipt_path.unlink(missing_ok=True)
    if native == ELF:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        read = LinkInputs(linking or "", receipt_path.with_suffix(".d"))
        try: link(read.options())
        except subprocess.CalledProcessError:
            # Another linker may not know the option, and an error is to name the command without it.
            read.rule.unlink(missing_ok=True)
            if TOOLS[0] is not None: TOOLS[0].link(None)
            return link()
        inputs = read.read(command) if linking else None
        if TOOLS[0] is not None: TOOLS[0].link(inputs)
        if inputs is None: return None
        write_atomic(receipt_path, json.dumps(receipt_for_outputs() | {"inputs": inputs}) + "\n")
        return None
    link()
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(receipt_path, json.dumps(receipt_for_outputs()) + "\n")
    return None


WASM_MODULE_CACHE = "wasm-modules"


class _WasmBuild:
    """One Clang Wasm compile/link, started early to run beside the native build.

    The Wasm module is a pure function of the command, module.c, the include
    closure Clang resolves for wasm32, the compiler and wasm-ld binaries and
    the tool environment. A module built under the same content key is reused
    from the output's .native-cache/wasm-modules instead of compiling and linking again.
    """

    FORMAT = "unified.wasm-module.v1"

    def __init__(self, command, source, dest, cache, *, published_cache=None):
        self.published_cache = Path(published_cache) if published_cache is not None else None
        self.command, self.source, self.dest, self.cache = command, source, Path(dest), Path(cache)
        # Clang runs in the folder of module.c and gets its bare name, so neither the
        # module nor its key holds a folder. Only the output option does.
        self.folder = self.dest.parent
        output_index = command.index("-o")
        self.key_command = command[:output_index] + command[output_index + 2:]
        self.error, self.reused, self.known, self.dependencies = None, False, True, ()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=compiler_process.worker(self._run), name="uni-wasm", daemon=True)
        self.thread.start()

    def _spawn(self, command):
        # A cancelled build lets the running step end (bounded by its timeout)
        # and skips the rest.
        if self.stopped.is_set():
            raise RuntimeError("Wasm build cancelled")
        from crank_lang.backends.c.native_build import COMPILER_SECONDS, compiler_limit
        with compiler_limit("the Wasm module"):
            return compiler_process.run(command, stdin=subprocess.DEVNULL, check=True, capture_output=True,
                                        text=True, timeout=COMPILER_SECONDS, cwd=self.folder)

    def _wrapped_link(self, compiler):
        """What a script in the place of Clang adds to the link: [words, digests of the files they name].

        wasm-ld lists no inputs, but Clang alone links nothing except module.c. known tells whether the
        words name every file: not with a library that is searched for, nor with a file of options."""
        import shlex
        from crank_lang.backends.c.native_build import digest_file, is_script
        if not is_script(compiler): return None
        trace = self._spawn([*self.key_command, "-###"]).stderr
        words = [word for word in shlex.split(trace.rstrip("\n").rpartition("\n")[2]) if not word.endswith(".o") or os.path.exists(word)]
        self.known = bool(words) and not any(word.startswith(("@", "-l")) for word in words)
        files = {self.folder / word for word in words[1:]} | {self.folder / word.partition("=")[2] for word in words[1:] if "=" in word}
        return [words, [(str(path), digest_file(path)) for path in sorted(files - {self.dest}) if path.is_file()]]

    def _key(self):
        import os
        from crank_lang.backends.c.native_build import TOOL_ENV, content_key, digest_file, rule_prerequisites
        compile_only = [arg for arg in self.key_command if not arg.startswith("-Wl,")]
        scan = self._spawn([*compile_only, "-Wno-unused-command-line-argument",
                            "-M", "-MT", "wasm"]).stdout
        dependencies = rule_prerequisites(scan, compile_only)
        self.dependencies = dependencies
        compiler = Path(shutil.which(self.command[0]) or self.command[0]).resolve()
        linker = shutil.which("wasm-ld")
        return content_key({
            "format": self.FORMAT, "command": self.key_command,
            "source": sha256(self.source.encode()).hexdigest(),
            "dependencies": [(path, digest_file(self.folder / path)) for path in dependencies],
            "wrapped": self._wrapped_link(compiler),
            "compiler": [str(compiler), digest_file(compiler)],
            "linker": [str(Path(linker).resolve()), digest_file(Path(linker).resolve())] if linker else None,
            "environment": {name: os.environ.get(name) for name in TOOL_ENV},
        })

    def _run(self):
        try:
            key = self._key()
            cached = self.cache / (key + ".wasm")
            for found in (self.published_cache / (key + ".wasm") if self.published_cache else None, cached) if self.known else ():
                if found is not None and found.is_file() and found.stat().st_size:
                    # wasm-ld makes a new file that may be executed, so a copy is made like that too.
                    self.dest.unlink(missing_ok=True)
                    with open(found, "rb") as cached, open(self.dest, "xb", opener=lambda path, flags: os.open(path, flags, 0o777)) as copy:
                        shutil.copyfileobj(cached, copy)
                    self.reused = True
                    return
            self._spawn(self.command)
            if not self.dest.stat().st_size:
                raise ValueError("Wasm link produced an empty module")
            self.cache.mkdir(parents=True, exist_ok=True)
            from tempfile import NamedTemporaryFile
            with NamedTemporaryFile(dir=self.cache, suffix=".wasm", delete=False) as stream:
                temporary = Path(stream.name)
            try:
                shutil.copyfile(self.dest, temporary)
                temporary.replace(cached)
            finally:
                temporary.unlink(missing_ok=True)
        except BaseException as error:
            self.error = error

    def finish(self):
        try: self.thread.join()
        except KeyboardInterrupt:
            compiler_process.stop_all()
            raise
        if self.error is not None:
            raise self.error

    def cancel(self):
        self.stopped.set()
        self.thread.join()


# Named so that -lmodule finds it.
STATIC_LIBRARY = "libmodule.a"


def dependency_file(output, targets, sources):
    """A make rule, as cc -MMD -MP writes it: targets in output, spelled as the caller spelled output,
    depend on every source file read and on the crank.toml that governs them."""
    from crank_lang.frontend.modules import nearest_config
    def spelled(path): return re.sub(r"([ #])", r"\\\1", os.fspath(path).replace("$", "$$"))
    files = dict.fromkeys(str(Path(path).resolve()) for path in sources if Path(path).is_file())
    folders = {}  # one search per folder of this rule: the modules of a folder share their crank.toml
    for path in list(files):
        config = nearest_config(path, folders)
        if config is not None: files[str(config)] = None
    rule = " ".join(spelled(os.path.join(output, name)) for name in targets) + ":"
    return (" \\\n  ".join([rule, *map(spelled, files)]) + "\n"
            # An empty rule each, so that make does not stop at a deleted module.
            + "".join(f"\n{spelled(path)}:\n" for path in files))


def with_trap_hook(header):
    """c_runtime.h for a native library with C exports: every trap ends in uni_trap_end of c_trap_hook.h."""
    start = "#if defined(__wasm__) || defined(UNI_FREESTANDING)\nstatic __attribute__((unused)) void uni_trap(void)"
    silent = "static __attribute__((unused, noreturn)) void uni_trap(void) { fflush(stdout); __builtin_trap(); }"
    if header.count(start) != 1 or header.count(silent) != 1: raise ValueError("c_runtime.h has no place for c_trap_hook.h")
    hook = runtime_files.read("c_trap_hook.h")
    header = header.replace(silent, "static __attribute__((unused, noinline, cold, noreturn)) void uni_trap(void) "
                                    '{ uni_trap_end("error: A check of the Crank runtime failed"); }')
    return "#define UNI_TRAP_HOOK 1\n" + header.replace(start, "#ifndef __wasm__\n" + hook + "#endif\n" + start)


def module_header(emitter):
    """module.h: what C and C++ callers of a native build include."""
    from crank_lang.frontend.export_surface import c_header
    return c_header(emitter.surface)


def cxx_module_header(emitter):
    """module.hpp, for a library with C exports: the same functions for C++23."""
    from crank_lang.frontend.export_surface import cxx_header
    return cxx_header(emitter.surface)


def python_module(emitter):
    """module_ctypes.py, beside the module.so of a native library: the same functions for Python through ctypes."""
    from crank_lang.frontend.export_surface import python_binding
    return python_binding(emitter.surface)


def _build_artifacts(emitter, source, manifest, compiler, output, target, optimize,
                     native_artifact, *, debug_dir=None, wasm_memory_pages=None, native_lto="none",
                     foreign_objects=(), foreign_inputs=(), target_cpu=None, foreign_headers=(),
                     foreign_bitcode=(), bitcode_pin=None, memory_limit=None, wasi=False, libraries=(),
                     hardening=None):
    if emitter.component:
        # Before any compiler runs: E217 for an export that WIT cannot state.
        world = emitter.world
    cfile=output/"module.c"; cfile.write_text(source)
    (output/"module.json").write_text(json.dumps(manifest,indent=2)+"\n")
    typed = {**emitter.program.dump(), "c_symbols": emitter.function_symbols}
    if emitter.debug_lines:
        typed["c_debug"] = dict(functions=emitter.debug_functions)
    folder, collections = getattr(emitter, "input_roots", (None, ()))
    if folder is not None:
        # As the trap reports of a release library name a file: from the root file's folder, or COLLECTION:path.
        from crank_lang.backends.c.build_facts import name_files
        import functools
        name_files(typed, functools.cache(lambda file: release_source_name(file, folder, collections)))
    if emitter.debug_lines:
        # A record may have a field named "file". Its type is never a path.
        from crank_lang.debug_inspect import describe_types
        typed["c_debug"]["types"] = describe_types(emitter.program)
        typed["c_debug"]["c_types"] = {name: str(ty) for ty, (name, _) in emitter.types.items()} | {"uni_str": "str"}
    (output/"module.ir.json").write_text(json.dumps(typed,indent=2)+"\n")
    (output/"module.layouts.json").write_text(json.dumps(emitter.layout_manifest(),indent=2)+"\n")
    imports_header = emitter.foreign_header() if emitter.foreign_functions or emitter.provider_enabled else ""
    (output/"module.h").write_text(module_header(emitter))
    if emitter.c_exports: (output / "module.hpp").write_text(cxx_module_header(emitter))
    if imports_header: (output / "module.imports.h").write_text(imports_header)
    if foreign_headers:
        if not emitter.foreign_functions and not emitter.c_exports:
            raise ValueError("--foreign-header checks extern \"C\" declarations; the program has none")
        from crank_lang.frontend.c_interop import export_prototype, foreign_prototype, run_foreign_header_probe
        declarations = [foreign_prototype(fn, fn.attrs["c_symbol"]) + ";" for fn in emitter.foreign_functions.values()]
        declarations += [export_prototype(function) for function in emitter.surface.functions]
        run_foreign_header_probe(compiler, declarations, emitter.c_records, foreign_headers, output)
    # An optimized build records lines but no variables. Clang 22 keeps the value of
    # every variable it removes as an expression, and in a long function those grow
    # with each step: 80 checked additions in a row took InstCombine a minute, not 0.3 s.
    common=[compiler,"-std=c11",*(["-O2","-gline-tables-only"] if optimize else ["-O0","-g"]),"-ffp-contract=off","-fno-fast-math","-Wall","-Werror","-Wno-unused-variable","-Wno-unused-function",
            "-Wno-infinite-recursion",str(cfile)]  # E712 reports these at the source, on every backend
    artifacts=[cfile,output/"module.h",output/"module.json",output/"module.ir.json",output/"module.layouts.json"]
    if emitter.c_exports: artifacts.insert(2, output / "module.hpp")
    if emitter.c_exports and target == "native":
        (output / "module_ctypes.py").write_text(python_module(emitter))
        artifacts.insert(3, output / "module_ctypes.py")
    if emitter.component:
        artifacts.append(output / "module.wit")
    if emitter.foreign_functions or emitter.provider_enabled:
        artifacts.append(output / "module.imports.h")
    if emitter.provider_enabled:
        abi_path = output / "uni_allocator_provider.h"
        abi_path.write_text(emitter.provider_abi_header)
        artifacts.append(abi_path)
    # The Wasm compile/link reads only module.c and writes only module.wasm, so
    # it starts before the native objects and overlaps them. A native failure
    # still surfaces first: the Wasm process is then stopped and discarded.
    wasm_build = None
    if target in {"wasm","both"}:
        wasm_dest = output/"module.wasm"
        from crank_lang.backends.c.native_build import DEBUG_FOLDER
        wasm_command = [str(Path(compiler).absolute()), *common[1:-1], cfile.name, DEBUG_FOLDER, "--target=wasm32", "-ffreestanding", "-fno-builtin", "-nostdlib",
                        "-Wl,--no-entry", "-Wl,--export-memory",
                        *(f'-Wl,--export={v["symbol"]}' for v in manifest.values() if "c_export" not in v)]
        # Both Wasm backends end in R011 at a similar depth.
        stack = clang_wasm_stack(emitter, optimize=optimize, memory_limit=memory_limit, memory_pages=wasm_memory_pages)
        wasm_command.extend([f"-Wl,-z,stack-size={stack}", f"-DUNI_WASM_STACK_BYTES={stack}"])
        if reports_wasm_stack(emitter):
            # crank_trap_report tells an exhausted stack by its place at address 0. Behind
            # the data, where wasm-ld puts it, a deep stack would first overwrite the data.
            wasm_command.append("-Wl,--stack-first")
            if wasi and not optimize: wasm_command.append("-finstrument-function-entry-bare")  # calls c_wasi_stack_report.h
        if emitter.region_only and wasm_memory_pages is None:
            wasm_command.append("-Wl,--no-growable-memory")
        if memory_limit is not None:
            # A sizing link: wasm-ld's default initial memory is the stack and
            # static data rounded up to pages, which the heap reserve adds to.
            from crank_lang.backends.c.native_build import COMPILER_SECONDS, compiler_limit
            with phase("Clang Wasm compile/link"), compiler_limit("the Wasm module"):
                compiler_process.run([*wasm_command, "-o", str(wasm_dest)], check=True,
                                     capture_output=True, text=True, timeout=COMPILER_SECONDS, cwd=output)
            wasm_memory_pages = memory_limit_pages(memory_limit, wasm_initial_pages(wasm_dest.read_bytes()))
        if wasm_memory_pages is not None:
            size = wasm_memory_pages * WASM_PAGE_BYTES
            wasm_command.extend([f"-Wl,--initial-memory={size}", f"-Wl,--max-memory={size}"])
        # New modules are cached in the build's own .native-cache, which a staged
        # build publishes only after every requested artifact succeeded.
        from crank_lang.backends.c.build_facts import clang_wasm_facts
        emitter.wasm_facts = clang_wasm_facts(output, [*wasm_command, "-o", str(wasm_dest)],
                                              compiler=compiler, optimize=optimize)
        wasm_build = _WasmBuild([*wasm_command, "-o", str(wasm_dest)], source, wasm_dest,
                                output/".native-cache"/WASM_MODULE_CACHE,
                                published_cache=Path(debug_dir or output)/".native-cache"/WASM_MODULE_CACHE)
    try:
        if target in {"native","both"}:
            artifacts.extend(_build_native(emitter, source, manifest, compiler, output, target, optimize,
                                           common, native_artifact, debug_dir, native_lto, foreign_objects,
                                           foreign_inputs, target_cpu, foreign_bitcode, bitcode_pin, libraries, hardening))
    except BaseException as error:
        if isinstance(error, KeyboardInterrupt): compiler_process.stop_all()
        if wasm_build is not None:
            wasm_build.cancel()
        raise
    if wasm_build is not None:
        dest = wasm_dest
        try:
            with phase("Clang Wasm compile/link"):
                wasm_build.finish()
            if TOOLS[0] is not None:
                TOOLS[0].ran("wasm-ld")
                TOOLS[0].read(wasm_build.dependencies)
        except subprocess.CalledProcessError as error:
            detail = error.stderr or ""
            if wasm_memory_pages is not None and ("initial memory too small" in detail
                                                   or "maximum memory too small" in detail):
                raise ValueError(f"Wasm memory budget of {wasm_memory_pages} pages cannot fit static data "
                                 f"and the reserved stack.\n{detail.strip()}") from error
            raise
        if wasi:
            from crank_lang.backends.shared.wasi_target import verify_wasi_imports
            verify_wasi_imports(dest.read_bytes())
        artifacts.append(dest)
        if emitter.component:
            from crank_lang.backends.shared.wasm_clock_component import build_component
            try: wrapped, wit = build_component(dest.read_bytes(), world)
            except ValueError:  # E217 leaves no part of the refused build
                for written in artifacts: written.unlink(missing_ok=True)
                raise
            artifacts.append(output / "module.component.wasm")
            artifacts[-1].write_bytes(wrapped)
            (output / "module.wit").write_text(wit)
        if emitter.profile == "freestanding" or wasm_memory_pages is not None:
            binary = dest.read_bytes()
        if emitter.profile == "freestanding":
            verified = verify_freestanding_wasm(binary, fixed_memory=emitter.region_only)
            artifacts.append(write_profile_evidence(output, "clang", emitter.reachability, binary, verified))
        if wasm_memory_pages is not None:
            verified = verify_wasm_memory(binary, wasm_memory_pages)
            artifacts.append(write_memory_evidence(output, binary, verified))
    return artifacts

def native_call(directory,name,args):
    directory=Path(directory).resolve(); manifest=json.loads((directory/"module.json").read_text())
    if name not in manifest: raise ValueError(f"Unknown export {name}")
    spec=manifest[name]
    if len(args)!=len(spec["params"]): raise ValueError(f"{name} expects {len(spec['params'])} arguments")
    values=[]
    for t,value in zip(spec["params"],args):
        if t.startswith("f"): values.append(float(value))
        else:
            if isinstance(value, str):
                import re
                if not re.fullmatch(r'[+-]?[0-9]+', value.strip()):
                    raise ValueError(f"{value!r} is not a decimal {t} integer")
            number=int(value)
            if not isinstance(value, (str, bytes)) and value != number:
                raise ValueError(f"{value!r} is not an exact {t} integer")
            low, high = (0, 1) if t == "bool" else INTEGER_RANGES[t]
            if not low<=number<=high: raise ValueError(f"{value} is outside {t} range")
            values.append(number)
    library=ctypes.CDLL(str(directory/"module.so")); fn=getattr(library,spec["symbol"])
    fn.argtypes=[PYCTYPES[t] for t in spec["params"]]; fn.restype=PYCTYPES[spec["return"]]
    return fn(*values)
