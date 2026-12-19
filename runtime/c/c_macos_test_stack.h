/* A native test runs alone in a child, on the thread that calls this hook.
   Keep the system headers out of the translation unit with the C imports. */
#define _DARWIN_C_SOURCE 1
#include <signal.h>
#include <stdint.h>
#include <sys/ucontext.h>
#include <unistd.h>

#if __has_feature(address_sanitizer)
/* AddressSanitizer manages its own alternate stack. */
void crank_watch_stack(void) {}
#else
static _Alignas(16) unsigned char handler_stack[SIGSTKSZ];
static uintptr_t stack_start;

static void stack_fault(int number, siginfo_t *info, void *context) {
    const ucontext_t *saved = context;
#ifdef __aarch64__
    uintptr_t sp = __darwin_arm_thread_state64_get_sp(saved->uc_mcontext->__ss);
#else
    uintptr_t sp = saved->uc_mcontext->__ss.__rsp;
#endif
    uintptr_t address = (uintptr_t)info->si_addr;
    /* Only the watched thread uses this alternate stack. As in the Linux
       watch, allow a store just below SP, including a frame's first push. */
    uintptr_t here = (uintptr_t)&saved;
    /* Darwin reserves codes from SI_USER upwards for non-fault signals. */
    if (here >= (uintptr_t)handler_stack && here < (uintptr_t)(handler_stack + sizeof handler_stack)
        && info->si_code >= 0 && info->si_code < SI_USER && address < stack_start && address + 4096 >= sp) {
        static const char message[] = "error[R011]: Stack overflow\n";
        write(STDERR_FILENO, message, sizeof message - 1);
        __builtin_trap();
    }
    /* SA_RESETHAND restored the default action. Keep the original signal
       even when there is no faulting instruction to retry. */
    raise(number);
}

void crank_watch_stack(void) {
    stack_t alternate = {.ss_sp = handler_stack, .ss_size = sizeof handler_stack};
    if (sigaltstack(&alternate, 0)) return;
    stack_start = (uintptr_t)__builtin_frame_address(0);
    struct sigaction action = {0};
    action.sa_sigaction = stack_fault;
    action.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_RESETHAND;
    sigemptyset(&action.sa_mask);
    sigaction(SIGSEGV, &action, 0);
    sigaction(SIGBUS, &action, 0);
}
#endif
