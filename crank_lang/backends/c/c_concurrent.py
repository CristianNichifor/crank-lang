"""The C runtime of a native build whose functions several threads may call.

A C host may call the exports of a program from any number of threads at once.
The runtime of such a program claims arena slots atomically, counts with atomics
and keeps per-call state per thread. Every other program compiles the headers as
they are, so its module.c and binaries do not change. That includes --threads
without exports: a task that opens an arena runs on its caller (task_forms.py),
and c_runtime.h has the atomics that pooled tasks need.
The edits apply after those of c_memory_limit.py, and each anchor must occur
exactly once. Wasm memory is not shared, so Wasm keeps the plain code.
"""
from pathlib import Path

RUNTIME = Path(__file__).parents[3] / "runtime/c"


def replace_once(name, text, old, new):
    if text.count(old) != 1:
        raise AssertionError(f"{name}: concurrent runtime anchor must occur once: {old!r}")
    return text.replace(old, new)


def wasm_only(name, text, start, end, native=""):
    """Keep the text from start up to end for Wasm alone; native takes its place elsewhere."""
    first = text.index(start)
    last = text.index(end, first)
    replace_once(name, text, start, start)
    return f"{text[:first]}#ifdef __wasm__\n{text[first:last]}#else\n{native}#endif\n{text[last:]}"


# One print statement is several writes; the lock of stdout keeps its line whole.
# Its arguments are evaluated before, so no Crank code runs under the lock.
PRINT_LOCK = """#ifdef _WIN32
#define UNI_PRINT_LOCK() _lock_file(stdout)
#define UNI_PRINT_UNLOCK() _unlock_file(stdout)
#else /* -std=c11 hides the POSIX declarations */
extern void flockfile(FILE *);
extern void funlockfile(FILE *);
#define UNI_PRINT_LOCK() flockfile(stdout)
#define UNI_PRINT_UNLOCK() funlockfile(stdout)
#endif
"""

# Generated code reads a counter only through UNI_COUNT_READ.
COUNT_READ = """#ifdef __wasm__
#define UNI_PRINT_LOCK() ((void)0)
#define UNI_PRINT_UNLOCK() ((void)0)
#define UNI_COUNT_READ(x) (x)
#else
#define UNI_COUNT_READ(x) __atomic_load_n(&(x), __ATOMIC_RELAXED)
#endif
"""

# A freestanding object has no thread-local storage, so there an internal error
# result carries its message itself, as a public one does.
RESULT_BY_VALUE = """#if defined(UNI_FREESTANDING) && !defined(__wasm__)
#define UNI_IRES(T) T
#define UNI_IPACK(T, x) (x)
#define UNI_IUNPACK(T, V, x) (x)
#define UNI_ERES(T) T
#define UNI_EPACK(T, x) (x)
#define UNI_EUNPACK(T, V, x) (x)
#define UNI_CRES(T) T
#define UNI_CPACK(T, x) (x)
#define UNI_CUNPACK(T, V, x) (x)
#elif !defined(__wasm__)
"""

LIMIT_PLAIN = """#define UNI_MEMORY_FITS(n) ((n)<=UNI_MEMORY_LIMIT-uni_live_bytes)
#define UNI_MEMORY_CHARGE(n) (uni_live_bytes+=(n))
#define UNI_MEMORY_REFUND(n) (uni_live_bytes-=(n))
"""
# An addition undone on refusal could refuse a smaller request of another
# thread that still fits, so the reservation is one compare-and-swap.
LIMIT_ATOMIC = f"""#ifdef __wasm__
{LIMIT_PLAIN}#else
static __attribute__((unused)) int uni_memory_reserve(uni_u64 bytes) {{
    uni_u64 live=__atomic_load_n(&uni_live_bytes,__ATOMIC_RELAXED);
    do {{ if (bytes>UNI_MEMORY_LIMIT-live) return 0; }}
    while (!__atomic_compare_exchange_n(&uni_live_bytes,&live,live+bytes,1,__ATOMIC_RELAXED,__ATOMIC_RELAXED));
    return 1;
}}
#define UNI_MEMORY_FITS(n) uni_memory_reserve(n)
#define UNI_MEMORY_CHARGE(n) ((void)0)
#define UNI_MEMORY_REFUND(n) ((void)__atomic_fetch_sub(&uni_live_bytes,(n),__ATOMIC_RELAXED))
#endif
"""


def concurrent_runtime(text, memory_limit):
    """c_runtime.h, with the memory limit already applied when memory_limit is set."""
    name = "c_runtime.h"
    text = replace_once(name, text, "#if UNI_THREADS\n#define UNI_THREAD_LOCAL _Thread_local\n",
                        COUNT_READ + "#ifndef __wasm__\n#ifdef UNI_FREESTANDING\n#define UNI_THREAD_LOCAL\n"
                        "#else\n#define UNI_THREAD_LOCAL _Thread_local\n#endif\n")
    # A weak symbol would be one copy for all Crank libraries of a program, and
    # they may be built with different options, so each library has its own.
    error = '__attribute__((weak, visibility("hidden"))) UNI_THREAD_LOCAL uni_str uni_ires_error;\n'
    text = replace_once(name, text, error, f"#ifdef __wasm__\n{error}#elif !defined(UNI_FREESTANDING)\n"
                        "UNI_RUNTIME_STORAGE UNI_THREAD_LOCAL uni_str uni_ires_error UNI_RUNTIME_INIT(= {0});\n#endif\n")
    start = "struct uni_pool_state uni_pool = {PTHREAD_MUTEX_INITIALIZER, PTHREAD_COND_INITIALIZER, PTHREAD_COND_INITIALIZER};\n"
    text = replace_once(name, text, '__attribute__((weak, visibility("hidden"))) ' + start,
                        "UNI_RUNTIME_STORAGE " + start.replace("= {", "UNI_RUNTIME_INIT(= {").replace("};", "});"))
    text = replace_once(name, text, "   weak hidden definition the linker merges into one, and only the first submit\n"
                                    "   anywhere starts the workers.",
                        "   one definition of the runtime unit, and only the first submit anywhere\n"
                        "   starts the workers.")
    text = replace_once(name, text, "#ifndef __wasm__\ntypedef struct { uni_u64 value; uni_u64 failed; } uni_ires;\n",
                        RESULT_BY_VALUE + "typedef struct { uni_u64 value; uni_u64 failed; } uni_ires;\n")
    text = replace_once(name, text, "#if UNI_THREADS\nstatic volatile char uni_alloc_profile_busy;\n",
                        "#ifndef __wasm__\nstatic volatile char uni_alloc_profile_busy;\n")
    writer = "static __attribute__((unused)) void uni_write(uni_str s) { fwrite("
    text = replace_once(name, text, writer, PRINT_LOCK + writer)
    if memory_limit:
        text = replace_once(name, text, LIMIT_PLAIN, LIMIT_ATOMIC)
        text = replace_once(name, text, "    if (!p) return 0;\n    p[0]=bytes; UNI_COUNT_UP(uni_live_allocations); UNI_MEMORY_CHARGE",
                            "    if (!p) { UNI_MEMORY_REFUND((bytes+15)&~15ULL); return 0; }\n"
                            "    p[0]=bytes; UNI_COUNT_UP(uni_live_allocations); UNI_MEMORY_CHARGE")
    return text


def concurrent_arena_runtime(text, memory_limit):
    """c_arena_runtime.h, with the memory limit already applied when memory_limit is set."""
    name = "c_arena_runtime.h"
    unused = "static __attribute__((unused)) "
    text = replace_once(name, text, "#define UNI_ARENA_GENERATION_MAX 0x7ffffffU\n",
                        "#ifdef __wasm__\n#define UNI_ARENA_GENERATION_MAX 0x7ffffffU\n#endif\n")
    text = wasm_only(name, text, "typedef struct { unsigned char *backing;", "/* Every arena token is live")
    text = wasm_only(name, text, unused + "uni_arena_slot *uni_arena_lookup(", "#ifndef UNI_REGION_ONLY\n#ifdef __wasm__\n",
                     (RUNTIME / "c_arena_slots_runtime.h").read_text())
    text = wasm_only(name, text, "#ifndef UNI_REGION_ONLY\n" + unused + "uni_u64 uni_arena_create(",
                     unused + "void *uni_arena_allocate(")
    text = replace_once(name, text, "    slot->backing=0; slot->budget=0; slot->used=0;\n",
                        "    slot->backing=0; slot->budget=0; slot->used=0;\n"
                        "#ifndef __wasm__\n    uni_arena_unclaim(slot);\n#endif\n")
    if memory_limit:
        text = replace_once(name, text, LIMIT_PLAIN, LIMIT_ATOMIC)
        text = replace_once(name, text, "    if (!block) return 0;\n",
                            "    if (!block) { UNI_MEMORY_REFUND(bytes); return 0; }\n")
    return text


def concurrent_arena_read_runtime(text):
    """c_arena_read_runtime.h: the count of the block that holds the input."""
    return replace_once("c_arena_read_runtime.h", text, "++uni_live_allocations;", "UNI_COUNT_UP(uni_live_allocations);")


def concurrent_provider_runtime(text):
    """c_provider_runtime.h, native only: atomic slot claims and counts, and one call marker per thread.

    A slot is claimed by a bit of slot_claims, so its phase and counts stay
    plain data of its owner."""
    name = "c_provider_runtime.h"
    text = replace_once(name, text, "    unsigned provider_active, foreign_active;\n} uni_provider_runtime;\n",
                        "    unsigned slot_claims;\n} uni_provider_runtime;\n"
                        "/* The calls this thread is inside. */\n"
                        "UNI_RUNTIME_STORAGE _Thread_local unsigned uni_provider_active UNI_RUNTIME_INIT(= 0);\n"
                        "UNI_RUNTIME_STORAGE _Thread_local unsigned uni_provider_foreign_active UNI_RUNTIME_INIT(= 0);\n"
                        "#define UNI_PROVIDER_UNCLAIM(runtime, slot) \\\n"
                        "    ((void)__atomic_fetch_and(&(runtime)->slot_claims, ~(1u << ((slot) - (runtime)->slots)), __ATOMIC_RELEASE))\n")
    text = replace_once(name, text, "    if (runtime->provider_active || runtime->foreign_active) uni_provider_trap();\n",
                        "    (void)runtime;\n    if (uni_provider_active || uni_provider_foreign_active) uni_provider_trap();\n")
    text = text.replace("runtime->provider_active", "uni_provider_active")
    # An arena token has more slot bits here than a provider token.
    text = replace_once(name, text, "    if (!token || token > UINT32_C(0x7fffffff) || !(token & 15) ||\n"
                                    "        (token & 15) > 8 || !(token >> 4)) uni_provider_trap();\n",
                        "    if (!token || token > UINT32_C(0x7fffffff) || ((authority & UNI_PROVIDER_AUTHORITY_TAG) &&\n"
                        "        (!(token & 15) || (token & 15) > 8 || !(token >> 4)))) uni_provider_trap();\n")
    text = replace_once(name, text, "        if (slot->phase != UNI_PROVIDER_FREE) continue;\n",
                        "        if (__atomic_fetch_or(&runtime->slot_claims, 1u << i, __ATOMIC_ACQUIRE) >> i & 1) continue;\n")
    text = replace_once(name, text, "{ uni_provider_clear(slot); return 0; }",
                        "{ uni_provider_clear(slot); UNI_PROVIDER_UNCLAIM(runtime, slot); return 0; }")
    text = replace_once(name, text, "    uni_provider_clear(slot);\n}\n",
                        "    uni_provider_clear(slot);\n    UNI_PROVIDER_UNCLAIM(runtime, slot);\n}\n")
    text = replace_once(name, text, "++runtime->live_allocations;", "UNI_COUNT_UP(runtime->live_allocations);")
    text = replace_once(name, text, "--runtime->live_allocations;", "UNI_COUNT_DOWN(runtime->live_allocations);")
    text = replace_once(name, text, "runtime->live_allocations == UINT64_MAX",
                        "UNI_COUNT_READ(runtime->live_allocations) == UINT64_MAX")
    return replace_once(name, text, "!runtime->live_allocations ||", "!UNI_COUNT_READ(runtime->live_allocations) ||")


def concurrent_provider_domains(text):
    """c_provider_domains.h: the foreign call depth is the marker of this thread."""
    return replace_once("c_provider_domains.h", text,
                        "#define uni_foreign_depth (uni_native_provider_runtime.foreign_active)\n",
                        "#define uni_foreign_depth uni_provider_foreign_active\n")
