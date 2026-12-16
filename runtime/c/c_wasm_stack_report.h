/* The trap_report export of a Clang Wasm module. backend.py inserts this into
   c_trap_report.h for a debug build, and alone, with UNI_WASM_STACK_REPORT_ONLY,
   for a release one: that module reports an exhausted stack and nothing else. */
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
#ifdef UNI_WASM_STACK_REPORT_ONLY
    return exhausted ? "error[R011]: Stack overflow\n" : 0;
#else
    const char *line = exhausted ? "error[R011]: Stack overflow\n" : uni_trap_line;
    uni_trap_line = 0;
    return line;
#endif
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
