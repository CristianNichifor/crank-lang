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
    "i32.const 65536\n"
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
/* AddressSanitizer has its own signal stack and unmaps the one it finds at exit. */
#ifdef __SANITIZE_ADDRESS__
#undef UNI_WATCH_STACK
#elif defined(__has_feature)
#if __has_feature(address_sanitizer)
#undef UNI_WATCH_STACK
#endif
#endif
#ifdef UNI_WATCH_STACK
/* Stack overflow of the main thread is trap R011. The kernel's guard below the
   stack faults; a handler on its own stack tells that fault from any other by
   its address, so generated functions carry no check. */
#include <pthread.h>
#include <signal.h>
#include <unistd.h>
#define UNI_STACK_REACH (64UL * 1024UL * 1024UL) /* one frame may step this far past the guard */
UNI_RUNTIME_STORAGE unsigned long uni_stack_low UNI_RUNTIME_INIT(= 0);
static __attribute__((unused)) void uni_stack_fault(int signal_number, siginfo_t *info, void *context) {
    (void)context;
    unsigned long address = (unsigned long)info->si_addr;
    unsigned long page = (unsigned long)sysconf(_SC_PAGESIZE);
    if (info->si_code > 0 && address < uni_stack_low + page && address + UNI_STACK_REACH >= uni_stack_low) {
        static const char message[] = "error[R011]: Stack overflow\n";
        fflush(stdout);
        if (write(2, message, sizeof message - 1) < 0) { /* the trap still follows */ }
        __builtin_trap();
    }
    /* Any other fault takes the default action when the instruction runs
       again; a signal another process sent has no instruction to rerun. */
    signal(signal_number, SIG_DFL);
    if (info->si_code <= 0) raise(signal_number);
}
static __attribute__((unused)) void uni_watch_stack(void) {
    static unsigned char handler_stack[65536];
    pthread_attr_t attributes;
    void *low; size_t size;
    if (pthread_getattr_np(pthread_self(), &attributes)) return;
    int unknown = pthread_attr_getstack(&attributes, &low, &size);
    pthread_attr_destroy(&attributes);
    if (unknown) return;
    uni_stack_low = (unsigned long)low;
    stack_t alternate = {.ss_sp = handler_stack, .ss_size = sizeof handler_stack};
    struct sigaction action = {0};
    action.sa_sigaction = uni_stack_fault;
    action.sa_flags = SA_SIGINFO | SA_ONSTACK;
    sigemptyset(&action.sa_mask);
    if (!sigaltstack(&alternate, 0)) sigaction(SIGSEGV, &action, 0);
}
#else
static __attribute__((unused)) void uni_watch_stack(void) {}
#endif
#endif
