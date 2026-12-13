/* A native library with C exports: the host may take the report of a trap.
   backend.py inserts this before uni_trap. Several threads may trap at once, and
   each calls the hook itself: one that waited for another could wait for a lock
   which its own host code holds. The first that returns ends the process, so at
   least one report is whole. A trap inside the hook goes to stderr. */
typedef void (*uni_trap_hook_type)(const char *report);
UNI_RUNTIME_STORAGE uni_trap_hook_type uni_trap_hook UNI_RUNTIME_INIT(= 0);
UNI_RUNTIME_STORAGE _Thread_local int uni_trapping UNI_RUNTIME_INIT(= 0);
static __attribute__((unused, noinline, cold, noreturn)) void uni_trap_end(const char *report) {
    uni_trap_hook_type hook = __atomic_load_n(&uni_trap_hook, __ATOMIC_ACQUIRE);
    fflush(stdout);
    if (hook && !uni_trapping) {
        uni_trapping = 1;
        hook(report);
    } else {
        fprintf(stderr, "%s\n", report);
        fflush(stderr);
    }
    __builtin_trap();
}
