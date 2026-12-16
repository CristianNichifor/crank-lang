/* Stack overflow is trap R011 on Linux, in debug and release executables.

   The guard below a stack faults, and a handler on a stack of its own tells that
   fault from any other, so generated functions carry no check. backend.py compiles
   this as a unit of its own: the POSIX headers declare names that a C import may
   declare itself. C for another build system has it at the top of module.c.

   A fault is an overflow when its address lies between the stack pointer and the
   first frame. The stack is mapped there, unless it could not grow any more. So
   the watch needs neither the bounds of the stack nor the size of a frame. */
#define UNI_STACK_WATCH_UNIT 1 /* c_runtime.h calls it directly, not through weak names */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#define UNI_STACK_WATCH 1
#if !defined(__linux__) || !(defined(__x86_64__) || defined(__aarch64__))
#undef UNI_STACK_WATCH
#elif defined(__SANITIZE_ADDRESS__)
/* AddressSanitizer has its own signal stack and unmaps the one it finds at exit. */
#undef UNI_STACK_WATCH
#elif defined(__has_feature)
#if __has_feature(address_sanitizer)
#undef UNI_STACK_WATCH
#endif
#endif
#ifdef UNI_STACK_WATCH
#include <signal.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <stdio.h>
#include <ucontext.h>
#include <unistd.h>
#define UNI_BELOW_STACK 4096UL /* how far below its stack pointer a function may write */
/* At the base of each watched thread's handler stack: no thread-local storage, whose
   set-up would cost every program at start. */
struct uni_stack_thread { unsigned long mark, start; int stage; const char *place; };
#define UNI_STACK_MARK 0x5354434b57415443UL
#define UNI_STACK_HEADER 64UL /* keeps the handler stack aligned */
static int uni_stack_watched;
/* Debug builds: the functions of the program, all in one section, and where each is declared. */
struct uni_stack_place { void (*function)(void); const char *place; };
extern __attribute__((weak, visibility("hidden"))) const struct uni_stack_place __start_crank_places[], __stop_crank_places[];
extern __attribute__((weak, visibility("hidden"))) const char __start_crank_text[], __stop_crank_text[];

static const char *uni_stack_place_of(unsigned long code) {
    const struct uni_stack_place *found = 0;
    if (code < (unsigned long)__start_crank_text || code >= (unsigned long)__stop_crank_text) return 0;
    for (const struct uni_stack_place *each = __start_crank_places; each < __stop_crank_places; each++)
        if ((unsigned long)each->function <= code && (!found || (unsigned long)each->function > (unsigned long)found->function)) found = each;
    return found ? found->place : 0;
}

static long uni_stack_call(long number, long first, long second, long third, long fourth);
/* A return address a frame saved. With return-address signing (-mbranch-protection) an
   AArch64 frame holds it with an authentication code in the high bits; XPACLRI removes
   the code, and is a hint, so a processor without pointer authentication skips it. */
static inline __attribute__((always_inline)) unsigned long uni_stack_return(unsigned long saved) {
#ifdef __aarch64__
    register unsigned long link __asm__("x30") = saved;
    __asm__("hint #7" : "+r"(link)); /* xpaclri */
    return link;
#else
    return saved;
#endif
}
/* The kernel's struct sigaction, which differs from libc's in the size of the mask. */
struct uni_stack_action { void (*handler)(int, siginfo_t *, void *); unsigned long flags; void (*restorer)(void); unsigned long mask; };

static void uni_stack_fault(int number, siginfo_t *info, void *context) {
    /* The handler stack of this thread, unless the thread is not watched or a C library set its own. */
    stack_t current;
    struct uni_stack_thread *thread = 0;
    if (!uni_stack_call(SYS_sigaltstack, 0, (long)&current, 0, 0) && !(current.ss_flags & SS_DISABLE)) {
        thread = (struct uni_stack_thread *)((unsigned char *)current.ss_sp - UNI_STACK_HEADER);
        if (thread->mark != UNI_STACK_MARK) thread = 0;
    }
    const mcontext_t *machine = &((const ucontext_t *)context)->uc_mcontext;
#ifdef __x86_64__
    unsigned long stack = (unsigned long)machine->gregs[REG_RSP], frame = (unsigned long)machine->gregs[REG_RBP];
    unsigned long code = (unsigned long)machine->gregs[REG_RIP];
#else
    unsigned long stack = machine->sp, frame = machine->regs[29], code = machine->pc;
#endif
    unsigned long address = (unsigned long)info->si_addr;
    /* The handler itself may fault, on a damaged frame or stream: it then goes on with the next stage. */
    if (!thread || !thread->stage) {
        if (!thread || info->si_code <= 0 || address >= thread->start || address + UNI_BELOW_STACK < stack) {
            /* Any other fault takes the default action when the instruction runs
               again; a signal another process sent has no instruction to rerun. */
            struct uni_stack_action plain = {0};
            uni_stack_call(SYS_rt_sigaction, number, (long)&plain, 0, sizeof plain.mask);
            if (info->si_code <= 0)
                uni_stack_call(SYS_tgkill, uni_stack_call(SYS_getpid, 0, 0, 0, 0), uni_stack_call(SYS_gettid, 0, 0, 0, 0), number, 0);
            return;
        }
        thread->stage = 1;
        /* The fault may be in C code that a Crank function called. */
        const char *found = uni_stack_place_of(code);
        for (int depth = 0; !found && __start_crank_places && depth < 64; depth++) {
            if (frame < stack || frame + 16 > thread->start || frame % 8) break;
            const unsigned long *link = (const unsigned long *)frame;
            found = uni_stack_place_of(uni_stack_return(link[1]) - 1);
            if (link[0] <= frame) break;
            frame = link[0];
        }
        thread->place = found;
    }
    if (thread->stage == 1) {
        thread->stage = 2;
        /* As uni_trap does. All streams, since naming stdout binds that symbol at start
           in a program that prints nothing. */
        fflush(0);
    }
    if (thread->stage == 2) {
        thread->stage = 3;
        static const char message[] = "error[R011]: Stack overflow\n";
        size_t at = 0;
        while (thread->place && at < 1000 && thread->place[at]) at++;
        struct iovec parts[3] = {{(void *)thread->place, at}, {(void *)": ", at ? 2 : 0},
                                 {(void *)message, sizeof message - 1}};
        uni_stack_call(SYS_writev, 2, (long)parts, 3, 0); /* the trap follows whatever it returns */
    }
    __builtin_trap();
}

/* The watch makes its system calls itself. Each libc function the unit names costs
   every program a relocation at start, even if never called, and a call looks the
   symbol up first, about a thousand instructions. memcpy would also add a libc
   version to check, and stdout a symbol bound at start. */
static long uni_stack_call(long number, long first, long second, long third, long fourth) {
#ifdef __x86_64__
    long result;
    register long r10 __asm__("r10") = fourth;
    __asm__ volatile("syscall" : "=a"(result) : "a"(number), "D"(first), "S"(second), "d"(third), "r"(r10)
                     : "rcx", "r11", "memory");
    return result;
#else
    register long x8 __asm__("x8") = number, x0 __asm__("x0") = first, x1 __asm__("x1") = second;
    register long x2 __asm__("x2") = third, x3 __asm__("x3") = fourth;
    __asm__ volatile("svc 0" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2), "r"(x3) : "memory");
    return x0;
#endif
}
#ifdef __x86_64__
/* The kernel returns from a handler through this; libc's sigaction supplies its own. The
   bytes are the ones debuggers recognize as a signal frame. */
__asm__(".text\n.globl uni_stack_restore\n.hidden uni_stack_restore\n.type uni_stack_restore,@function\n"
        ".p2align 4\nuni_stack_restore:\n\tmovq $15, %rax\n\tsyscall\n.size uni_stack_restore,.-uni_stack_restore\n");
extern __attribute__((visibility("hidden"))) void uni_stack_restore(void);
#define UNI_STACK_RESTORER 0x04000000UL
#else
#define uni_stack_restore 0
#define UNI_STACK_RESTORER 0UL
#endif

static int uni_stack_handler_on(void *memory, size_t size) {
    struct uni_stack_thread *thread = memory;
    *thread = (struct uni_stack_thread){UNI_STACK_MARK, (unsigned long)__builtin_frame_address(0), 0, 0};
    stack_t other = {.ss_sp = (unsigned char *)memory + UNI_STACK_HEADER, .ss_size = size - UNI_STACK_HEADER};
    return !uni_stack_call(SYS_sigaltstack, (long)&other, 0, 0, 0);
}

/* Watch the calling thread and install the handler. One that is there already belongs
   to a C library of the program, and stays unless replace is set. */
__attribute__((visibility("hidden"))) void uni_watch_stack(int replace) {
    static _Alignas(16) unsigned char handler_stack[65536];
    struct uni_stack_action before = {0}, action = {
        uni_stack_fault, SA_SIGINFO | SA_ONSTACK | SA_NODEFER | UNI_STACK_RESTORER, uni_stack_restore, 0};
    if (!replace && (uni_stack_call(SYS_rt_sigaction, SIGSEGV, 0, (long)&before, sizeof before.mask)
                     || (before.flags & SA_SIGINFO) || before.handler)) return;
    if (uni_stack_handler_on(handler_stack, sizeof handler_stack))
        uni_stack_watched = !uni_stack_call(SYS_rt_sigaction, SIGSEGV, (long)&action, 0, sizeof action.mask);
}

/* A worker of the pool, which lends the memory for as long as it lives. */
__attribute__((visibility("hidden"))) void uni_watch_worker(void *memory, unsigned long size) {
    if (uni_stack_watched) uni_stack_handler_on(memory, size);
}
#elif defined(_MSC_VER) && !defined(__clang__)
/* Ahead of c_runtime.h, which is where MSVC learns the attribute spelling. */
void uni_watch_stack(int replace) { (void)replace; }
void uni_watch_worker(void *memory, unsigned long size) { (void)memory; (void)size; }
#else
__attribute__((visibility("hidden"))) void uni_watch_stack(int replace) { (void)replace; }
__attribute__((visibility("hidden"))) void uni_watch_worker(void *memory, unsigned long size) { (void)memory; (void)size; }
#endif
