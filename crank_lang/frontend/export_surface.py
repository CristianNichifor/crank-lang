"""What a library gives to other languages, described once.

export_surface reads the checked program; every interface file (module.h,
module.hpp, module_ctypes.py, module.wit, the export rows of module.json) and every entry point
of a backend is a function of the records here, never of the syntax tree again.
"""
from collections import namedtuple

from crank_lang.frontend.c_interop import (_c_and_cxx, _in_definition_order, c_error_enums, c_field_type, c_header_definition,
                                           c_ordered_records, c_record_layout, c_records_of, c_trap_hook_prototype, c_type_name, declared_c_name,
                                           export_parameter_names, export_prototype)
from crank_lang.frontend.frontend import VOID
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES, WIT_INTEGERS


class ExportParam(namedtuple("ExportParam", (
    "name",
    "type",
    "mutable",
    "c_type",   # a C spelling that the type alone does not give
), defaults=(None,))):
    __slots__ = ()


class ExportFunction(namedtuple("ExportFunction", (
    "name",      # in the program
    "symbol",    # for the other language
    "params",
    "returns",   # as declared: E!T when it can fail
    "error",     # the C name of its error enum, or None
    "c_result",
    "file",
    "line",
))):
    __slots__ = ()

    @property
    def value(self):
        """What a call gives on success."""
        return self.returns.elem if self.returns.name == "error" else self.returns

    @property
    def fallible(self): return self.returns.name == "error"


class ExportField(namedtuple("ExportField", (
    "name",
    "type",
    "c_type",  # as declared: lowering may make a pointer an address word
))):
    __slots__ = ()


class ExportRecord(namedtuple("ExportRecord", (
    "tag",        # the struct tag in generated C
    "name",       # as its module declares it
    "fields",
    "opaque",
    "size",       # None when opaque
    "alignment",
    "offsets",
    "c_lines",    # its declaration in a C header, after the declarations it needs
    "file",
    "line",
))):
    __slots__ = ()


class ExportVariant(namedtuple("ExportVariant", (
    "name",
    "code",     # from 1; 0 is success
    "message",
))):
    __slots__ = ()


class ExportError(namedtuple("ExportError", (
    "c_name",    # LIBRARY_Enum
    "tag",       # its name among the records of the program
    "name",
    "variants",
    "file",
    "line",
    "with_data",  # the names of the variants with fields, which C does not get
))):
    __slots__ = ()

    @property
    def messages(self):
        """The messages by code."""
        return ["success", *(variant.message for variant in self.variants)]


class ExportSurface(namedtuple("ExportSurface", (
    "library",
    "functions",
    "records",
    "errors",
    "checked",    # false under --no-trap: null addresses are the caller's precondition
    "trap_hook",  # the host may take trap reports through LIBRARY_on_trap
))):
    __slots__ = ()


def export_surface(ir, *, checked=True, trap_hook=False, source_name=None):
    """The surface of a lowered program; source_name gives the name of a source file that a generated file may hold."""
    def place(node):
        file = node.token.file or "<source>"
        return (source_name(file) if source_name else file), node.token.line
    nodes = {name: ir.functions[name] for name in ir.exports.values()}
    enums = c_error_enums(nodes.values(), ir.records, ir.c_library)
    error_names = {id(enum): c_name for c_name, enum in enums.items()}
    functions = []
    for name, fn in nodes.items():
        returns = fn.attrs["return"]
        enum = ir.records.get(returns.size.name) if returns.name == "error" else None
        params = tuple(ExportParam(p.value, p.attrs["type"], bool(p.attrs.get("mutable")), p.attrs.get("c_type")) for p in fn.attrs["params"])
        functions.append(ExportFunction(name, fn.attrs["c_export"], params, returns, error_names.get(id(enum)), fn.attrs.get("c_type"), *place(fn)))
    c_records = c_ordered_records(ir.records)
    needed = c_records_of(nodes.values(), c_records)
    records = []
    for tag, record, forward in _in_definition_order(needed):
        opaque = bool(record.attrs.get("c_opaque"))
        lines = [_c_and_cxx(f"struct {other};") for other in forward]
        if opaque: lines.append(_c_and_cxx(f"struct {tag};"))
        else: lines += c_header_definition(tag, record, needed, c_records)
        size, alignment, offsets = (None if opaque else c_record_layout(record, c_records)) or (None, None, ())
        records.append(ExportRecord(tag, declared_c_name(tag), tuple(ExportField(f.value, f.attrs["type"], c_field_type(f)) for f in record.children),
                                    opaque, size, alignment, tuple(offsets), tuple(lines), *place(record)))
    tags = {id(node): tag for tag, node in ir.records.items()}
    errors = [ExportError(c_name, tags[id(enum)], declared_c_name(enum.value),
                          tuple(ExportVariant(v.value, code, v.attrs["message"]) for code, v in enumerate(enum.children, 1)), *place(enum),
                          tuple(v.value for v in enum.children if v.attrs["type"] != VOID))
              for c_name, enum in enums.items()]
    return ExportSurface(ir.c_library, tuple(functions), tuple(records), tuple(errors), checked, trap_hook)


def c_header(surface):
    """module.h: what C and C++ callers of a native build include."""
    includes, declarations = [], []
    if surface.functions:
        includes = ["#include <stdbool.h>", "#include <stddef.h>"]
        declarations = list(dict.fromkeys(line for record in surface.records for line in record.c_lines))
        slices = any(param.type.name == "slice" for function in surface.functions for param in function.params)
        results = any(function.fallible and function.value != VOID for function in surface.functions)
        if not surface.checked and (slices or results):
            nulls = ["a null pointer with a length other than 0"] * slices + ["a null pointer for the result"] * results
            declarations.append(f"/* Built with --no-trap: {' or '.join(nulls)} is undefined behavior here. */")
        declarations.append("/* Threads may call these functions at the same time. Memory that one call can write must not be in use by another. */")
        for error in surface.errors:
            codes = ", ".join(f"{error.c_name}_{name} = {code}" for code, name in enumerate(("success", *(v.name for v in error.variants))))
            if error.with_data: declarations.append(f"/* C gets the code alone: the data of {', '.join(error.with_data)} does not leave the library. */")
            declarations += [f"enum {error.c_name} {{ {codes} }};", f"const char *{error.c_name}_message(int32_t code);"]
        declarations += [export_prototype(function) for function in surface.functions]
        if surface.trap_hook:
            declarations += [
                "/* A failed check ends the process. Before that, hook gets the report instead of stderr; it must not call this library.",
                "   Any thread may call it, several at once. A null hook restores stderr. */", c_trap_hook_prototype(surface.library) + ";"]
    return "\n".join(["#pragma once", "#include <stdint.h>", *includes,
                      "#ifdef __cplusplus", 'extern "C" {', "#endif", *(declarations or [""]),
                      "#ifdef __cplusplus", "}", "#endif", ""])


def manifest(surface):
    """The rows of module.json for the exports."""
    return {function.symbol: {"symbol": function.symbol, "params": [str(param.type) for param in function.params],
                              "return": str(function.returns), "c_export": True} for function in surface.functions}


def _cxx_name(name):
    """A name that C++ can declare: a word of the language gets a trailing underscore."""
    from crank_lang.frontend.c_interop import _c_name_problem
    return name + "_" if _c_name_problem(name) else name


def _cxx_type(ty):
    """The C++ spelling of a type of the surface; a record is the struct of module.h, in the global namespace."""
    text = _c_and_cxx(c_type_name(ty, None))
    return "::" + text.removeprefix("struct ") if text.startswith("struct ") else text


def cxx_header(surface):
    """module.hpp: the exports for C++23, in a namespace named after the library.

    Slices are spans, a fallible export returns std::expected with an enum class,
    and the layout that module.c asserts in C is asserted here for the C++ compiler.
    Each declaration names its source line; module.h, which users commit and
    --foreign-header checks, does not.
    """
    def place(item): return f"// {item.file}:{item.line}"
    namespace = surface.library
    while namespace in {*(function.symbol for function in surface.functions), *(record.name for record in surface.records)}:
        namespace += "_"  # one global name cannot be a namespace and a function or struct
    lines = ["#pragma once", "#if !defined(__cplusplus) || __cplusplus < 202302L",
             '#error "module.hpp needs C++23: compile with -std=c++23 or newer"', "#endif",
             "#include <cstddef>", "#include <cstdint>", "#include <expected>", "#include <span>", '#include "module.h"', "",
             f"namespace {namespace} {{"]
    for record in surface.records:
        if record.opaque or record.size is None: continue
        name = f"::{record.name}"
        lines += [place(record), "#ifndef __wasm__",
                  f"static_assert(sizeof({name}) == {record.size});", f"static_assert(alignof({name}) == {record.alignment});",
                  *(f"static_assert(offsetof({name}, {field.name}) == {offset});" for field, offset in zip(record.fields, record.offsets)),
                  "#endif"]
    enums = {}
    for error in surface.errors:
        enums[error.c_name] = error.name
        variants = ", ".join(f"{_cxx_name(variant.name)} = {variant.code}" for variant in error.variants)
        lines += [place(error), f"enum class {error.name} : int32_t {{ {variants} }};",
                  f"inline const char *message({error.name} error) {{ return ::{error.c_name}_message(static_cast<int32_t>(error)); }}"]
    for function in surface.functions:
        names = iter(export_parameter_names(function))
        parameters, arguments = [], []
        for param in function.params:
            name = next(names)
            if param.type.name == "slice":
                next(names)  # the count
                element = _cxx_type(param.type.elem)
                parameters.append(f"std::span<{element if param.mutable else 'const ' + element}> {name}")
                arguments += [f"{name}.data()", f"{name}.size()"]
            else:
                parameters.append(f"{_cxx_type(param.type)} {name}")
                arguments.append(name)
        value = _cxx_type(function.value)
        if not function.fallible:
            result, body = value, [f"    {'' if function.value == VOID else 'return '}::{function.symbol}({', '.join(arguments)});"]
        else:
            taken, code = set(export_parameter_names(function)), "code"
            while code in taken: code += "_"
            error = enums.get(function.error, "int32_t")
            result, body = f"std::expected<{value}, {error}>", []
            if function.value != VOID:
                out = export_parameter_names(function)[-1]
                body.append(f"    {value} {out}{{}};")
                arguments.append(f"&{out}")
            body += [f"    if (const int32_t {code} = ::{function.symbol}({', '.join(arguments)})) return std::unexpected(static_cast<{error}>({code}));",
                     f"    return {out};" if function.value != VOID else "    return {};"]
        lines += [place(function), f"[[nodiscard]] inline {result} {function.symbol}({', '.join(parameters)}) {{" if result != "void"
                  else f"inline void {function.symbol}({', '.join(parameters)}) {{", *body, "}"]
    return "\n".join([*lines, "}", ""])


_PY_SCALARS = {**{name: "c_size_t" if name not in FIXED_WIDTH_INTEGERS else f"c_{'' if row.signed else 'u'}int{row.bits}"
                  for name, row in INTEGER_TYPES.items()}, "f32": "c_float", "f64": "c_double", "bool": "c_bool"}
_PY_PRELUDE = '''"""Python binding of the library {library}: generated from its exports, do not edit."""
import ctypes


def _find():
    from os import path
    here = path.dirname(path.realpath(__file__))
    for name in ("module.so", "module.dylib", "module.dll"):
        candidate = path.join(here, name)
        if path.isfile(candidate): return candidate
    raise ImportError(f"no module.so beside {{__file__}}")


_library = ctypes.CDLL(_find())


class CrankError(Exception):
    """A failed call: code is the number that the export returned."""
    names, messages = {{}}, {{}}

    def __init__(self, code):
        self.code, self.name = code, self.names.get(code)
        super().__init__(self.messages.get(code) or self.name or f"error code {{code}}")
'''

_PY_SLICE = '''
def _buffer_matches(view, element, size):
    """Match native scalar formats by representation. C long can be 32 or 64 bits."""
    from builtins import issubclass, len, memoryview
    from sys import byteorder
    code = view.format.lstrip("@=<>!")
    if view.itemsize == 1 and code in ("b", "B", "c"): return True
    if view.itemsize != size: return False
    if issubclass(element, ctypes.Structure):
        # Obtain the native field format without allocating an entire record.
        return view.format == memoryview((element * 0)()).format
    if view.format.startswith((">", "!") if byteorder == "little" else "<"): return False
    if len(code) != 1: return False
    target = element._type_
    if target in "bhilqn": return code in "bhilqn"
    if target in "BHILQN": return code in "BHILQN"
    return code == target


def _slice(element, value, mutable, keepalive=False):
    """The pointer and count of a slice parameter; a mutable one is written in place, so it needs a writable buffer."""
    if isinstance(value, ctypes.Array) and value._type_ is element:
        if len(value) and ctypes.addressof(value) % ctypes.alignment(element):
            raise ValueError(f"unaligned buffer for {element.__name__}")
        return value, len(value)
    size = ctypes.sizeof(element)
    if mutable or isinstance(value, (bytes, bytearray, memoryview)):
        view = memoryview(value)
        if mutable and view.readonly: raise TypeError("a mut slice needs a writable buffer, such as a bytearray")
        if view.nbytes and not _buffer_matches(view, element, size):
            raise TypeError(f"buffer format {view.format} does not match {element.__name__}")
        if view.nbytes % size: raise ValueError(f"{view.nbytes} bytes are not a whole number of {element.__name__}")
        count = view.nbytes // size
        if not count: return None, 0
        if not mutable:
            array = (element * count).from_buffer_copy(view if view.c_contiguous else view.tobytes())
            # The caller can release its view immediately after the call.
            if keepalive: array._crank_keepalive = view.obj
            return array, count
        if not view.c_contiguous: raise TypeError("a mut slice needs a C-contiguous buffer")
        array = (element * count).from_buffer(view)
        if ctypes.addressof(array) % ctypes.alignment(element):
            raise ValueError(f"unaligned buffer for {element.__name__}")
        return array, count
    values = list(value)
    if not values: return None, 0
    array = (element * len(values))(*values)
    # Copying a record into an array drops its Python ownership attributes.
    if keepalive: array._crank_keepalive = values
    return array, len(values)
'''


_PY_LAYOUT_CHECK = '''
def _check_layout(item, actual, expected):
    if actual != expected:
        from builtins import ImportError
        raise ImportError(f"{item} is {actual}, expected {expected}")
'''


_PY_SLICE_CHECK = '''

def _check_slices(*slices):
    """Check the byte ranges actually borrowed by C after any input copies."""
    ranges = []
    for array, count, mutable in slices:
        if not count: continue
        start = ctypes.addressof(array)
        end = start + count * ctypes.sizeof(array._type_)
        for other, limit, writable in ranges:
            if (mutable or writable) and start < limit and other < end:
                raise ValueError("overlapping mutable slice arguments")
        ranges.append((start, end, mutable))
'''


def _py_name(name):
    """A name that Python can bind: a keyword gets a trailing underscore."""
    from keyword import iskeyword
    return name + "_" if iskeyword(name) else name


def python_binding(surface):
    """module_ctypes.py: the exports for Python through ctypes, loading the module.so beside it.

    It is not module.py: beside module.so, import module would take the library
    for an extension module. A record is a Structure whose layout is asserted at import, a slice takes
    bytes, a bytearray, a ctypes array or a sequence, and a fallible export
    returns its value or raises the exception class of its error enum.
    """
    from crank_lang.frontend.c_interop import C_CHAR, is_c_function, is_c_pointer
    # Keep Path reserved so an existing export named Path still binds as Path_.
    own = {"ctypes", "Path", "CrankError", "_find", "_library", "_slice", "_buffer_matches", "on_trap", "_TrapHook", "_on_trap", "_trap_hook"}
    def needs_slice_check(function):
        slices = [p for p in function.params if p.type.name == "slice"]
        return len(slices) > 1 and any(p.mutable for p in slices)

    layouts = any(not record.opaque and record.size is not None for record in surface.records)
    if layouts: own.add("_check_layout")
    checked = {f.symbol for f in surface.functions if needs_slice_check(f)}
    if checked: own.add("_check_slices")
    taken = {}
    def claim(name, item, what):
        """One module holds the records, the error enums and the functions, which C keeps in separate name spaces.

        A name of the binding itself gives way with a trailing underscore; two names of the library cannot both give way.
        """
        name = _py_name(name)
        while name in own: name += "_"
        if name in taken:
            raise ValueError(f"{item.file}:{item.line}: {what} and {taken[name]} would both be {name} in module_ctypes.py: rename one of them")
        taken[name] = what
        return name
    by_name, classes, records = {}, {}, []
    for record in surface.records:  # module.h has one struct of a name, so records of one C name are one class
        if record.name not in by_name:
            by_name[record.name] = claim(record.name, record, f"the type {record.name}")
            records.append(record)
        classes[record.tag] = by_name[record.name]
    # ctypes copies the bits of a returned struct, but no references to
    # Python-owned pointees or callback thunks. Records are in definition
    # order, so a by-value nested record has already been classified.
    pointer_records = {}
    def contains_pointer(ty):
        if ty.name == "array": return contains_pointer(ty.elem)
        return is_c_pointer(ty) or is_c_function(ty) or ty.name in pointer_records

    for record in surface.records:
        if any(contains_pointer(field.c_type) for field in record.fields):
            attr = "_crank_keepalive"
            while any(field.name == attr for field in record.fields): attr += "_"
            pointer_records[record.tag] = attr

    def typed(ty):
        if ty.name in _PY_SCALARS and not ty.args and ty.elem is None: return "ctypes." + _PY_SCALARS[ty.name]
        if ty.name == "array": return f"({typed(ty.elem)} * {ty.size})"
        if is_c_pointer(ty):
            pointee = ty.args[0]
            if pointee.name == "Opaque": return "ctypes.c_void_p"
            return f"ctypes.POINTER({'ctypes.c_char' if pointee.name == C_CHAR else typed(pointee)})"
        if is_c_function(ty):
            signature = ty.args[0]
            return f"ctypes.CFUNCTYPE({', '.join(['None' if signature.elem == VOID else typed(signature.elem), *map(typed, signature.args)])})"
        if ty.name in classes: return classes[ty.name]
        raise ValueError(f"{ty} has no ctypes spelling")
    lines = [_PY_PRELUDE.format(library=surface.library)]
    # Reserve both helper names even when they are absent so adding a
    # slice export cannot rename an existing Python function.
    if any(p.type.name == "slice" for f in surface.functions for p in f.params):
        lines.append(_PY_SLICE)
    if layouts: lines.append(_PY_LAYOUT_CHECK)
    if checked: lines.append(_PY_SLICE_CHECK)
    for record in records:  # every class before any field: a pointer may name a record that comes later
        lines += ["", f"class {classes[record.tag]}(ctypes.Structure):", f"    # {record.file}:{record.line}", "    pass", ""]
    for record in records:
        name = classes[record.tag]
        if record.opaque or record.size is None: continue
        fields = ", ".join(f'("{field.name}", {typed(field.c_type)})' for field in record.fields)
        lines += ["", f"{name}._fields_ = [{fields}]",
                  f'_check_layout("{name}: size", ctypes.sizeof({name}), {record.size})',
                  f'_check_layout("{name}: alignment", ctypes.alignment({name}), {record.alignment})',
                  *(f'_check_layout("{name}.{field.name}: offset", getattr({name}, "{field.name}").offset, {offset})'
                    for field, offset in zip(record.fields, record.offsets, strict=True)), ""]
    def attribute(name):
        """The class attribute of a code: one that the exception class already has gives way."""
        name = _py_name(name)
        while name in ("names", "messages") or hasattr(Exception, name): name += "_"
        return name
    enums = {}
    for error in surface.errors:
        enums[error.c_name] = name = claim(error.name, error, f"the error enum {error.name}")
        lines += ["", f"class {name}(CrankError):", f"    # {error.file}:{error.line}",
                  f"    names = {{{', '.join(f'{variant.code}: {variant.name!r}' for variant in error.variants)}}}",
                  f"    messages = {{{', '.join(f'{variant.code}: {variant.message!r}' for variant in error.variants)}}}",
                  *(f"    {attribute(variant.name)} = {variant.code}" for variant in error.variants), ""]
    for function in surface.functions:
        public = claim(function.symbol, function, f"the export {function.symbol}")
        raw, value = f"_{function.symbol}", None if function.value == VOID else typed(function.value)
        while raw in own or raw in taken: raw += "_"  # private to the binding, so it gives way to every other name
        taken[raw] = f"the C function of the export {function.symbol}"
        argtypes, prepare, arguments = [], [], []
        local = {"out", "code", raw}
        slices = []
        if function.symbol in checked: local.add("_check_slices")
        if function.fallible:
            local.add(enums.get(function.error, "CrankError"))
            if value: local.update(("ctypes", value))
        for param in function.params:
            if param.type.name == "slice":
                local.update(("_slice", "ctypes", typed(param.type.elem)))
        def fresh(name):
            while name in local: name += "_"
            local.add(name)
            return name
        # Reserve public parameters before choosing hidden slice counts.
        parameters = [fresh(_py_name(param.name)) for param in function.params]
        for param, name in zip(function.params, parameters):
            if param.type.name == "slice":
                element = typed(param.type.elem)
                argtypes += [f"ctypes.POINTER({element})", "ctypes.c_size_t"]
                count = fresh(f"{name}_len")
                retain = ", keepalive=True" if not param.mutable and contains_pointer(param.type.elem) else ""
                prepare.append(f"    {name}, {count} = _slice({element}, {name}, {bool(param.mutable)}{retain})")
                arguments += [name, count]
                slices.append(f"({name}, {count}, {bool(param.mutable)})")
            else:
                argtypes.append(typed(param.type))
                arguments.append(name)
        if function.symbol in checked:
            prepare.append(f"    _check_slices({', '.join(slices)})")
        if function.fallible and value: argtypes.append(f"ctypes.POINTER({value})")
        restype = "ctypes.c_int32" if function.fallible else value
        lines += ["", f'{raw} = getattr(_library, "{function.symbol}")', f"{raw}.argtypes = [{', '.join(argtypes)}]", f"{raw}.restype = {restype}",
                  "", "", f"def {public}({', '.join(parameters)}):", f"    # {function.file}:{function.line}", *prepare]
        keepalive = pointer_records.get(function.value.name)
        owners = []
        if keepalive:
            owners = [name for param, name in zip(function.params, parameters, strict=True)
                      if param.type.name == "slice" or contains_pointer(param.type)]
        if not function.fallible:
            call = f"{raw}({', '.join(arguments)})"
            lines.append(f"    out = {call}" if owners else f"    return {call}")
        else:
            if value:
                lines.append(f"    out = {value}()")
                arguments.append("ctypes.byref(out)")
            scalar = function.value.name in _PY_SCALARS or value == "ctypes.c_void_p"
            lines += [f"    code = {raw}({', '.join(arguments)})", f"    if code: raise {enums.get(function.error, 'CrankError')}(code)"]
            if value and not owners: lines.append(f"    return out{'.value' if scalar else ''}")
        if owners:
            lines += ["    # Keep argument storage alive for pointers and callbacks copied into the result.",
                      f"    out.{keepalive} = ({', '.join(owners)},)", "    return out"]
        lines.append("")
    if surface.trap_hook:
        lines += ["", "_TrapHook = ctypes.CFUNCTYPE(None, ctypes.c_char_p)", f'_on_trap = getattr(_library, "{surface.library}_on_trap")',
                  "_on_trap.argtypes, _on_trap.restype = [_TrapHook], None", "_trap_hook = None", "", "",
                  "def on_trap(hook):",
                  '    """A failed check ends the process. Before that, hook gets the report as text instead of stderr; it must not call this library.',
                  '    Any thread may call it. None restores stderr."""',
                  "    global _trap_hook",
                  '    held = _TrapHook(lambda report: hook(report.decode(errors="replace"))) if hook else _TrapHook()',
                  "    _on_trap(held)", "    _trap_hook = held  # the library calls it later, so it must stay alive", ""]
    return "\n".join(lines)


_WIT_NUMBERS = {**WIT_INTEGERS, "f32": "f32", "f64": "f64", "bool": "bool"}
_WIT_KEYWORDS = frozenset("use type resource func record enum flags variant static interface world import export package include as from "
                          "with constructor async map union bool s8 s16 s32 s64 u8 u16 u32 u64 f32 f64 char string list option result tuple "
                          "future stream own borrow".split())
WIT_FLAT_PARAMETERS = 16  # more core values than this and the canonical ABI passes the parameters through memory


def wit_name(name):
    """The kebab-case form of a Crank name, or None: each word starts with a letter, and _ joins exactly two words."""
    import re
    words = []
    for part in name.split("_"):
        pieces = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z0-9]+|[A-Z0-9]+", part) if part.isascii() else []
        if not pieces or "".join(pieces) != part or not all(piece[0].isalpha() for piece in pieces): return None
        words += [piece.lower() for piece in pieces]
    return "-".join(words)


class ComponentWorld(namedtuple("ComponentWorld", (
    "package",  # also the name of the world
    "types",    # each Record and Enum, in the order of module.wit
    "exports",  # one Export per function, in the order of the surface
))):
    """The exports as a component sees them, in the value types of backends/shared/wasm_component.py.

    module.wit, the canonical entry points of both Wasm backends and the type
    section of module.component.wasm are all read from this.
    """
    __slots__ = ()


def component_world(surface, *, freestanding=False):
    """The one world of a --component build, or E217 for what WIT cannot state."""
    from crank_lang.backends.shared.wasm_component import Enum, Export, List, Record, Result
    def reject(item, message): raise ValueError(f"E217: {item.file}:{item.line}: {message}")
    def named(item, name, what, taken):
        kebab = wit_name(name)
        if kebab is None: reject(item, f"{what} {name} has no kebab-case form for WIT: use words of letters and digits, joined by one _")
        if kebab in taken: reject(item, f"{what} {name} and {taken[kebab]} are both {kebab} in WIT")
        taken[kebab] = name
        return kebab
    records = {record.tag: record for record in surface.records}
    world = {}  # one namespace for types and functions
    package = wit_name(surface.library)
    if package is None: raise ValueError(f"E217: the library name {surface.library} has no kebab-case form for WIT: pass --library-name")
    if not surface.functions: raise ValueError('E217: --component needs an export extern "C" fn: the program has none')
    type_names = {}
    for record in surface.records:
        if record.opaque: reject(record, f"the opaque type {record.name} has no WIT type: a component needs a resource for it")
        if not record.fields: reject(record, f"the type {record.name} has no fields, and a WIT record has at least one")
        type_names[record.tag] = named(record, record.name, "the type", world)
    for error in surface.errors: type_names[error.c_name] = named(error, error.name, "the error enum", world)

    def flat(ty):
        """How many core values the type takes in a call."""
        if ty.name == "slice": return 2
        return sum(flat(field.type) for field in records[ty.name].fields) if ty.name in records else 1

    built = {}
    def record_type(record):
        if record.tag not in built:
            taken = {}
            built[record.tag] = Record(type_names[record.tag], tuple(
                (named(record, field.name, f"the field of {record.name}", taken),
                 typed(field.c_type, record, f"the field {field.name} of {record.name}")) for field in record.fields))
        return built[record.tag]

    def typed(ty, item, what):
        if ty.name in _WIT_NUMBERS and not ty.args and ty.elem is None: return _WIT_NUMBERS[ty.name]
        if ty.name in records: return record_type(records[ty.name])
        if ty.name == "slice": return List(typed(ty.elem, item, what))
        reject(item, f"{what} has the type {ty}, which has no WIT type")

    types = [record_type(record) for record in surface.records]
    enums = {}
    for error in surface.errors:
        taken = {}
        enums[error.c_name] = Enum(type_names[error.c_name],
                                   tuple(named(error, variant.name, f"the code of {error.name}", taken) for variant in error.variants))
    exports = []
    for function in surface.functions:
        name, taken, parameters = named(function, function.symbol, "the export", world), {}, []
        for param in function.params:
            if param.type.name == "slice" and param.mutable:
                reject(function, f"parameter {param.name} of {function.symbol} is {'mut ' + str(param.type)}: WIT has no list that the callee writes; "
                                 "return the values, or leave the function out of the component")
            if param.type.name == "slice" and freestanding:
                reject(function, f"parameter {param.name} of {function.symbol} is a list, and a freestanding module has no allocator "
                                 "for the host to place it with")
            parameters.append((named(function, param.name, f"the parameter of {function.symbol}", taken),
                               typed(param.type, function, f"parameter {param.name} of {function.symbol}")))
        count = sum(flat(param.type) for param in function.params)
        if count > WIT_FLAT_PARAMETERS:
            reject(function, f"{function.symbol} takes {count} values once its records are spread out, and a component function takes "
                             f"at most {WIT_FLAT_PARAMETERS}: pass a record in a list, or split the function")
        value = None if function.value == VOID else typed(function.value, function, f"the result of {function.symbol}")
        result = Result(value, enums.get(function.error, "s32")) if function.fallible else value
        exports.append(Export(name, function.symbol, tuple(parameters), result))
    return ComponentWorld(package, (*types, *enums.values()), tuple(exports))


def _wit_label(name): return "%" + name if name in _WIT_KEYWORDS else name


def _wit_type(ty):
    from crank_lang.backends.shared.wasm_component import List, Result
    if isinstance(ty, str): return ty
    if isinstance(ty, List): return f"list<{_wit_type(ty.element)}>"
    if isinstance(ty, Result): return f"result<{'_' if ty.ok is None else _wit_type(ty.ok)}, {_wit_type(ty.error)}>"
    return _wit_label(ty.name)


def world_wit(world, *, imports=()):
    """module.wit: the world as text."""
    from crank_lang.backends.shared.wasm_component import Record
    lines = [f"package crank:{world.package};", "", f"world {world.package} {{"]
    lines.extend(f"  import {interface};" for interface in imports)
    for ty in world.types:
        if isinstance(ty, Record):
            lines += [f"  record {_wit_label(ty.name)} {{", *(f"    {_wit_label(label)}: {_wit_type(field)}," for label, field in ty.fields), "  }", ""]
        else: lines += [f"  enum {_wit_label(ty.name)} {{", *(f"    {_wit_label(label)}," for label in ty.labels), "  }", ""]
    for export in world.exports:
        parameters = ", ".join(f"{_wit_label(label)}: {_wit_type(ty)}" for label, ty in export.params)
        result = "" if export.result is None else f" -> {_wit_type(export.result)}"
        lines.append(f"  export {_wit_label(export.name)}: func({parameters}){result};")
    return "\n".join([*lines, "}", ""])


def wit_text(surface, *, freestanding=False):
    """module.wit of a surface, or E217 for what WIT cannot state."""
    return world_wit(component_world(surface, freestanding=freestanding))
