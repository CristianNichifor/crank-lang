"""Prepare isolated native Unified diagnostics for the configuration workload."""

import hashlib
import json
from pathlib import Path
import re
import subprocess

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.native_build import host_target
from tools.checks.conformance import checked


ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "benchmarks/config/config-report.crk"
PHASES = ("input", "utf8", "duplicates", "fields", "growth")
COUNTERS = (
    "allocation_requests", "malloc_calls", "allocation_successes", "allocation_requested_bytes",
    "allocation_successful_bytes", "frees", "input_growth_copied_bytes",
    "memcpy_requested_bytes", "prior_entry_visits", "key_comparisons",
)

# Only braces outside C comments and string/character literals delimit blocks.
C_TOKENS = re.compile(r'''/\*[\s\S]*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}]''')
RETURN = r"^ *return (?:UNI_[IE]PACK\([^,\n]+, )?u_v_\d+\)?;$"
# Preserve stack watch, allocation reporting and Windows byte-stream startup.
ENTRY = (r"int main\(void\) \{ ((?:UNI_WATCH_MAIN\(0\); )?"
         r"\n#ifdef UNI_ALLOC_PROFILE\n    if \(atexit\(uni_alloc_profile_dump\)\) return 1;\n#endif\n"
         r"\n#ifdef _WIN32\n    uni_binary_stdio\(\);\n#endif\n)return uni_run\(\); \}")
# The backend marks private functions and unread parameters unused for -Wunused.
UNUSED_ATTRIBUTE = r"__attribute__\(\(unused\)\)"
UNUSED = r"(?:__attribute__\(\(\w+\)\) )*"


def matches(source, pattern, count, label, region=None):
    start, end = region if region is not None else (0, len(source))
    found = list(re.compile(pattern, re.MULTILINE).finditer(source, start, end))
    if len(found) != count:
        raise ValueError(f"{label}: expected {count} generated C anchors, found {len(found)}")
    return found


def literal(source, text, label, region=None):
    return matches(source, re.escape(text), 1, label, region)[0]


def block_end(source, start):
    if source[start] != "{":
        raise ValueError("Expected an opening brace in generated C")
    depth = 0
    for token in C_TOKENS.finditer(source, start):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if depth == 0:
                return token.end()
    raise ValueError("Unterminated block in generated C")


def function_region(source, symbol):
    header = matches(source, rf"^static (?:inline )?{UNUSED}(?:\w+|UNI_[IE]RES\(\w+\)) {re.escape(symbol)}"
                     rf"\((?:[^()\n]|{UNUSED_ATTRIBUTE})*\)\n\{{",
                     1, f"definition of {symbol}")[0]
    return header.end(), block_end(source, header.end() - 1) - 1


def function_symbol(emitter, relative, name, *, specialized=False):
    path = ROOT / relative
    pattern = rf"(?:m\d+__)?{re.escape(name)}" + (r"__ct_\d+" if specialized else "")
    found = [emitter.function_symbols[fn.value] for fn in emitter.ir.functions.values()
             if fn.token.file and Path(fn.token.file).resolve() == path
             and re.fullmatch(pattern, fn.value)]
    if len(found) != 1:
        raise ValueError(f"{relative}: expected one concrete IR function for {name}, found {found}")
    return found[0]


def edits_applied(source, edits):
    previous = 0
    chunks = []
    for start, end, replacement in sorted(edits):
        if not previous <= start <= end <= len(source):
            raise ValueError("Overlapping or invalid diagnostic edit in generated C")
        chunks.extend((source[previous:start], replacement))
        previous = end
    chunks.append(source[previous:])
    return "".join(chunks)


def line_after(source, index):
    return source.index("\n", index) + 1


def add_before(source, anchor, statement):
    start = anchor.start()
    if start and source[start - 1] != "\n":
        raise ValueError("Expected a complete generated C line")
    indent = re.match(" *", anchor[0])[0]
    # Inside a multi-line macro, the inserted line must continue it.
    if source[start:source.index("\n", start)].endswith("\\"):
        statement += " \\"
    return start, start, indent + statement + "\n"


def duplicate_region(source, parse):
    loop = matches(
        source,
        r"^(?P<indent> *)for \(uni_u64 (?P<index>u_index_\d+)=0; "
        r"(?P=index)<u_v_\d+; \+\+(?P=index)\) \{\n"
        r" +const uni_type_\w+ \*(?P<prior>u_prior_\d+) = "
        r"&\(\(\(\*u_collection_\d+\)\)\.data\[(?P=index)\]\);$",
        1, "borrowed prior-entry loop", parse,
    )[0]
    open_brace = source.index("{", loop.start(), loop.end())
    end = block_end(source, open_brace)
    if end > parse[1]:
        raise ValueError("Prior-entry loop extends outside parse")
    comparisons = {}
    for field in ("section", "key"):
        comparisons[field] = matches(
            source, rf"^ +uni_type_\w+ u_v_\d+ = \(uni_type_\w+\)\{{"
            rf"\(\(\(\*{loop['prior']}\)\)\.f_{field}\)\.data, "
            rf"\(\(\(\*{loop['prior']}\)\)\.f_{field}\)\.len\}};$",
            1, f"prior {field} comparison", (loop.end(), end),
        )[0]
    comparisons_body = (comparisons["section"].start(), end)
    # Byte slices compare by length, then as words or memcmp (no per-byte loop).
    matches(source, r"__SIZE_TYPE__ uni_n = ", 2, "byte equality comparisons", comparisons_body)
    reject = matches(source, r"\(uni_type_\w+\)\{\.tag=4\}", 1,
                     "DuplicateKey tag", comparisons_body)[0]
    returns = matches(source, RETURN, 1, "duplicate early return", (reject.end(), end))
    if comparisons["key"].start() <= comparisons["section"].end():
        raise ValueError("Expected key comparison after section comparison")
    return loop, line_after(source, end), comparisons["key"], returns


def call_lines(source, symbol, count, region):
    return matches(source, rf"^ +[^\n;]*\b{re.escape(symbol)}\([^\n;]*\);$",
                   count, f"call to {symbol}", region)


def count_edits(source, runtime, loop, key):
    allocate = literal(
        source, "    if (!bytes || bytes > UNI_ALLOCATION_LIMIT) return 0;\n"
        "    void *p=malloc((size_t)bytes);\n    if (p) UNI_COUNT_UP(uni_live_allocations);",
        "native allocation request and success", runtime,
    )
    release = literal(source, "    if (ptr) { free(ptr); UNI_COUNT_DOWN(uni_live_allocations); }",
                      "native non-null release", runtime)
    input_copy = literal(source, "    for (uni_u64 i=0;i<used;++i) fresh[i]=data[i];",
                         "input growth byte copy", runtime)
    growth = literal(source, "#if defined(__wasm__) || defined(UNI_MEMORY_LIMIT) || defined(UNI_ALLOC_PROFILE)\n"
                     "static __attribute__((unused)) uni_u8 *uni_grow_input(", "input growth by a copy", runtime)
    # Each copy_bytes site emits a wasm memcpy and a native long-run memcpy; the other
    # copies are explicit memcpy calls.
    copies = matches(source, r"\bmemcpy(?=\()", 9, "explicit generated memcpy calls",
                     (runtime[1], len(source)))
    # A short run is copied inline; route it through the counter too so requested bytes stay complete.
    short_runs = matches(source, r"if \(uni_cn > 16\) (?=memcpy\()", 3, "short run copy guards",
                         (runtime[1], len(source)))
    # uni_enlarge relocates the elements of a full buffer; its header moves copy no elements.
    relocation = literal(source, "if (now.len) __builtin_memcpy(", "buffer growth relocation", (runtime[1], len(source)))
    visit_at = line_after(source, source.index("{", loop.start(), loop.end()))
    guard, malloc_source = allocate[0].split("\n", 1)
    return [
        add_before(source, allocate, "++config_profile_allocation_requests;"),
        (allocate.start(), allocate.end(),
         "    config_profile_allocation_requested_bytes += bytes;\n"
         + guard + "\n    ++config_profile_malloc_calls;\n" + malloc_source +
         "\n    if (p) { ++config_profile_allocation_successes;"
         " config_profile_allocation_successful_bytes += bytes; }"),
        (release.start(), release.end(),
         "    if (ptr) { ++config_profile_frees; free(ptr); UNI_COUNT_DOWN(uni_live_allocations); }"),
        # Like a -DUNI_ALLOC_PROFILE build: a growth is one allocation and one release, not a realloc.
        (growth.start(), growth.end(), "#if 1\n"
         "static __attribute__((unused)) uni_u8 *uni_grow_input("),
        add_before(source, input_copy, "config_profile_input_growth_copied_bytes += used;"),
        (visit_at, visit_at, loop["indent"] + "    ++config_profile_prior_entry_visits;\n"),
        add_before(source, key, "++config_profile_key_comparisons;"),
        *((copy.start(), copy.end(), "config_profile_memcpy") for copy in copies),
        *((run.start(), run.end(), "if (1) ") for run in short_runs),
        (relocation.start(), relocation.end(), "if (now.len) config_profile_memcpy("),
    ]


def timed_call(source, call, phase, index=0):
    name = f"config_profile_start_{phase}_{index}"
    indent = re.match(" *", call[0])[0]
    after = line_after(source, call.end())
    return [
        add_before(source, call, f"unsigned long long {name} = config_profile_now();"),
        (after, after, f"{indent}config_profile_{phase} += config_profile_now() - {name};\n"),
    ]


def phase_edits(source, emitter, parse, duplicate_loop, duplicate_end, duplicate_returns):
    def symbol(file, name, **options):
        return function_symbol(emitter, file, name, **options)

    read_report = function_region(source, symbol("benchmarks/config/config-report.crk", "read_report"))
    push = function_region(source, symbol("core/owned_list.crk", "push", specialized=True))
    input_call, = call_lines(source, symbol("core/io.crk", "read_all"), 1, read_report)
    utf8_call, = call_lines(source, symbol("core/utf8.crk", "validate"), 1, parse)
    fields = [
        *call_lines(source, symbol("benchmarks/config/config_linear.crk", "copy_name"), 2, parse),
        *call_lines(source, symbol("benchmarks/config/config_linear.crk", "decode_value"), 1, parse),
    ]
    growth = matches(
        source,
        r"^(?P<indent> *)if \((?P<buffer>u_buffer_\d+)->len == (?P=buffer)->capacity\) \{$",
        1, "full List growth branch", push,
    )[0]
    growth_end = block_end(source, growth.end() - 1) - 1
    if growth_end > push[1]:
        raise ValueError("Growth branch extends outside push")
    region = (growth.end(), growth_end)
    # buffer.push grows a full buffer through one runtime call that reports failure.
    matches(source, r"\buni_enlarge\(", 1, "List growth call", region)
    matches(source, RETURN, 0, "List growth returns", region)
    growth_start = line_after(source, growth.end())
    growth_stop = source.rindex("\n", growth_start, growth_end) + 1
    growth_indent = growth["indent"] + "    "
    duplicate_stop = "config_profile_duplicates += config_profile_now() - config_profile_start_duplicates;"
    growth_stop_code = "config_profile_growth += config_profile_now() - config_profile_start_growth;"
    return [
        *timed_call(source, input_call, "input"),
        *timed_call(source, utf8_call, "utf8"),
        *(edit for i, call in enumerate(fields) for edit in timed_call(source, call, "fields", i)),
        add_before(source, duplicate_loop, "unsigned long long config_profile_start_duplicates = config_profile_now();"),
        (duplicate_end, duplicate_end, duplicate_loop["indent"] + duplicate_stop + "\n"),
        *(add_before(source, anchor, duplicate_stop) for anchor in duplicate_returns),
        (growth_start, growth_start, growth_indent +
         "unsigned long long config_profile_start_growth = config_profile_now();\n"),
        (growth_stop, growth_stop, growth_indent + growth_stop_code + "\n"),
    ]


def diagnostic_header(mode):
    names = COUNTERS if mode == "counters" else PHASES
    record = {
        "backend": "unified", "mode": mode,
        "counters": dict.fromkeys(names, "%llu") if mode == "counters" else {},
        "phase_ns": dict.fromkeys(names, "%llu") if mode == "phases" else {},
    }
    record_format = json.dumps(record, separators=(",", ":")).replace('"%llu"', '%llu')
    variables = [f"config_profile_{name}" for name in names]
    declarations = "".join(f"static unsigned long long {variable};\n" for variable in variables)
    helpers = (
        "static void *config_profile_memcpy(void *dest, const void *src, size_t count) {\n"
        "    config_profile_memcpy_requested_bytes += count;\n"
        "    return memcpy(dest, src, count);\n}\n"
        if mode == "counters" else
        "#define config_profile_now() ((unsigned long long)uni_monotonic_ns())\n"
    )
    return (
        "#define _POSIX_C_SOURCE 200809L\n"
        "#include <stdio.h>\n#include <stdlib.h>\n#include <string.h>\n#include <time.h>\n"
        + declarations + helpers
        + "static void config_profile_report(void) {\n"
        + f"    fprintf(stderr, {json.dumps(record_format + chr(10))}, {', '.join(variables)});\n"
        + "}\n"
    )


def derive_sources(emitter, source):
    # The backend splices the float formatter into the runtime only for programs that print floats.
    from crank_lang.backends.c.backend import include_float_formatter
    header = (ROOT / "runtime/c/c_runtime.h").read_text()
    text = next((candidate for candidate in (include_float_formatter(header, False), include_float_formatter(header, True))
                 if candidate in source), header)
    runtime = literal(source, text, "embedded C runtime").span()
    entry = matches(source, ENTRY, 1, "native main wrapper", (runtime[1], len(source)))[0]
    parse = function_region(source, function_symbol(emitter, "benchmarks/config/config_linear.crk", "parse"))
    loop, end, key, returns = duplicate_region(source, parse)
    variants = {"baseline": source, "no_duplicates": edits_applied(source, [(loop.start(), end, "")])}
    for mode, edits in (
        ("counters", count_edits(source, runtime, loop, key)),
        ("phases", phase_edits(source, emitter, parse, loop, end, returns)),
    ):
        wrapper = "int main(void) { " + entry[1] + "int status = uni_run(); config_profile_report(); return status; }"
        variants[mode] = diagnostic_header(mode) + edits_applied(source, [
            *edits, (entry.start(), entry.end(), wrapper),
        ])
    return variants


def prepare(dest: Path, tools: dict) -> dict:
    """Generate, guard, and compile isolated versions without running benchmarks."""
    dest = dest.resolve()
    emitter = CBackend(checked(PROGRAM))
    source, manifest = emitter.generate()
    variants = derive_sources(emitter, source)
    dest.mkdir(parents=True, exist_ok=True)
    files = {
        "module.ir.json": json.dumps(emitter.program.dump(), indent=2) + "\n",
        "module.json": json.dumps(manifest, indent=2) + "\n",
    }
    files.update({("module.c" if key == "baseline" else f"{key}.c"): text
                  for key, text in variants.items()})
    for name, text in files.items():
        (dest / name).write_text(text)
    commands, executables = {}, {}
    for key in variants:
        c_path = dest / ("module.c" if key == "baseline" else f"{key}.c")
        target = host_target()
        exe = dest / (key + Path(target.program_name).suffix)
        command = [
            str(tools["clang"]), "-std=c11", "-O2", "-g", "-ffp-contract=off", "-fno-fast-math",
            "-Wall", "-Werror", "-Wno-unused-variable", "-Wno-unused-function",
            str(c_path), *target.link_options(), *target.math_library(), "-o", str(exe),
        ]
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise RuntimeError(f"{key} Clang build failed: {result.stderr}")
        commands[key], executables[key] = command, str(exe)
    return {
        "executables": executables,
        "commands": commands,
        "sources": {name: hashlib.sha256((dest / name).read_bytes()).hexdigest() for name in files},
        "notes": [
            "Baseline is ordinary CBackend output compiled with the native release flags.",
            "no_duplicates omits only the prior-entry loop. It is for known-unique input and accepts duplicate keys.",
            "Allocation requests count all calls entering uni_allocate, including zero and over-limit "
            "requests. malloc_calls counts only calls passing that guard and excludes other libc "
            "internal allocations. Both counters exclude source-level size rejections before "
            "uni_allocate. Frees count non-null uni_release calls.",
            "The counters build grows its input by a copy, where the baseline calls realloc. "
            "Copy counts are input growth loop bytes and explicit generated memcpy request bytes. "
            "They exclude compiler-generated copies and implementation details of libc.",
            "Phase clocks are monotonic, non-nested elapsed intervals inclusive of callees and "
            "the failure cleanup contained in the duplicates and growth regions. Input includes buffering; "
            "growth measures the full-list branch before entry push. The phases build has no counters.",
            "Unified measures each of the three field calls separately. The C reference measures "
            "one field block, so clock overhead differs and the field times are not exactly comparable.",
            "Diagnostic builds can change optimizer output. Unmeasured parser work and clock overhead "
            "prevent interpreting the phase sum as an uninstrumented end-to-end timing.",
        ],
    }
