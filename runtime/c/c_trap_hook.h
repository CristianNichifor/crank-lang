/* A native library with C exports: the host may take the report of a trap.
   backend.py inserts this before uni_trap. Several threads may trap at once, and
   each calls the hook itself: one that waited for another could wait for a lock
   which its own host code holds. The first that returns ends the process, so at
   least one report is whole. A trap inside the hook goes to stderr.
   The report takes no lock of stdio, which another thread of the host may hold
   for ever, and stdout is not flushed: it is the host's, as with abort() in C, and
   a full pipe would keep the process from ending. */
typedef void (*uni_trap_hook_type)(const char *report);
UNI_RUNTIME_STORAGE uni_trap_hook_type uni_trap_hook UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE _Thread_local int uni_trapping UNI_RUNTIME_INIT(= 0);
/* The POSIX headers declare names a C import may declare itself, so this has
   a name of its own for the symbol. */
#define UNI_TRAP_TEXT_OF(prefix) #prefix
#define UNI_TRAP_TEXT(prefix) UNI_TRAP_TEXT_OF(prefix)
#ifdef UNI_MSVC
#include <io.h>
#define uni_trap_write(file, data, size) _write(file, data, (unsigned)(size))
#else
extern long uni_trap_write(int file, const void *data, size_t size) __asm__(UNI_TRAP_TEXT(__USER_LABEL_PREFIX__) "write");
#endif
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_end(const char *report) {
    uni_trap_hook_type hook = __atomic_load_n(&uni_trap_hook, __ATOMIC_ACQUIRE);
    if (hook && !uni_trapping) {
        uni_trapping = 1;
        hook(report);
    } else {
        char line[1001];
        int size = snprintf(line, sizeof line, "%s\n", report);
        if (uni_trap_write(2, line, (size_t)size) < 0) { /* the trap still follows */ }
    }
    __builtin_trap();
}
