/* A Clang --wasi module writes the line of an exhausted stack itself, for a host that
   does not ask trap_report. backend.py puts this at the end of module.c.
   -finstrument-function-entry-bare makes each function call this first, right after
   it took its frame and before it stores anything there. It needs no frame of its own,
   and leaves the stack pointer below zero for trap_report. */
__attribute__((used, noinline, no_instrument_function)) void crank_stack_line(void) {
    static const char line[] = "error[R011]: Stack overflow\n";
    uni_wasi_iovec io = { line, sizeof line - 1 }; uni_u32 done = 0;
    (void)uni_wasi_fd_write(2, &io, 1, &done);
}
__asm__(
    ".globaltype __stack_pointer, i32\n"
    ".functype crank_stack_line () -> ()\n"
    ".section .text.__cyg_profile_func_enter_bare,\"\",@\n"
    ".globl __cyg_profile_func_enter_bare\n"
    ".hidden __cyg_profile_func_enter_bare\n"
    ".type __cyg_profile_func_enter_bare,@function\n"
    "__cyg_profile_func_enter_bare:\n"
    ".functype __cyg_profile_func_enter_bare () -> ()\n"
    "global.get __stack_pointer\n"
    "i32.const 0\n"
    "i32.lt_s\n"
    "if\n"
    "i32.const " UNI_WASM_STACK_TEXT(UNI_WASM_STACK_BYTES) "\n"
    "global.set __stack_pointer\n"
    "call crank_stack_line\n"
    "i32.const -16\n"
    "global.set __stack_pointer\n"
    "unreachable\n"
    "end_if\n"
    "end_function\n");
