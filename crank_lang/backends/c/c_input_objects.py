"""What an object or archive of a library's c-inputs.toml may hold (SPEC.md, "C inputs of a library").

The lists name what is allowed: a section that a linker or loader reads in a special way, and that is not
here, is refused. Nothing asks the host, so crank lock checks the files of every target."""
from pathlib import Path
import re

from crank_lang.backends.c.libc_names import NAMES
from crank_lang.backends.c.native_build import _validate_native_archive, _validate_native_elf, elf_contents, elf_defined

# Every program links these from libc_nonshared.a, so libc.so does not export them.
LIBC = NAMES | {"atexit", "at_quick_exit", "pthread_atfork"}
_KINDS = {"x86_64-linux": (2, 62), "aarch64-linux": (2, 183)}
_GNU_STACK = ".note.GNU-stack"
_WRITE, _ALLOC, _EXEC = 1, 2, 4
_LOADED = re.compile(r"\.(text|rodata|data|bss|tdata|tbss|lrodata|ldata|lbss|init_array|fini_array|gcc_except_table)(\..+)?"
                     r"|\.eh_frame|\.note\.gnu\.property|\.stapsdt\.base|[A-Za-z_][A-Za-z0-9_]*", re.DOTALL)
_DEBUG = ("abbrev addr aranges frame info line line_str loc loclists macinfo macro names pubnames pubtypes ranges rnglists str str_offsets "
          "types cu_index tu_index gnu_pubnames gnu_pubtypes").split()
_KEPT = re.compile(r"|\.(comment|group|symtab|symtab_shndx|strtab|shstrtab|llvm_addrsig|llvm\.call-graph-profile|GCC\.command\.line|ARM\.attributes)"
                   r"|\.note\.GNU-stack|\.note\.stapsdt|\.z?debug_(" + "|".join(_DEBUG) + r")")
_LLVM_ADDRSIG, _LLVM_CALL_GRAPH, _UNWIND, _ATTRIBUTES = 0x6fff4c03, 0x6fff4c09, 0x70000001, 0x70000003
_NULL, _BITS, _SYMBOLS, _STRINGS, _RELA, _NOTE, _EMPTY, _REL, _INIT, _FINI, _GROUP, _INDEXES = 0, 1, 2, 3, 4, 7, 8, 9, 14, 15, 17, 18
_TYPES = frozenset((_NULL, _BITS, _SYMBOLS, _STRINGS, _RELA, _NOTE, _EMPTY, _REL, _INIT, _FINI, _GROUP, _INDEXES,
                    _LLVM_ADDRSIG, _LLVM_CALL_GRAPH, _UNWIND, _ATTRIBUTES))
# The start of the program, its stack check, and what only a linker defines.
_RESERVED = re.compile(r"main|_start|_init|_fini|__libc_start.*|__libc_csu_.*|__stack_chk_.*|__data_start|__dso_handle|__TMC_END__"
                       r"|_DYNAMIC|_GLOBAL_OFFSET_TABLE_|_PROCEDURE_LINKAGE_TABLE_|_TLS_MODULE_BASE_|__ehdr_start|__executable_start|__GNU_EH_FRAME_HDR"
                       r"|_end|_edata|_etext|__bss_start(__)?|__(preinit|init|fini)_array_(start|end)|__rela?_iplt_(start|end)|__(start|stop)_.*"
                       r"|(uni_|UNI_|u_function_|crank_).*", re.DOTALL)


def _check(data, kind, place):
    _validate_native_elf(data, kind, place)
    # Another row size is legal in ELF, but the linkers differ in how they read it.
    if data[58:60] != b"\x40\x00": raise ValueError(f"Foreign member has section rows of an unusual size: {place}")
    sections, symbols = elf_contents(data)
    for name, form, flags in sections:
        shown = ascii(name)[1:-1][:80]
        if form in (_RELA, _REL):  # it belongs to another section, which has a row of its own
            allowed = not flags & _ALLOC and re.match(r"\.rela?[._A-Za-z]", name)
        else: allowed = form in _TYPES and (_LOADED if flags & _ALLOC else _KEPT).fullmatch(name)
        if not allowed:
            # A named section that is not loaded does nothing, except for the tools that know its name.
            if form == _BITS and not flags & _ALLOC and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name): continue
            hint = "; compile it without -flto" if ".lto" in name or "llvm" in name else ""
            raise ValueError(f"Foreign member has a section that a library may not bring: {shown} in {place}{hint}")
        if flags & _ALLOC and flags & _WRITE and flags & _EXEC:
            raise ValueError(f"Foreign member has memory that is writable and executable: {shown} in {place}")
        if name == _GNU_STACK and flags & _EXEC: raise ValueError(f"Foreign member asks for an executable stack: {place}")
    if sum(form == _SYMBOLS for _, form, _ in sections) > 1: raise ValueError(f"Foreign member has two symbol tables: {place}")
    for name, binding, _, section in symbols:
        if not binding or not section or not name: continue
        # crank lock prints these names to somebody who decides on them: only what C, C++ and Rust compilers write.
        if not re.fullmatch(r"[A-Za-z0-9_.$]+", name): raise ValueError(f"Foreign member defines a symbol with a version or an unusual name: {ascii(name)[:80]} in {place}")
        if _RESERVED.fullmatch(name):
            raise ValueError(f"Foreign member defines {ascii(name)[1:-1][:80]}, which belongs to the start of the program, the Crank runtime or the linker: {place}")


def defined_names(data, path, target):
    """Check the object or archive of a [[file]] for its target; the global names it defines."""
    kind = _KINDS[target]
    if path.endswith(".o"):
        _check(data, kind, path)
        return elf_defined(data)
    members = _validate_native_archive(data, kind, path, lambda member, expected, place: _check(member, expected, place))
    return list(dict.fromkeys(name for _, member in members for name in elf_defined(member)))


def replaced_names(names):
    """Those of the names that the C library has too, or may have: the whole program then uses the ones of the object.

    The public ones come first. C reserves the global names with an underscore in front for the C library."""
    return sorted((name for name in names if name in LIBC or name.startswith("_") and not name.startswith("_Z")),
                  key=lambda name: (name not in LIBC, name))


def replaced_in(root, inputs):
    """path -> replaced_names of each file of c_inputs.Inputs, after checking all of them. InputsError for a bad one."""
    from crank_lang.frontend.c_inputs import InputsError, pinned_bytes
    found = {}
    for item in inputs.files:
        try: found[item.path] = replaced_names(defined_names(pinned_bytes(root, inputs, item.path), item.path, item.target))
        except InputsError: raise
        except ValueError as error: raise InputsError(str(error)) from None
    return found


def refuse_two_definitions(objects, libraries, program):
    """ValueError if a symbol of one C input is defined by another one or by the program itself.

    objects and libraries are the records of the build; program holds the names that the program defines for C. A
    linker takes the first of two definitions and says nothing."""
    owner = dict.fromkeys(program, "the program")
    for item in objects:
        what = f"{item['library']}:{item['file']}" if "library" in item else f"--foreign-object {item['path']}"
        data = Path(item["resolved_path"]).read_bytes()
        members = [("", data)] if item["path"].endswith(".o") else _validate_native_archive(data, None, item["path"], lambda *_: None)
        names = {name for _, member in members for name in elf_defined(member)}
        for name in sorted(names & owner.keys()): raise ValueError(f"{ascii(name)[1:-1][:80]} is defined by {owner[name]} and by {what}")
        owner.update(dict.fromkeys(names, what))
    for item in libraries:
        data = Path(item["resolved_path"]).read_bytes()
        if not data.startswith(b"\x7fELF"): continue  # libc.so may be a linker script, and --link-library takes a .a
        for name in elf_defined(data, dynamic=True):
            # Replacing the C library is allowed (replaced_names), and _init or _end is in every library.
            if name in owner and name not in LIBC and (name.startswith("_Z") or not name.startswith("_")):
                raise ValueError(f"{ascii(name)[1:-1][:80]} is defined by {owner[name]} and by the system library {item['name']}")
