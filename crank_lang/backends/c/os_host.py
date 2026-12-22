"""Host data intrinsics os.args and os.env for the C emitters (native and Clang Wasm).

The runtime below is appended to the emitted C only when a program calls them, so
other programs keep byte-identical artifacts. Both host queries share one shape:
return the full payload length (negative on failure) and copy at most capacity bytes,
so the guest sizes one exact allocation and fills it with a second call.
os.args yields every argument after the program name, each followed by a NUL byte.
"""

OS_HOST_SYMBOLS = ("uni_os_args(", "uni_os_env(")

OS_HOST_IMPORTS = """#ifdef __wasm__
__attribute__((import_module("env"), import_name("args")))
extern int uni_host_args(uni_u8 *, uni_u32);
__attribute__((import_module("env"), import_name("env")))
extern int uni_host_env(const uni_u8 *, uni_u32, uni_u8 *, uni_u32);
#else
"""

OS_HOST_C = OS_HOST_IMPORTS + """UNI_RUNTIME_STORAGE int uni_os_argc UNI_RUNTIME_INIT(= 0);
#if defined(_WIN32) && defined(_MSC_VER)
/* The narrow CRT arguments and environment use the active ANSI code page.
   Match names and collect values as UTF-8 directly from wmain's UTF-16. */
UNI_RUNTIME_STORAGE unsigned short **uni_os_argv UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE unsigned short **uni_os_envp UNI_RUNTIME_INIT(= 0);
static int uni_os_wide(const unsigned short *text, const uni_u8 *key, uni_u32 count,
                       uni_u8 *out, uni_u32 capacity, uni_u64 *total) {
    for (; *text; ++text) {
        if (key && *text == '=') {
            if (!count || *total != count) return -1;
            *total = 0;
            key = 0;
            continue;
        }
        uni_u32 c = *text;
        if (c >= 0xd800 && c <= 0xdfff) {
            if (c >= 0xdc00 || text[1] < 0xdc00 || text[1] > 0xdfff) return key ? -1 : -2;
            c = 0x10000 + ((c - 0xd800) << 10) + (*++text - 0xdc00);
        }
        unsigned n = c < 0x80 ? 1 : c < 0x800 ? 2 : c < 0x10000 ? 3 : 4;
        uni_u8 bytes[4];
        for (unsigned j = n - 1; j; --j) {
            bytes[j] = (uni_u8)(0x80 | (c & 63));
            c >>= 6;
        }
        bytes[0] = (uni_u8)(c | (n == 1 ? 0 : n == 2 ? 0xc0 : n == 3 ? 0xe0 : 0xf0));
        for (unsigned j = 0; j < n; ++j) {
            if (key) {
                if (*total >= count || key[*total] != bytes[j]) return -1;
            } else if (*total < capacity) out[*total] = bytes[j];
            ++*total;
        }
    }
    return key ? -1 : 0;
}
static int uni_host_args(uni_u8 *out, uni_u32 capacity) {
    uni_u64 total = 0;
    for (int i = 1; i < uni_os_argc; ++i) {
        if (uni_os_wide(uni_os_argv[i], 0, 0, out, capacity, &total)) return -2;
        if (total < capacity) out[total] = 0;
        ++total;
    }
    return total > 0x7fffffffULL ? -2 : (int)total;
}
static int uni_host_env(const uni_u8 *name, uni_u32 count, uni_u8 *out, uni_u32 capacity) {
    for (unsigned short **entry = uni_os_envp; entry && *entry; ++entry) {
        uni_u64 total = 0;
        int status = uni_os_wide(*entry, name, count, out, capacity, &total);
        if (status == -1) continue;
        return status || total > 0x7fffffffULL ? -2 : (int)total;
    }
    return -1;
}
#else
UNI_RUNTIME_STORAGE char **uni_os_argv UNI_RUNTIME_INIT(= 0);
#ifndef UNI_MSVC
extern char **environ;
#elif !defined(environ) /* stdlib.h has it, as a macro unless the old names are off */
#define environ _environ
#endif
static int uni_host_args(uni_u8 *out, uni_u32 capacity) {
    uni_u64 total = 0;
    for (int i = 1; i < uni_os_argc; ++i) {
        const char *arg = uni_os_argv[i];
        do { if (total < capacity) out[total] = (uni_u8)*arg; ++total; } while (*arg++);
    }
    return total > 0x7fffffffULL ? -2 : (int)total;
}
static int uni_host_env(const uni_u8 *name, uni_u32 count, uni_u8 *out, uni_u32 capacity) {
    for (char **entry = environ; entry && *entry; ++entry) {
        const char *text = *entry; uni_u32 i = 0;
        while (i < count && text[i] && text[i] != '=' && (uni_u8)text[i] == name[i]) ++i;
        if (i != count || text[i] != '=') continue;
        const char *value = text + count + 1; uni_u64 length = 0;
        while (value[length]) { if (length < capacity) out[length] = (uni_u8)value[length]; ++length; }
        return length > 0x7fffffffULL ? -2 : (int)length;
    }
    return -1;
}
#endif
#endif
/* A host answer that changes between sizing and filling is asked again, at most
   three times, as in the Direct Wasm collect helper. */
static uni_str uni_os_collect(uni_u64 authority, const uni_u8 *name, uni_u32 count, uni_u8 **out, uni_u64 *length) {
    *out = 0; *length = 0;
    for (int attempt = 0; attempt < 3; attempt++) {
        int total = name ? uni_host_env(name, count, 0, 0) : uni_host_args(0, 0);
        if (total == -1) return (uni_str){"environment variable not set", 28};
        if (total < 0) return (uni_str){"host query failed", 17};
        if (!total) return (uni_str){0};
        if ((uni_u64)total > UNI_ALLOCATION_LIMIT) return (uni_str){"allocation failed", 17};
        uni_u8 *data = uni_allocate_from(authority, (uni_u64)total);
        if (!data) return (uni_str){"allocation failed", 17};
        int filled = name ? uni_host_env(name, count, data, (uni_u32)total) : uni_host_args(data, (uni_u32)total);
        if (filled == total) { *out = data; *length = (uni_u64)total; return (uni_str){0}; }
        uni_release(data);
    }
    return (uni_str){"host query failed", 17};
}
static uni_str uni_os_args(uni_u64 authority, uni_u8 **out, uni_u64 *length) {
    return uni_os_collect(authority, 0, 0, out, length);
}
static uni_str uni_os_env(uni_u64 authority, const uni_u8 *name, uni_u32 count, uni_u8 **out, uni_u64 *length) {
    static const uni_u8 empty = 0;
    if (!name) name = &empty;
    return uni_os_collect(authority, name, count, out, length);
}
"""

# WASI preview 1: the same two queries over args_get / environ_get.
OS_HOST_WASI = """#ifdef __wasm__
__attribute__((import_module("wasi_snapshot_preview1"), import_name("args_sizes_get")))
extern int uni_wasi_args_sizes_get(uni_u32 *, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("args_get")))
extern int uni_wasi_args_get(uni_u8 **, uni_u8 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("environ_sizes_get")))
extern int uni_wasi_environ_sizes_get(uni_u32 *, uni_u32 *);
__attribute__((import_module("wasi_snapshot_preview1"), import_name("environ_get")))
extern int uni_wasi_environ_get(uni_u8 **, uni_u8 *);
static int uni_wasi_strings(int environment, uni_u8 ***items, uni_u32 *count) {
    uni_u32 size = 0; *items = 0; *count = 0;
    if ((environment ? uni_wasi_environ_sizes_get : uni_wasi_args_sizes_get)(count, &size)) return -2;
    uni_u8 *block = uni_allocate((uni_u64)*count * sizeof(uni_u8 *) + size + 1);
    if (!block) return -2;
    *items = (uni_u8 **)block;
    if ((environment ? uni_wasi_environ_get : uni_wasi_args_get)(*items, block + *count * sizeof(uni_u8 *))) {
        uni_release(block); *items = 0; return -2;
    }
    return 0;
}
static int uni_host_args(uni_u8 *out, uni_u32 capacity) {
    uni_u8 **items; uni_u32 count; uni_u64 total = 0;
    if (uni_wasi_strings(0, &items, &count)) return -2;
    for (uni_u32 i = 1; i < count; ++i) {
        const uni_u8 *arg = items[i];
        do { if (total < capacity) out[total] = *arg; ++total; } while (*arg++);
    }
    uni_release(items);
    return total > 0x7fffffffULL ? -2 : (int)total;
}
static int uni_host_env(const uni_u8 *name, uni_u32 count, uni_u8 *out, uni_u32 capacity) {
    uni_u8 **items; uni_u32 entries; int found = -1;
    if (uni_wasi_strings(1, &items, &entries)) return -2;
    for (uni_u32 e = 0; e < entries && found == -1; ++e) {
        const uni_u8 *text = items[e]; uni_u32 i = 0;
        while (i < count && text[i] && text[i] != '=' && text[i] == name[i]) ++i;
        if (i != count || text[i] != '=') continue;
        const uni_u8 *value = text + count + 1; uni_u64 length = 0;
        while (value[length]) { if (length < capacity) out[length] = value[length]; ++length; }
        found = length > 0x7fffffffULL ? -2 : (int)length;
    }
    uni_release(items);
    return found;
}
#else
"""


def uses_os_host(bodies):
    return any(symbol in body for body in bodies for symbol in OS_HOST_SYMBOLS)


def wasi_os_c_source(source):
    """Serve os.args / os.env from WASI when the program uses them."""
    if OS_HOST_IMPORTS not in source:
        return source
    if source.count(OS_HOST_IMPORTS) != 1:
        raise AssertionError("os host import block not found once")
    return source.replace(OS_HOST_IMPORTS, OS_HOST_WASI)
