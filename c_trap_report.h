/* Debug builds only: a failed check names its trap code and Crank source line
   before the abort. backend.py inserts this after uni_trap; release builds
   never contain it. Clang Wasm shares the C text but drops the sites. */
#ifdef __wasm__
#define UNI_AT(site)
#define UNI_SITE_PARAMETER
#define uni_trap_at(code, message, site) uni_trap()
#define uni_trap_index(index, length, site) uni_trap()
#else
#define UNI_AT(site) , site
#define UNI_SITE_PARAMETER , const char *uni_site
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_at(const char *code, const char *message, const char *site) {
    fflush(stdout);
    fprintf(stderr, "%s: error[%s]: %s\n", site, code, message);
    fflush(stderr);
    __builtin_trap();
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
