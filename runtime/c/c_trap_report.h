/* Debug builds, and libraries with C exports: a failed check names its trap code
   and Crank source line before the abort. backend.py inserts this after
   uni_trap; a release executable never contains it. */
#define UNI_AT(site) , site
#define UNI_SITE_PARAMETER , const char *uni_site
#if defined(__wasm__) && defined(UNI_RELEASE_REPORTS)
#define uni_trap_at(code, message, site) __builtin_trap()
#define uni_trap_index(index, length, site) __builtin_trap()
#elif defined(__wasm__)
/* A module has no stderr: it leaves the line in memory, and the host asks for
   it after the trap (HOST-ABI.md, "Trap reports"). */
static char uni_trap_text[1000];
static const char *uni_trap_line = 0;
static uni_u32 uni_trap_put(uni_u32 at, const char *text) {
    while (*text && at < sizeof uni_trap_text - 1) uni_trap_text[at++] = *text++;
    return at;
}
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_at(const char *code, const char *message, const char *site) {
    uni_u32 at = uni_trap_put(uni_trap_put(0, site), ": error[");
    at = uni_trap_put(uni_trap_put(at, code), "]: ");
    at = uni_trap_put(uni_trap_put(at, message), "\n");
    uni_trap_text[at] = 0;
    uni_trap_line = uni_trap_text;
#ifdef UNI_TRAP_WASI
    uni_wasi_iovec io = { uni_trap_text, at }; uni_u32 done = 0;
    (void)uni_wasi_fd_write(2, &io, 1, &done);
#endif
    __builtin_trap();
}
#define uni_trap_index(index, length, site) uni_trap_at("R004", "Index is outside its bounds", site)
/* The stack size of the link (-z stack-size); backend.py passes the same number. */
#ifndef UNI_WASM_STACK_BYTES
#define UNI_WASM_STACK_BYTES 1048576
#endif
#define UNI_WASM_STACK_TEXT_(bytes) #bytes
#define UNI_WASM_STACK_TEXT(bytes) UNI_WASM_STACK_TEXT_(bytes)
/* The address of the line, once. The C stack is at the bottom of memory, so a
   frame that does not fit faults with the stack pointer below zero. The export
   must look at it before any C code, which would need a frame itself. */
__attribute__((used)) const char *crank_trap_line(int exhausted) {
    const char *line = exhausted ? "error[R011]: Stack overflow\n" : uni_trap_line;
    uni_trap_line = 0;
    return line;
}
__asm__(
    ".globaltype __stack_pointer, i32\n"
    ".functype crank_trap_line (i32) -> (i32)\n"
    ".section .text.crank_trap_report,\"\",@\n"
    ".globl crank_trap_report\n"
    ".type crank_trap_report,@function\n"
    ".export_name crank_trap_report, trap_report\n"
    "crank_trap_report:\n"
    ".functype crank_trap_report () -> (i32)\n"
    ".local i32\n"
    "global.get __stack_pointer\n"
    "i32.const 0\n"
    "i32.lt_s\n"
    "local.tee 0\n"
    "if\n"
    "i32.const " UNI_WASM_STACK_TEXT(UNI_WASM_STACK_BYTES) "\n"
    "global.set __stack_pointer\n"
    "end_if\n"
    "local.get 0\n"
    "call crank_trap_line\n"
    "end_function\n");
#else
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_at(const char *code, const char *message, const char *site) {
#if UNI_THREADS
    uni_trap_turn();
#endif
#ifdef UNI_TRAP_HOOK
    char report[1000];
    snprintf(report, sizeof report, "%s: error[%s]: %s", site, code, message);
    uni_trap_end(report);
#else
    fflush(stdout);
    fprintf(stderr, "%s: error[%s]: %s\n", site, code, message);
    fflush(stderr);
    __builtin_trap();
#endif
}
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_index(uni_i64 index, uni_u64 length, const char *site) {
    char message[80];
    snprintf(message, sizeof message, "Index %lld is outside 0..%lld", (long long)index, (long long)length - 1);
    uni_trap_at("R004", message, site);
}
#endif
