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
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>
#define UNI_BELOW_STACK 4096UL /* how far below its stack pointer a function may write */
/* The first frame of this thread, or 0 in a thread that is not watched. */
static _Thread_local unsigned long uni_stack_start;
static _Thread_local int uni_stack_stage;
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

static void uni_stack_fault(int number, siginfo_t *info, void *context) {
    static _Thread_local const char *place;
    const mcontext_t *machine = &((const ucontext_t *)context)->uc_mcontext;
#ifdef __x86_64__
    unsigned long stack = (unsigned long)machine->gregs[REG_RSP], frame = (unsigned long)machine->gregs[REG_RBP];
    unsigned long code = (unsigned long)machine->gregs[REG_RIP];
#else
    unsigned long stack = machine->sp, frame = machine->regs[29], code = machine->pc;
#endif
    unsigned long address = (unsigned long)info->si_addr;
    /* The handler itself may fault, on a damaged frame or stream: it then goes on with the next stage. */
    if (!uni_stack_stage) {
        if (info->si_code <= 0 || address >= uni_stack_start || address + UNI_BELOW_STACK < stack) {
            /* Any other fault takes the default action when the instruction runs
               again; a signal another process sent has no instruction to rerun. */
            signal(number, SIG_DFL);
            if (info->si_code <= 0) raise(number);
            return;
        }
        uni_stack_stage = 1;
        /* The fault may be in C code that a Crank function called. */
        const char *found = uni_stack_place_of(code);
        for (int depth = 0; !found && __start_crank_places && depth < 64; depth++) {
            if (frame < stack || frame + 16 > uni_stack_start || frame % 8) break;
            const unsigned long *link = (const unsigned long *)frame;
            found = uni_stack_place_of(link[1] - 1);
            if (link[0] <= frame) break;
            frame = link[0];
        }
        place = found;
    }
    if (uni_stack_stage == 1) {
        uni_stack_stage = 2;
        /* Another thread may hold the stream, and may wait for this one. */
        const struct timespec pause = {.tv_nsec = 1000000};
        int held = ftrylockfile(stdout);
        for (int tries = 0; held && tries < 100; tries++) { nanosleep(&pause, 0); held = ftrylockfile(stdout); }
        if (!held) fflush_unlocked(stdout);
    }
    if (uni_stack_stage == 2) {
        uni_stack_stage = 3;
        static const char message[] = "error[R011]: Stack overflow\n";
        char line[1000];
        size_t at = place ? strnlen(place, sizeof line - sizeof message - 2) : 0;
        if (at) { memcpy(line, place, at); line[at++] = ':'; line[at++] = ' '; }
        memcpy(line + at, message, sizeof message - 1);
        if (write(2, line, at + sizeof message - 1) < 0) { /* the trap still follows */ }
    }
    __builtin_trap();
}

static int uni_stack_handler_on(void *memory, size_t size) {
    stack_t other = {.ss_sp = memory, .ss_size = size};
    if (sigaltstack(&other, 0)) return 0;
    uni_stack_start = (unsigned long)__builtin_frame_address(0);
    return 1;
}

/* Watch the calling thread and install the handler. One that is there already belongs
   to a C library of the program, and stays unless replace is set. */
__attribute__((visibility("hidden"))) void uni_watch_stack(int replace) {
    static unsigned char handler_stack[65536];
    struct sigaction action = {0}, before;
    if (!replace && (sigaction(SIGSEGV, 0, &before) || (before.sa_flags & SA_SIGINFO) || before.sa_handler != SIG_DFL)) return;
    action.sa_sigaction = uni_stack_fault;
    action.sa_flags = SA_SIGINFO | SA_ONSTACK | SA_NODEFER;
    sigemptyset(&action.sa_mask);
    if (uni_stack_handler_on(handler_stack, sizeof handler_stack)) uni_stack_watched = !sigaction(SIGSEGV, &action, 0);
}

/* A worker of the pool, which lends the memory for as long as it lives. */
__attribute__((visibility("hidden"))) void uni_watch_worker(void *memory, unsigned long size) {
    if (uni_stack_watched) uni_stack_handler_on(memory, size);
}
#else
__attribute__((visibility("hidden"))) void uni_watch_stack(int replace) { (void)replace; }
__attribute__((visibility("hidden"))) void uni_watch_worker(void *memory, unsigned long size) { (void)memory; (void)size; }
#endif
