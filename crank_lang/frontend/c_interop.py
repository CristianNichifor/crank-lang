"""C interop checks: C-layout records, nullable pointers and C callbacks.

Maps onto the planned base:c module (docs/design/interop-design.md section 1). The
pointer types keep the bare spellings Ptr/MutPtr already in the tree; the
nullable forms are NullablePtr/NullableMutPtr and a C function pointer is
CFn(fn(A..) -> R). Everything here is native-only (E212 elsewhere).
"""
from crank_lang.frontend.frontend import Fault, Node, Ty, VOID, expression_children, is_function_type, _SCALAR_LAYOUT, _C_KEYWORDS
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES

NON_NULL_POINTER_TYPES = frozenset(("Ptr", "MutPtr"))
NULLABLE_POINTER_TYPES = frozenset(("NullablePtr", "NullableMutPtr"))
WRITABLE_POINTER_TYPES = frozenset(("MutPtr", "NullableMutPtr"))
C_FUNCTION_TYPE = "CFn"
# Native pointers are one 64-bit machine word (docs/design/interop-design.md section 1.4).
POINTER_LAYOUT = (8, 8)
# base:c operations; the import binds the c namespace to these symbols.
C_INTRINSIC_PREFIX = "@c."
C_OPERATIONS = ("function_of", "non_null", "null", "size_of", "align_of", "pointer_of", "cast", "read",
                "write", "offset", "errno", "slice_from", "mut_slice_from")
_UNSAFE_OPERATIONS = ("pointer_of", "cast", "read", "write", "offset", "slice_from", "mut_slice_from")
# The scalars of the C boundary and their C spelling: parameters, results, record
# fields and pointees, in imports and callbacks alike.
C_SCALAR_TYPES = {name: INTEGER_TYPES[name].public_c_name for name in FIXED_WIDTH_INTEGERS} | {
    "usize": "size_t", "f32": "float", "f64": "double", "bool": "_Bool"}
# Types that only a pointer can address, and their C spelling. C's char is a type
# of its own, neither int8_t nor uint8_t, so text pointers need its name.
C_CHAR = C_INTRINSIC_PREFIX + "Char"
C_POINTEE_TYPES = {"Opaque": "void", C_CHAR: "char"}
# C's long long has the values of int64_t but is another type where that is long.
# As a parameter or result of an import it is the Crank integer, spelled this way.
C_LONG_LONG_TYPES = {C_INTRINSIC_PREFIX + "LongLong": ("i64", "long long"),
                     C_INTRINSIC_PREFIX + "UnsignedLongLong": ("u64", "unsigned long long")}
# Type names that the c namespace binds beside its operations.
C_MODULE_TYPES = {"Opaque": "Opaque"} | {name.removeprefix(C_INTRINSIC_PREFIX): name for name in (C_CHAR, *C_LONG_LONG_TYPES)}


def contains_vector(ty, records):
    """Whether a type or one of its component types is a SIMD vector."""
    return _contains_vector(ty, records, set())


def _contains_vector(ty, records, seen):
    pending = [ty]
    while pending:
        part = pending.pop()
        if not isinstance(part, Ty) or part in seen:
            continue
        seen.add(part)
        record = records.get(part.name)
        if part.name == "@simd.Vector" or (record is not None and record.attrs.get("simd_shape") is not None):
            # An early exit leaves the pending types unclassified.
            seen.clear()
            return True
        pending.extend(part.args)
        pending.append(part.elem)
        if record is not None:
            pending.extend(field.attrs.get("type") for field in record.children)
    return False


def validate_vector_boundaries(checker):
    """E389 covers foreign and C-export signatures, including nested fields and views."""
    # The record table stays fixed across every signature and field here.
    # A completed walk proves every visited type free of vectors.
    seen = set()
    for fn in checker.functions.values():
        if fn.attrs.get("foreign") or fn.attrs.get("c_export"):
            for param in fn.attrs["params"]:
                if _contains_vector(param.attrs["type"], checker.records, seen):
                    checker.fail("E389", "A SIMD vector cannot cross the C ABI", param)
            if _contains_vector(fn.attrs["return"], checker.records, seen):
                checker.fail("E389", "A SIMD vector cannot cross the C ABI", fn)
    for record in checker.records.values():
        if record.attrs.get("c_layout"):
            for field in record.children:
                if _contains_vector(field.attrs["type"], checker.records, seen):
                    checker.fail("E389", "A SIMD vector cannot occur in a C-layout type", field)


def non_null_form(name):
    return {"NullablePtr": "Ptr", "NullableMutPtr": "MutPtr"}.get(name, name)


def is_c_pointer(ty):
    return isinstance(ty, Ty) and ty.name in NON_NULL_POINTER_TYPES | NULLABLE_POINTER_TYPES and len(ty.args) == 1


def is_c_function(ty):
    return isinstance(ty, Ty) and ty.name == C_FUNCTION_TYPE


def pointer_converts(want, got):
    """Implicit pointer conversions at a call: non-null to nullable, writable to read-only.

    Nothing converts back: nullable to non-null is `try c.non_null(p)` and is
    E218 otherwise (docs/design/interop-design.md section 1.4).
    """
    if not (is_c_pointer(want) and is_c_pointer(got)) or want.args != got.args: return False
    if want.name in NON_NULL_POINTER_TYPES and got.name in NULLABLE_POINTER_TYPES: return False
    if want.name in WRITABLE_POINTER_TYPES and got.name not in WRITABLE_POINTER_TYPES: return False
    return True


def nullability_violation(want, got):
    """True when a nullable pointer reaches a place that requires a non-null one (E218)."""
    return (is_c_pointer(want) and is_c_pointer(got) and want.name in NON_NULL_POINTER_TYPES
            and got.name in NULLABLE_POINTER_TYPES)


def c_layout_records(records):
    return {name: n for name, n in records.items() if n.attrs.get("c_layout")}


def c_scalar(ty):
    """A number or bool of the C boundary; not a token such as time.Clock, which only its module makes."""
    return ty.name in C_SCALAR_TYPES and ty.size is None and not ty.args and ty.elem is None


def foreign_value_type(ty, c_records, *, allow_void=False):
    """Whether ty may cross the C boundary by value (parameter, result, field)."""
    if ty == VOID: return allow_void
    if not isinstance(ty, Ty): return False
    if c_scalar(ty): return True
    if is_c_pointer(ty): return c_pointee(ty.args[0], c_records)
    if is_c_function(ty): return valid_c_function_type(ty, c_records)
    if ty.name == "array" and isinstance(ty.size, int) and ty.size > 0:
        return foreign_value_type(ty.elem, c_records)
    record = c_records.get(ty.name)
    return record is not None and not ty.args and not record.attrs.get("c_opaque")


def foreign_call_type(ty, c_records, *, allow_void=False):
    """Whether ty may be a foreign parameter or result (call boundary)."""
    if isinstance(ty, Ty) and ty.name == "array": return False  # C passes arrays as pointers; use a record
    return foreign_value_type(ty, c_records, allow_void=allow_void)


def foreign_slice(ty, c_records):
    """[]T / mut []T crossing as pointer plus size_t count (A.1): numbers
    and C-layout records. Not bool: C may store only 0 and 1 in one."""
    if not isinstance(ty, Ty) or ty.name != "slice" or ty.elem is None: return False
    elem = ty.elem
    if c_scalar(elem) and elem.name != "bool": return True
    record = c_records.get(elem.name)
    return record is not None and not elem.args and not record.attrs.get("c_opaque")


def c_pointee(ty, c_records):
    """Opaque, C's char, an opaque handle, a C-layout record, or plain data."""
    if not isinstance(ty, Ty): return False
    if ty.name in C_POINTEE_TYPES and not ty.args: return True
    record = c_records.get(ty.name)
    if record is not None and not ty.args: return True
    return foreign_value_type(ty, c_records)


def valid_c_function_type(ty, c_records):
    if len(ty.args) != 1 or not is_function_type(ty.args[0]): return False
    signature = ty.args[0]
    return (all(foreign_call_type(p, c_records) for p in signature.args)
            and foreign_call_type(signature.elem, c_records, allow_void=True))


def c_function_type(fn):
    """CFn type of a callback definition."""
    from crank_lang.frontend.frontend import function_type
    return Ty(C_FUNCTION_TYPE, args=(function_type(tuple(p.attrs["type"] for p in fn.attrs["params"]), fn.attrs["return"]),))


def c_field_layout(ty, c_records, visiting=()):
    """(size, alignment) under the C rules of a 64-bit native target, or None."""
    return _c_field_layout(ty, c_records, set(visiting), {})


def _c_field_layout(ty, c_records, active, known):
    if ty.name in C_SCALAR_TYPES and not ty.args and ty.elem is None:
        size = _SCALAR_LAYOUT[ty.name]
        return size, size
    if is_c_pointer(ty) or is_c_function(ty): return POINTER_LAYOUT
    if ty.name == "array" and isinstance(ty.size, int) and ty.size > 0:
        element = _c_field_layout(ty.elem, c_records, active, known)
        return element and (element[0] * ty.size, element[1])
    if ty.name in active: return None
    cached = known.get(ty.name)
    if cached is not None: return cached
    record = c_records.get(ty.name)
    if record is None or record.attrs.get("c_opaque"): return None
    active.add(ty.name)
    layout = _c_record_layout(record, c_records, active, known)
    active.remove(ty.name)
    if layout is None: return None
    # Field-specific alignment is applied by the parent after this lookup.
    known[ty.name] = dimensions = layout[:2]
    return dimensions


def c_record_layout(record, c_records, visiting=None):
    """(size, alignment, offsets) of an extern "C" type, fields never reordered."""
    # Reuse completed records only within this layout query. A later
    # editor check may resolve a name to different fields.
    return _c_record_layout(record, c_records, set(visiting or (record.value,)), {})


def _c_record_layout(record, c_records, active, known):
    offset, alignment, offsets = 0, 1, []
    for field in record.children:
        layout = _c_field_layout(field.attrs["type"], c_records, active, known)
        if layout is None: return None
        size, align = layout
        align = max(align, field.attrs.get("align", 1))
        offset = (offset + align - 1) // align * align
        offsets.append(offset)
        offset += size
        alignment = max(alignment, align)
    return (offset + alignment - 1) // alignment * alignment, alignment, offsets


def validate_c_layout(record, c_records):
    """E213: a C-layout record whose layout the checker cannot fix."""
    def reject(message, node=record): raise Fault("E213", message, node.token)
    if record.value in _C_KEYWORDS or record.value.startswith(("uni_", "UNI_")):
        reject(f"Reserved C type name {record.value}")
    from crank_lang.frontend.c_library_names import C_HEADER_MACROS
    if record.value in ("timespec", "tm"): reject(f"struct {record.value} is defined by time.h, which module.c includes")
    if record.value in C_HEADER_MACROS: reject(f"{record.value} is a macro of the C headers, so no struct can have it as a name")
    if record.attrs.get("c_opaque"): return None
    if record.attrs.get("type_params"): reject("extern \"C\" types cannot take type parameters")
    if not record.children: reject(f"extern \"C\" type {record.value} must declare a field, or be an opaque handle")
    names = set()
    for field in record.children:
        if field.value in names: reject(f"Duplicate field {field.value}", field)
        if field.value in _C_KEYWORDS: reject(f"Field {field.value} is a C keyword", field)
        names.add(field.value)
        ty = field.attrs["type"]
        if field.attrs.get("private"): reject("C-layout fields cannot be private", field)
        if ty.name == record.value: reject(f"Recursive by-value field {field.value}", field)
        if c_records.get(ty.name) is not None and c_records[ty.name].attrs.get("c_opaque"):
            reject(f"Opaque handle {ty.name} has no size; hold it behind a pointer", field)
        if not foreign_value_type(ty, c_records):
            reject(f"Field {field.value}: {ty} has no C layout", field)
    layout = c_record_layout(record, c_records)
    if layout is None: reject(f"Recursive by-value field in {record.value}")
    return layout


def validate_callback(fn, c_records):
    """E215: an extern "C" fn with a body is a C-callable callback."""
    def reject(message, node=fn): raise Fault("E215", message, node.token)
    if fn.attrs.get("using"): reject("A callback takes no capability: state travels through user data")
    if fn.attrs.get("constraints") or fn.attrs.get("bounds") or fn.attrs.get("type_params"):
        reject("A callback has no generic parameters or constraints")
    for param in fn.attrs["params"]:
        if param.attrs.get("comptime"): reject("A callback has no comptime parameters", param)
        if param.attrs.get("mutable") or param.attrs.get("readonly"):
            reject("Callback parameters are C values; pass a MutPtr for writes", param)
        if not foreign_call_type(param.attrs["type"], c_records):
            reject(f"Callback parameter {param.value}: {param.attrs['type']} has no C representation", param)
    ret = fn.attrs["return"]
    if ret.name == "error":
        reject("A callback cannot return an error union: a C caller cannot see the failure, so handle it with catch")
    if not foreign_call_type(ret, c_records, allow_void=True):
        reject(f"Callback result {ret} has no C representation")


def _c_name_problem(name):
    """Why module.h cannot declare this name, in C or in C++; None when it can."""
    from crank_lang.frontend.c_library_names import C_HEADER_MACROS, C_HEADER_TYPES
    if not name.isascii() or not name.isidentifier(): return "is not a C name"
    if name in _C_KEYWORDS: return "is a C keyword"
    if name in _CXX_WORDS or name in C_HEADER_MACROS or name in C_HEADER_TYPES:
        return "is a reserved word, macro or type of C or C++, so module.h could not declare it"
    if name.startswith("__") or name[0] == "_" and name[1:2].isupper(): return "is reserved for the C compiler"
    return None


def _c_symbol_problem(name):
    """The same for a function or constant, which shares one namespace with the C library."""
    from crank_lang.frontend.c_library_names import C_LIBRARY_NAMES
    if name in C_LIBRARY_NAMES or name.startswith("pthread_"):
        return "is already a name of the C library, which the runtime and the host program call"
    if name.startswith(("uni_", "UNI_", "u_function_", "crank_")): return "is reserved for the runtime"
    return _c_name_problem(name)


def declared_c_name(name):
    """The name as its module declares it: the loader adds m1__ to the names of imported modules."""
    import re
    return re.sub(r"^m\d+__", "", name)


def c_records_of(functions, c_records):
    """The records that a header needs to declare these functions, those behind pointers included."""
    found = set()
    def visit(ty):
        if not isinstance(ty, Ty): return
        for part in (ty.elem, *ty.args): visit(part)
        if ty.name not in c_records or ty.name in found: return
        found.add(ty.name)
        for field in c_records[ty.name].children: visit(c_field_type(field))
    try:
        for fn in functions:
            for ty in (fn.attrs["return"], *(p.attrs["type"] for p in fn.attrs["params"])): visit(ty)
    finally:
        visit = None  # its own closure cell would keep the records until a full collection
    return {name: record for name, record in c_records.items() if name in found}


def validate_header_names(functions, foreign_symbols, records, library):
    """E325: each name in module.h means one thing in C and in C++. Yields one diagnostic a name."""
    def fault(message, node, hint=""): return Fault("E325", message, node.token, hint).diagnostic
    tags, symbols = {}, {symbol: (f"the import {symbol}", fn) for symbol, (_, fn) in foreign_symbols.items()}
    def claim(names, name, what, node, problem, hint):
        why = problem(name)
        if why: return [fault(f"{what} has the C name {name}, which {why}", node, hint)]
        first = names.setdefault(name, (what, node))
        if first[1] is node and first[0] == what: return []
        return [fault(f"{what} has the C name {name}, which {first[0]} has too", node, hint)]
    if functions:
        yield from claim(symbols, f"{library}_on_trap", "the trap hook", functions[0], _c_symbol_problem,
                         f"The trap hook starts with the library name, {library}: pass --library-name, or rename the function.")
    for name, enum in c_error_enums(functions, records, library).items():
        shown = declared_c_name(enum.value)
        hint = f"The C names of an error enum start with the library name, {library}: pass --library-name, or rename the enum or the code."
        yield from claim(tags, name, f"the error enum {shown}", enum, _c_symbol_problem, hint)
        yield from claim(symbols, f"{name}_success", f"code 0 of {shown}", enum, _c_symbol_problem, hint)
        yield from claim(symbols, f"{name}_message", f"the message function of {shown}", enum, _c_symbol_problem, hint)
        for variant in enum.children:
            yield from claim(symbols, f"{name}_{variant.value}", f"{shown}.{variant.value}", variant, _c_symbol_problem, hint)
    for fn in functions:
        symbol = fn.attrs["c_export"]
        if symbol in symbols and symbol not in foreign_symbols:
            yield fault(f"C symbol {symbol} is also {symbols[symbol][0]}", fn, "Give the function another name.")
    c_records = c_layout_records(records)
    for record, first in clashing_c_records(functions, c_records):
        name = declared_c_name(record.value)
        yield fault(f"the record {name} has the C name {name}, which another record in {first.token.file}:{first.token.line} has too", record,
                    "module.h has one struct of a name: rename one record, or declare the same fields in both.")
    for record in c_records_of(functions, c_records).values():
        name = declared_c_name(record.value)
        hint = "A C export needs this record in module.h. Give it another name, or pass a record of your own."
        what = f"the record {name}"
        from crank_lang.frontend.c_library_names import C_HEADER_STRUCTS
        why = _c_name_problem(name) or (name in C_HEADER_STRUCTS and "a C header already defines") or None
        if why == "a C header already defines": yield fault(f"{what} has the C name struct {name}, which {why}", record, hint)
        elif why: yield fault(f"{what} has the C name {name}, which {why}", record, hint)
        else:
            first = tags.setdefault(name, (what, record))
            if first[1].kind == "enum": yield fault(f"{what} has the C name {name}, which {first[0]} has too", record, hint)
        for field in record.children:
            why = _c_name_problem(field.value)
            if why: yield fault(f"field {name}.{field.value} has a name that {why}", field, hint)


def validate_import_records(functions, records):
    """E325: module.imports.h cannot define two structs of one name."""
    for record, first in clashing_c_records(functions, c_layout_records(records)):
        name = declared_c_name(record.value)
        yield Fault("E325", f"C imports need two different records named {name}, the other one in {first.token.file}:{first.token.line}", record.token,
                    "module.imports.h has one struct of a name: rename one record, or declare the same fields in both.").diagnostic


def clashing_c_records(functions, c_records):
    """(record, an earlier one) for each pair that one header would define differently.

    Modules may each declare a C struct for themselves: equal fields are one
    definition, and an opaque handle agrees with any.
    """
    def fields(record):
        return [(f.value, declared_c_type(str(c_field_type(f))), _alignas(f, c_records)) for f in record.children]
    defined = {}
    for record in c_records_of(functions, c_records).values():
        if record.attrs.get("c_opaque"): continue
        first = defined.setdefault(declared_c_name(record.value), record)
        if first is not record and fields(first) != fields(record): yield record, first


def declared_c_type(text):
    """The text of a type or C declaration with the names that the modules declare."""
    import re
    return re.sub(r"\bm\d+__", "", text)


def c_field_type(field):
    """The declared type of a field: lowering makes a pointer an address word in a program without C imports."""
    return field.attrs.get("c_type", field.attrs["type"])


def validate_c_export(fn, c_records):
    """E325: the signature of an export extern "C" fn must have a C spelling that needs no unsafe body."""
    def reject(message, node=fn, hint=""): raise Fault("E325", message, node.token, hint)
    symbol = fn.attrs["c_export"]
    if (not symbol.isascii() or symbol in _C_KEYWORDS or symbol == "main" or not symbol[0].isalpha()
            or symbol in ("memory", "trap_report") or symbol.startswith(("uni_", "UNI_", "u_function_", "crank_"))):
        reject(f"Reserved or invalid C symbol {symbol}" + (": a C keyword" if symbol in _C_KEYWORDS else ""))
    problem = _c_symbol_problem(symbol)
    if problem: reject(f"C symbol {symbol} {problem}", hint=f"Give the function another name, such as my_{symbol}.")
    if fn.attrs.get("using") or fn.attrs.get("constraints") or fn.attrs.get("bounds") or fn.attrs.get("mut_return"):
        reject("A C export has no using, where clause or mut result")
    def by_value(ty):
        record = c_records.get(ty.name)
        return c_scalar(ty) or record is not None and not record.attrs.get("c_opaque")
    for param in fn.attrs["params"]:
        ty = param.attrs["type"]
        if param.attrs.get("comptime"): reject("A C export has no comptime parameters", param)
        if param.attrs.get("readonly") or not (
                foreign_slice(ty, c_records) or by_value(ty) and not param.attrs.get("mutable")):
            reject(f"C export parameter {param.value}: {'mut ' if param.attrs.get('mutable') else ''}{ty} has no C form", param,
                   'Take numbers, bool, an extern "C" type by value, or a []T or mut []T of numbers or such records.')
    ret = fn.attrs["return"]
    if ret.name == "error": ret = ret.elem
    if ret != VOID and not by_value(ret):
        reject(f"C export result {ret} has no C form", fn, "Return void, a number, bool or an extern \"C\" type, alone or as "
               "E!T with an error enum; write larger results into a mut []T.")


def c_error_enums(functions, records, library):
    """C name -> error enum, for each error enum that some C export returns.

    The name starts with the library, the name of the root file, so two
    libraries in one program may each have an Error of their own. The codes are the positions of the variants, from 1, which is also what the
    backends store; 0 is success.
    """
    found = {}
    for fn in functions:
        ret = fn.attrs["return"]
        if ret.name != "error" or ret.size.name not in records: continue
        enum = records[ret.size.name]
        name = declared_c_name(enum.value)
        if found.setdefault(f"{library}_{name}", enum) is not enum:
            raise Fault("E325", f"C exports return two error enums named {name}", fn.token,
                        "C has one name for both: declare an error enum of another name that includes one of them.")
    return found


def validate_library_name(name):
    problem = "is not a C name" if not name[:1].isalpha() or name == "main" else _c_symbol_problem(name)
    if problem: raise ValueError(f"E325: --library-name {name} {problem}")


def c_library_name(path):
    """The name of a library in C: the root file without its extension, _ for a character that C does not allow."""
    import re
    from pathlib import Path
    return re.sub(r"[^A-Za-z0-9_]", "_", Path(path).stem)


UNKNOWN_ERROR = "unknown error"  # the message of a number that is no code


def c_error_function(error, c_string):
    """The C definition of LIBRARY_ENUM_message, native and Wasm."""
    name, messages = error.c_name, error.messages
    return "\n".join([
        "#ifdef __wasm__", f'__attribute__((export_name("{name}_message")))', "#endif",
        f"const char *{name}_message(int32_t code) {{", f"    static const char *const messages[] = {{{', '.join(map(c_string, messages))}}};",
        f"    return code >= 0 && code < {len(messages)} ? messages[code] : {c_string(UNKNOWN_ERROR)};", "}"])


def parse_extern_type(parser, t):
    """extern "C" type Name { field: T, ... }  or  extern "C" type Name;"""
    parser.expect("type")
    name = parser.ident().text
    if parser.accept(";"):
        return Node("type", t, name, [], {"c_layout": True, "c_opaque": True})
    parser.expect("{")
    fields = []
    from crank_lang.frontend.field_alignment import parse_field_alignment
    while not parser.accept("}"):
        alignment = parse_field_alignment(parser, "type")
        f = parser.ident(); parser.expect(":")
        mutable = bool(parser.accept("mut"))
        fields.append(Node("field", f, f.text, attrs={"type": parser.typ(), "mutable": mutable, "private": False}))
        if alignment is not None: fields[-1].attrs["align"] = alignment
        parser.accept(","); parser.accept(";")
    return Node("type", t, name, fields, {"c_layout": True})


def c_type_name(ty, c_records):
    """The C spelling of a foreign type (used by prototypes and struct bodies)."""
    if ty == VOID: return "void"
    if ty.name in C_SCALAR_TYPES: return C_SCALAR_TYPES[ty.name]
    if is_c_pointer(ty):
        pointee = ty.args[0]
        const = "" if ty.name in WRITABLE_POINTER_TYPES else "const "
        inner = C_POINTEE_TYPES.get(pointee.name) or c_type_name(pointee, c_records)
        # For a read-only pointer slot, qualify the slot's star, not its target.
        if const and is_c_pointer(pointee): return f"{inner} const *"
        return f"{const}{inner} *"
    if is_c_function(ty):
        signature = ty.args[0]
        params = ", ".join(c_type_name(p, c_records) for p in signature.args) or "void"
        return f"{c_type_name(signature.elem, c_records)} (*)({params})"
    if c_records is None or ty.name in c_records: return f"struct {ty.name}"
    raise Fault("E213", f"{ty} has no C spelling", None)


def resolve_long_long(fn):
    """Give each c.LongLong parameter and result of an import its Crank type; c_type keeps the C spelling."""
    if fn.attrs.get("callback"): return
    for node, key in (*((parameter, "type") for parameter in fn.attrs["params"]), (fn, "return")):
        if node.attrs[key].name in C_LONG_LONG_TYPES:
            name, node.attrs["c_type"] = C_LONG_LONG_TYPES[node.attrs[key].name]
            node.attrs[key] = Ty(name)


def foreign_prototype(fn, name, argument_names=()):
    """The C prototype of an import, callback or export, under name; a slice is a pointer and a size_t count.

    argument_names, when given, names every C parameter in order.
    """
    parameters = []
    for parameter in fn.attrs["params"]:
        ty = parameter.attrs["type"]
        if ty.name == "slice":
            element = c_type_name(ty.elem, None)
            parameters += [f"{element} *" if parameter.attrs["mutable"] else f"const {element} *", "size_t"]
        else: parameters.append(parameter.attrs.get("c_type") or c_type_name(ty, None))
    result = fn.attrs["return"]
    if result.name == "error":  # exports only: a code, and the value through a last pointer
        if result.elem != VOID: parameters.append(f"{c_type_name(result.elem, None)} *")
        result = Ty("i32")
    if argument_names:
        parameters = [f"{ty}{'' if ty.endswith('*') else ' '}{argument}" for ty, argument in zip(parameters, argument_names, strict=True)]
    return f"{fn.attrs.get('c_type') or c_type_name(result, None)} {name}({', '.join(parameters) or 'void'})"


def import_name(fn):
    """The private name that generated C calls an import by.

    The runtime in the same unit includes libc headers, which declare strlen or
    qsort themselves, perhaps with a compatible type that is spelled in another
    way. Under its own name an import cannot disagree with them; only
    --foreign-header compares the two. A callback is defined here, as itself.
    """
    symbol = fn.attrs["c_symbol"]
    return symbol if fn.attrs.get("callback") else "uni_import_" + symbol


def import_declarations(functions):
    """Deduplicate by C name. An asm label needs the target's C symbol prefix
    explicitly, even when the generated source is compiled on another host."""
    declarations = {}
    for fn in functions:
        symbol, name = fn.attrs["c_symbol"], import_name(fn)
        label = "" if name == symbol else f' __asm__(UNI_IMPORT_TEXT(__USER_LABEL_PREFIX__) "{symbol}")'
        declaration = f"extern {foreign_prototype(fn, name)}{label};"
        if name != symbol and not _c_symbol_problem(symbol):
            # Darwin asm labels give LLVM a verbatim "_foo" while a normal C
            # definition is "foo" in IR. ld64.lld can discard the latter as
            # unused during full LTO. Let Clang mangle both sides alike when
            # the C spelling is free, keeping private labels for libc imports.
            declaration = (f"#if defined(__APPLE__) && defined(__MACH__) && !defined({symbol})\n"
                           f"#define {name} {symbol}\n"
                           f"extern {foreign_prototype(fn, symbol)};\n"
                           f"#else\n{declaration}\n#endif")
        declarations[name] = declaration
    return ("#define UNI_IMPORT_TEXT_OF(prefix) #prefix\n"
            "#define UNI_IMPORT_TEXT(prefix) UNI_IMPORT_TEXT_OF(prefix)\n"
            + "\n".join(declarations.values()) + "\n"
            "#undef UNI_IMPORT_TEXT\n#undef UNI_IMPORT_TEXT_OF\n")


def callback_wrapper(fn, inner_symbol):
    """C definition of a callback: the C symbol enters only from inside a foreign call.

    uni_foreign_depth is the per-thread count of foreign calls this runtime is
    inside. Entry requires it above zero on the calling thread, so a call from
    another thread or after the runtime returned traps. The depth is saved and
    cleared for the callback body, so guest code may make its own foreign calls
    and a nested callback needs a nested foreign call, then restored for the C
    caller (docs/design/interop-design.md 1.5, A.3).
    """
    params = fn.attrs["params"]
    declarators = ", ".join(c_declarator(p.attrs["type"], f"a{i}", None) for i, p in enumerate(params)) or "void"
    arguments = ", ".join(f"a{i}" for i in range(len(params)))
    ret = fn.attrs["return"]
    lines = [f"{c_type_name(ret, None)} {fn.attrs['c_symbol']}({declarators}) {{",
             "    if (uni_foreign_depth == 0) uni_trap();",
             "    unsigned uni_saved_foreign_depth = uni_foreign_depth;",
             "    uni_foreign_depth = 0;"]
    if ret == VOID:
        lines += [f"    {inner_symbol}({arguments});", "    uni_foreign_depth = uni_saved_foreign_depth;", "}"]
    else:
        lines += [f"    {c_type_name(ret, None)} result = {inner_symbol}({arguments});",
                  "    uni_foreign_depth = uni_saved_foreign_depth;", "    return result;", "}"]
    return "\n".join(lines)


_CXX_WORDS = frozenset("alignas alignof and asm bool catch class concept consteval constexpr constinit const_cast co_await "
                       "co_return co_yield decltype delete dynamic_cast explicit export false friend mutable namespace new "
                       "noexcept not nullptr operator or private protected public reinterpret_cast requires static_assert "
                       "static_cast template this thread_local throw true try typeid typename typeof using virtual wchar_t "
                       "xor NULL EOF errno stdin stdout stderr linux unix size_t "
                       "int8_t int16_t int32_t int64_t uint8_t uint16_t uint32_t uint64_t".split())


def _c_and_cxx(declaration):
    """For a header: C++ has no _Bool, and stdbool.h makes bool work in both; records have their declared names."""
    import re
    return re.sub(r"\b_Bool\b", "bool", declared_c_type(declaration))


def export_parameter_names(function):
    """The C parameter names of an export in a header; the count of a slice is named after it, the place of a result out."""
    names, wanted = [], []
    for param in function.params: wanted += [param.name, param.name + "_len"][:2 if param.type.name == "slice" else 1]
    if function.returns.name == "error" and function.returns.elem != VOID: wanted.append("out")
    for name in wanted:
        if name.startswith("_"): name = "a" + name
        while name in names or _c_name_problem(name): name += "_"
        names.append(name)
    return names


def export_prototype(function, names=None):
    """The C prototype of an export of the surface: its declaration in module.h, or with names the head of its definition."""
    parameters = []
    for param in function.params:
        if param.type.name == "slice":
            element = c_type_name(param.type.elem, None)
            parameters += [f"{element} *" if param.mutable else f"const {element} *", "size_t"]
        else: parameters.append(param.c_type or c_type_name(param.type, None))
    result = function.returns
    if result.name == "error":  # a code, and the value through a last pointer
        if result.elem != VOID: parameters.append(f"{c_type_name(result.elem, None)} *")
        result = Ty("i32")
    parameters = [f"{ty}{'' if ty.endswith('*') else ' '}{argument}"
                  for ty, argument in zip(parameters, export_parameter_names(function) if names is None else names, strict=True)]
    prototype = f"{function.c_result or c_type_name(result, None)} {function.symbol}({', '.join(parameters) or 'void'})"
    return _c_and_cxx(prototype) + ";" if names is None else prototype


def c_trap_hook_prototype(library):
    """The C function with which the host of a native library takes the report of a trap."""
    return f"void {library}_on_trap(void (*hook)(const char *report))"


def c_export_wrapper(function, call, slice_type, guard, trap):
    """C definition of an export of the surface: checks what a C caller can get wrong, then calls the Crank function.

    call gives the C call for an argument list, slice_type the emitted struct of a
    type and trap the statement for a message; without trap the addresses are not checked.
    """
    names, arguments, checks = [], [], []
    for i, param in enumerate(function.params):
        names.append(f"a{i}")
        if param.type.name != "slice":
            arguments.append(f"a{i}")
            continue
        names.append(f"n{i}")
        if trap: checks.append(f"    if (!a{i} && n{i}) {trap(null_slice(param.name))};")
        arguments.append(f"({slice_type(param.type)}){{(void *)a{i}, n{i}}}")
    if function.fallible and function.value != VOID:
        names.append("out")
        if trap: checks.append(f"    if (!out) {trap(null_record('the result'))};")
    return "\n".join([export_prototype(function, names) + " {",
                      *([f"    {guard}"] if guard else []), *checks,
                      *_export_call(function, call(", ".join(arguments)), slice_type), "}"])


def _export_call(function, call, spelling):
    """Call the Crank function and hand its result to C; an error leaves *out alone."""
    ret = function.returns
    if ret.name != "error": return [f"    {'' if ret == VOID else 'return '}{call};"]
    return [f"    {spelling(ret)} result = {call};", "    if (result.failed) return (int32_t)result.failed;",
            *(["    *out = result.value;"] if ret.elem != VOID else []), "    return 0;"]


def null_slice(name): return f"{name} is null but its length is not 0"


def null_record(name): return f"the pointer for {name} is null"


def wasm_export_uses_memory(function):
    """Whether the Wasm signature of an export has an address, so that its host must place bytes in memory."""
    if function.fallible and function.value != VOID: return True
    return any(ty != VOID and ty.name not in C_SCALAR_TYPES for ty in (function.value, *(param.type for param in function.params)))


def wasm_export_wrapper(function, call, slice_type, trap):
    """The same entry point for a Wasm host (HOST-ABI.md, "C exports").

    A record crosses as an address, a record result through a leading one, and
    usize stays 64 bits wide while addresses and counts have 32.
    """
    def spelling(ty): return "uint64_t" if ty.name == "usize" else c_type_name(ty, None)
    parameters, arguments, checks = [], [], []
    for i, param in enumerate(function.params):
        ty, const = param.type, "" if param.mutable else "const "
        if ty.name == "slice":
            parameters += [f"{const}{spelling(ty.elem)} *a{i}", f"uint32_t n{i}"]
            if trap: checks.append(f"    if (!a{i} && n{i}) {trap(null_slice(param.name))};")
            arguments.append(f"({slice_type(ty)}){{(void *)a{i}, n{i}}}")
        elif ty.name in C_SCALAR_TYPES:
            parameters.append(f"{spelling(ty)} a{i}")
            arguments.append(f"a{i}")
        else:
            parameters.append(f"const {spelling(ty)} *a{i}")
            if trap: checks.append(f"    if (!a{i}) {trap(null_record(param.name))};")
            arguments.append(f"*a{i}")
    result, body = function.returns, _export_call(function, call(", ".join(arguments)), slice_type)
    if result.name == "error":
        if result.elem != VOID:
            parameters.append(f"{spelling(result.elem)} *out")
            if trap: checks.append(f"    if (!out) {trap(null_record('the result'))};")
        result = Ty("i32")
    elif result != VOID and result.name not in C_SCALAR_TYPES:
        parameters.insert(0, f"{spelling(result)} *r")
        if trap: checks.insert(0, f"    if (!r) {trap(null_record('the result'))};")
        result, body = VOID, [f"    *r = {call(', '.join(arguments))};"]
    return "\n".join([f'__attribute__((export_name("{function.symbol}")))',
                      f"{spelling(result)} uni_export_{function.symbol}({', '.join(parameters) or 'void'}) {{", *checks, *body, "}"])


def component_export_wrapper(fn, call, c_type, export, records):
    """The entry point of a --component build (backends/shared/wasm_component.py has the rules of the canonical ABI).

    A record arrives as its fields. A list is the caller's allocation from
    cabi_realloc, released after the call. A result of more than one core
    value is written to static storage, whose address is the result.

    There are no R012 checks of addresses as in wasm_export_wrapper: the only
    address a component host passes is the one cabi_realloc gave it, which
    traps instead of returning null, and records and results use no address
    of the host.
    """
    from crank_lang.backends.shared.wasm_component import discriminant_size, result_in_memory
    def spelling(ty): return "uint64_t" if ty.name == "usize" else c_type_name(ty, None)
    parameters, releases = [], []
    def flat(ty, name):
        if ty.name == "slice":
            parameters.extend([f"{spelling(ty.elem)} *{name}", f"uint32_t {name}n"])
            releases.append(f"    if ({name}n) uni_release((void *){name});")
            return f"({c_type(ty)}){{(void *){name}, {name}n}}"
        if ty.name in C_SCALAR_TYPES:
            parameters.append(f"{spelling(ty)} {name}")
            return name
        fields = [flat(field.attrs["type"], f"{name}_{i}") for i, field in enumerate(records[ty.name].children)]
        return f"({spelling(ty)}){{{', '.join(fields)}}}"
    def only_number(ty, path="result"):
        """The one number of a record that is returned as a value."""
        while ty.name not in C_SCALAR_TYPES:
            field, = records[ty.name].children
            ty, path = field.attrs["type"], f"{path}.f_{field.value}"
        return ty, path
    try: arguments = [flat(param.attrs["type"], f"a{i}") for i, param in enumerate(fn.attrs["params"])]
    finally: flat = None  # its own closure cell would keep the records until a full collection
    result, called = fn.attrs["return"], call(", ".join(arguments))
    if result.name == "error":
        code = f"uint{8 * discriminant_size(len(export.result.error.labels))}_t"
        value = [] if result.elem == VOID else [f"{spelling(result.elem)} ok;"]
        # The case of a result is 0 for the value and 1 for the error, whose own case is the code minus 1.
        returns, body = "void *", [
            f"    static struct {{ uint8_t failed; union {{ {' '.join([*value, f'{code} error;'])} }} payload; }} area;",
            f"    {c_type(result)} result = {called};", *releases, "    area.failed = result.failed != 0;",
            f"    if (result.failed) area.payload.error = ({code})(result.failed - 1);",
            *(["    else area.payload.ok = result.value;"] if value else []), "    return &area;"]
    elif result == VOID: returns, body = "void", [f"    {called};", *releases]
    elif result.name in C_SCALAR_TYPES:
        returns, body = spelling(result), [f"    {spelling(result)} result = {called};", *releases, "    return result;"]
    elif result_in_memory(export):
        returns, body = "void *", [f"    static {spelling(result)} area;", f"    area = {called};", *releases, "    return &area;"]
    else:
        number, path = only_number(result)
        returns, body = spelling(number), [f"    {spelling(result)} result = {called};", *releases, f"    return {path};"]
    symbol = fn.attrs["c_export"]
    return "\n".join([f'__attribute__((export_name("{symbol}")))',
                      f"{returns} uni_component_{symbol}({', '.join(parameters) or 'void'}) {{", *body, "}"])


# What the host of a component calls to place a list. The address of no bytes
# is any aligned one, and nothing frees it.
COMPONENT_REALLOC = """__attribute__((export_name("cabi_realloc")))
void *uni_component_realloc(void *old, uint32_t old_size, uint32_t alignment, uint32_t size) {
    if (!size) return (void *)(uintptr_t)alignment;
    unsigned char *address = uni_allocate(size);
    if (!address || ((uintptr_t)address & (alignment - 1))) __builtin_trap();
    if (old_size) {
        for (uint32_t i = 0; i < old_size && i < size; i++) address[i] = ((unsigned char *)old)[i];
        uni_release(old);
    }
    return address;
}"""


# The host's way to place arguments: the guest allocator owns the memory, so a
# host that grew the memory itself would meet the next guest allocation there.
WASM_EXPORT_ALLOCATOR = """__attribute__((export_name("crank_alloc"))) void *uni_export_alloc(uint32_t size) { return uni_allocate(size); }
__attribute__((export_name("crank_free"))) void uni_export_free(void *address) { uni_release(address); }"""


def c_declarator(ty, name, c_records):
    """A C declaration of name with type ty; function pointers wrap the name."""
    if ty.name == "array": return c_declarator(ty.elem, f"{name}[{ty.size}]", c_records)
    spelling = c_type_name(ty, c_records)
    if is_c_function(ty): return spelling.replace("(*)", f"(*{name})", 1)
    return f"{spelling} {name}" if not spelling.endswith("*") else f"{spelling}{name}"


def _define_once(line):
    """Let a C file include two headers with this definition; a different one of the same name stays an error."""
    from hashlib import sha256
    guard = "CRANK_DEFINED_" + sha256(line.encode()).hexdigest()[:16].upper()
    return f"#ifndef {guard}\n#define {guard}\n{line}\n#endif"


def c_header_records(c_records):
    """The structs as module.h and module.imports.h declare them, for C and C++."""
    lines = []
    for name, record, forward in _in_definition_order(c_records):
        lines += [_c_and_cxx(f"struct {other};") for other in forward]
        lines += [_c_and_cxx(f"struct {name};")] if record.attrs.get("c_opaque") else c_header_definition(name, record, c_records, c_records)
    return list(dict.fromkeys(lines))


def c_header_definition(name, record, declared, c_records):
    """The lines that define one struct in a header for C and C++; declared holds the records its fields may name."""
    aligned = [_alignas(f, c_records) for f in record.children]
    body = " ".join(a.replace("_Alignas", "CRANK_ALIGNAS") + c_declarator(c_field_type(f), f.value, declared) + ";"
                    for a, f in zip(aligned, record.children))
    definition = _c_and_cxx(f"struct {name} {{ {body} }};")
    if not any(aligned): return [_define_once(definition)]
    # A raised alignment is the one layout fact a hand-written mirror easily
    # misses, so the header checks it in both languages.
    size, alignment, _ = c_record_layout(record, c_records)
    name = declared_c_name(name)
    definition += ("\n#ifdef __cplusplus\n"
                   f"static_assert(sizeof(struct {name}) == {size} && alignof(struct {name}) == {alignment}, \"{name} layout\");"
                   "\n#else\n"
                   f"_Static_assert(sizeof(struct {name}) == {size} && _Alignof(struct {name}) == {alignment}, \"{name} layout\");"
                   "\n#endif")
    return [_ALIGNAS_MACRO, _define_once(definition)]


# align(N) in a header that C and C++ both read.
_ALIGNAS_MACRO = ("#ifndef CRANK_ALIGNAS\n#ifdef __cplusplus\n#define CRANK_ALIGNAS(n) alignas(n)\n"
                  "#else\n#define CRANK_ALIGNAS(n) _Alignas(n)\n#endif\n#endif")


def c_ordered_records(records):
    """The C-layout records, each after the ones it holds by value."""
    c_records, ordered = c_layout_records(records), {}
    def add(name):
        if name in ordered or name not in c_records: return
        for field in c_records[name].children:
            ty = field.attrs["type"]
            while ty.name == "array": ty = ty.elem
            add(ty.name)
        ordered[name] = c_records[name]
    try:
        for name in c_records: add(name)
    finally:
        add = None  # its own closure cell would keep the records until a full collection
    return ordered


def _in_definition_order(c_records):
    """(name, record, records to declare before it: C scopes a struct first named in a parameter list to that list)."""
    known = set()
    for name, record in c_records.items():
        forward = []
        def visit(ty):
            if not isinstance(ty, Ty): return
            for part in (ty.elem, *ty.args): visit(part)
            if ty.name in c_records and ty.name not in known and ty.name != name:
                known.add(ty.name)
                forward.append(ty.name)
        try:
            if not record.attrs.get("c_opaque"):
                for field in record.children:
                    if "CFn" in str(c_field_type(field)): visit(c_field_type(field))
        finally:
            visit = None  # its own closure cell would keep the records until a full collection
        known.add(name)
        yield name, record, forward


def c_array_names(c_records):
    """The array types of C record fields -> the struct that generated code holds each one in, inner ones first."""
    names = {}
    def add(ty):
        nested = []
        while ty.name == "array":
            nested.append(ty)
            ty = ty.elem
        for ty in reversed(nested): names.setdefault(ty, f"uni_c_array_{len(names)}")
    for record in c_records.values():
        for field in record.children: add(field.attrs["type"])
    return names


def _holds_bool(ty, records, seen=()):
    if not isinstance(ty, Ty): return False
    if ty.name == "bool": return True
    if any(_holds_bool(part, records, seen) for part in (ty.elem, *ty.args)): return True
    record = records.get(ty.name)
    return (record is not None and ty.name not in seen
            and any(_holds_bool(f.attrs.get("type"), records, (*seen, ty.name)) for f in record.children))


def reads_c_bools(ir):
    """Whether C may have written a bool that this program reads from memory.

    Such a byte can hold more than 0 and 1, so the compiled backends then read
    every bool as "not 0". That memory is a field of a C record, or any bool
    whose address C has got; a program that calls no C keeps its plain loads.
    """
    def holds(ty): return _holds_bool(ty, ir.records)
    if any(holds(f.attrs["type"]) for r in c_layout_records(ir.records).values() for f in r.children): return True
    if not ir.foreign_functions: return False
    if any(p.attrs.get("mutable") and holds(p.attrs["type"]) for fn in ir.foreign_functions.values() for p in fn.attrs["params"]): return True
    pending = [*ir.functions.values(), *ir.tests]
    while pending:
        node = pending.pop()
        if any(node.attrs.get(operation) for operation in ("c_slice_from", "c_pointer_of", "c_cast")):
            if holds(node.attrs["type"]) or holds(node.children[0].attrs.get("resolved")): return True
        pending += expression_children(node)
        pending += [*(node.attrs.get("body") or ()), *(node.attrs.get("else") or ())]
    return False


def c_struct_definitions(c_records, array_names):
    """The structs as generated code reads them, plus layout asserts.

    A field has its backend spelling f_<name>, as in every record, so its name
    in C may be anything, f_ names and macros included. The backend holds an
    array in a struct, defined before the first record that has it; the
    asserts show that the layout is still the declared one.
    """
    lines, defined = [], set()
    def held(ty, name):
        # A bool is a byte, as in every other place of the backend, so its address fits there.
        if ty.name == "bool": return f"unsigned char {name}"
        # Match C size_t storage on 64-bit targets and retain 64 bits on wasm32.
        if ty.name == "usize": return f"{INTEGER_TYPES[ty.name].c_name} {name}"
        return f"{array_names[ty]} {name}" if ty.name == "array" else c_declarator(ty, name, c_records)
    def define(ty):
        nested = []
        while ty.name == "array" and ty not in defined:
            nested.append(ty)
            ty = ty.elem
        for ty in reversed(nested):
            defined.add(ty)
            lines.append(f"typedef struct {{ {held(ty.elem, f'data[{ty.size}]')}; }} {array_names[ty]};")
    for name, record, forward in _in_definition_order(c_records):
        lines += [f"struct {other};" for other in forward]
        if record.attrs.get("c_opaque"):
            lines.append(f"struct {name};")
            continue
        fields = []
        for field in record.children:
            ty = field.attrs["type"]
            define(ty)
            fields.append(_alignas(field, c_records) + held(ty, "f_" + field.value) + ";")
        lines.append(f"struct {name} {{ {' '.join(fields)} }};")
        lines.extend(c_layout_asserts(name, record, c_records, "f_"))
    return lines


def _alignas(field, c_records):
    """_Alignas of an align(N) field when N is above the type's own C alignment, which C may not lower."""
    alignment = field.attrs.get("align", 1)
    if alignment == 1: return ""
    natural = c_field_layout(field.attrs["type"], c_records)
    return f"_Alignas({alignment}) " if natural and alignment > natural[1] else ""


def c_layout_asserts(name, record, c_records, prefix=""):
    """sizeof/_Alignof/offsetof asserts; prefix is what the struct has before each declared field name (A.1).

    They hold against the generated struct and, in the --foreign-header
    probe, against the C header's own definition of the same tag.
    """
    layout = c_record_layout(record, c_records)
    if layout is None: return []
    size, alignment, offsets = layout
    lines = [f"_Static_assert(sizeof(struct {name}) == {size}, \"{name} size\");",
             f"_Static_assert(_Alignof(struct {name}) == {alignment}, \"{name} alignment\");"]
    for field, offset in zip(record.children, offsets):
        lines.append(f"_Static_assert(offsetof(struct {name}, {prefix}{field.value}) == {offset}, \"{name}.{field.value} offset\");")
    return lines


def c_field_type_asserts(name, record, c_records):
    """One assert per field that the header gives it this type: int32_t and float have one size."""
    lines = []
    for field in record.children:
        pointer = c_declarator(c_field_type(field), "(*)", c_records)
        lines.append(f'_Static_assert(_Generic(&((struct {name} *)0)->{field.value}, {pointer}: 1, default: 0), "{name}.{field.value} type");')
    return lines


def foreign_header_probe(declarations, c_records, headers, *, untagged=()):
    """C source that checks Crank's declarations against the user's headers.

    The headers define the structs, so only the prototypes and asserts remain: a
    prototype that disagrees is a conflicting declaration, a field or layout that
    disagrees fails its named assert (docs/design/interop-design.md 1, A.1).
    """
    from pathlib import Path
    lines = ["#include <stdbool.h>", "#include <stddef.h>", "#include <stdint.h>"]
    lines += [f'#include "{Path(header).resolve()}"' for header in headers]
    checks = []
    for name, record in c_records.items():
        if record.attrs.get("c_opaque"): continue
        checks += c_layout_asserts(name, record, c_records) + c_field_type_asserts(name, record, c_records)
    # Loader prefixes belong to type names, never to the supplied include paths.
    body = declared_c_type("\n".join([*checks, *declarations]))
    if untagged:
        import re
        body = re.sub(rf"\bstruct ({'|'.join(sorted(untagged))})\b", r"\1", body)
    return "\n".join([*lines, body]) + "\n"


_TYPOGRAPHIC_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
# A struct tag that the headers do not define, as Clang and GCC each report it.
_UNDEFINED_STRUCT = r"(?:incomplete (?:definition of )?type|invalid use of undefined type) 'struct (\w+)'"


def _plain_quotes(diagnostics):
    """Compiler output with ASCII quotes: GCC writes ‘name’ in a UTF-8 locale, Clang 'name'."""
    return diagnostics.translate(_TYPOGRAPHIC_QUOTES)


def foreign_header_mismatches(diagnostics):
    """Readable mismatches from the probe's compiler output, one per error; Clang's wording or GCC's."""
    import re
    found = []
    for line in _plain_quotes(diagnostics).splitlines():
        if "error:" not in line: continue
        message = line.split("error:", 1)[1].strip()
        assertion = re.search(r'"?([A-Za-z_]\w*)(?:\.([A-Za-z_]\w*))? (size|alignment|offset|type)"?$', message)
        member = re.search(r"no member named '(?P<field>\w+)' in '(?:struct )?(?P<record>\w+)'", message)
        # GCC names the struct first.
        member = member or re.search(r"'(?:struct )?(?P<record>\w+)' has no member named '(?P<field>\w+)'", message)
        missing = re.search(_UNDEFINED_STRUCT, message)
        conflict = re.search(r"conflicting types for '(\w+)'", message)
        if "static assert" in message and assertion:
            record, field, what = assertion.groups()
            found.append(f"{record}.{field} {what} differs from the header" if field else f"{record} {what} differs from the header")
        elif missing:
            found.append(f"struct {missing.group(1)} is not defined in the header")
        elif member:
            found.append(f"{member['record']}.{member['field']} is not a field of the header's struct {member['record']}")
        elif conflict:
            found.append(f"{conflict.group(1)} is declared with a different signature in the header")
        else:
            found.append(message)
    return list(dict.fromkeys(found))


def run_foreign_header_probe(compiler, declarations, c_records, headers, directory):
    """Compile the probe; a mismatch is E213 naming the record field or function."""
    import subprocess
    from pathlib import Path
    probe = Path(directory) / "foreign-header-probe.c"
    import re
    text = foreign_header_probe(declarations, c_records, headers)
    def compiled(source):
        probe.write_text(source)
        return subprocess.run([compiler, "-std=c11", "-fsyntax-only", "-Wno-unused", str(probe)], capture_output=True, text=True)
    result = compiled(text)
    if result.returncode == 0: return
    mismatches = foreign_header_mismatches(result.stderr) or [result.stderr.strip()]
    # "typedef struct { ... } Name;" gives C no tag "struct Name". The layout is the same, so such a
    # record is compared under its typedef name; a name that is no typedef either stays "not defined".
    tags = {declared_c_name(name) for name in c_records}
    untagged = set(re.findall(_UNDEFINED_STRUCT, _plain_quotes(result.stderr))) & tags
    if untagged:
        again = compiled(foreign_header_probe(declarations, c_records, headers, untagged=untagged))
        if again.returncode == 0: return
        # Clang: "use of undeclared identifier 'Name'"; GCC: "'Name' undeclared".
        if not re.search(r"unknown type name|undeclared identifier|'\w+' undeclared", _plain_quotes(again.stderr)):
            mismatches = foreign_header_mismatches(again.stderr) or [again.stderr.strip()]
    raise ValueError("error[E213]: generated C declarations do not match --foreign-header:\n  "
                     + "\n  ".join(mismatches))


def check_unsafe_c_operation(checker, n, operation, args, c_records):
    """c.pointer_of(slice), c.cast(p, U), c.read(p) and their kin: unsafe, and free of checks."""
    from crank_lang.frontend.frontend import type_operand, plain_pointee
    arity = 2 if operation in ("cast", "write", "offset", "slice_from", "mut_slice_from") else 1
    if len(args) != arity:
        checker.fail("E108", f"c.{operation} expects {arity} argument{'s' if arity > 1 else ''}", n)
    if not checker.unsafe_depth:
        checker.fail("E375", f"c.{operation} requires a lexical unsafe block", n)
    checker.unsafe_operations += 1
    if operation == "pointer_of":
        source = args[0]
        writable = source.kind == "prefix" and source.value == "mut"
        place = source.children[0] if writable else source
        ty = checker.expr(place)
        if ty.name not in {"slice", "array"} or not c_pointee(ty.elem, c_records):
            checker.fail("E370", f"c.pointer_of expects a slice or array of C data, found {ty}", source)
        if writable: checker.mutable(place)
        result = Ty("MutPtr" if writable else "Ptr", args=(ty.elem,))
        n.kind, n.value, n.children = "cast", None, [place]
        n.attrs = {"type": result, "c_pointer_of": True}
        return result
    checker.pointer_operand += 1
    try: pointer = checker.expr(args[0])
    finally: checker.pointer_operand -= 1
    if not is_c_pointer(pointer):
        checker.fail("E103", f"c.{operation} expects a pointer, found {pointer}", args[0])
    if operation == "cast":
        target = type_operand(args[1])
        if not (plain_pointee(target) or c_pointee(target, c_records)):
            checker.fail("E370", f"c.cast cannot address {target}", args[1])
        result = Ty(pointer.name, args=(target,))
        n.kind, n.value, n.children = "cast", None, [args[0]]
        n.attrs = {"type": result, "c_cast": True}
        return result
    if pointer.name in NULLABLE_POINTER_TYPES:
        checker.fail("E218", f"c.{operation} of {pointer}: test it with try c.non_null first", args[0])
    pointee = pointer.args[0]
    if operation == "offset":
        # Unchecked element arithmetic: in bounds or one past is the author's contract (U4).
        checker.check_as(Ty("i64"), args[1])
        from crank_lang.frontend.unsafe_advice import offset
        offset(checker, n, *args)
        n.kind, n.value, n.children = "cast", None, [args[0], args[1]]
        n.attrs = {"type": pointer, "c_offset": True}
        return pointer
    if pointee.name in C_POINTEE_TYPES or (c_records.get(pointee.name) and c_records[pointee.name].attrs.get("c_opaque")):
        checker.fail("E370", f"c.{operation} cannot load {pointee}: it has no size", args[0],
                     "Cast the pointer first: c.cast(p, u8) reads a char as its byte." if pointee.name == C_CHAR else "")
    if operation in ("slice_from", "mut_slice_from"):
        return check_c_slice_from(checker, n, operation, args, pointer)
    from crank_lang.frontend.unsafe_advice import check_size
    check_size(checker, args[0])
    if operation == "write":
        if pointer.name not in WRITABLE_POINTER_TYPES:
            checker.fail("E103", f"c.write needs a MutPtr, found {pointer}", args[0])
        checker.expect_type(pointee, checker.expr(args[1]), args[1])
        n.kind, n.value, n.children = "cast", None, [args[0], args[1]]
        n.attrs = {"type": VOID, "c_write": True, "pointee": pointee}
        return VOID
    n.kind, n.value, n.children = "cast", None, [args[0]]
    n.attrs = {"type": pointee, "c_read": True}
    return pointee


def check_c_slice_from(checker, n, operation, args, pointer):
    """c.slice_from(p, n) / c.mut_slice_from(p, n): a view of n elements at p.

    The view borrows from the enclosing unsafe block (docs/design/unsafe-model-design.md 4,
    docs/design/interop-design.md A.2): the checker rejects returning or storing it (E371).
    Indexing keeps its bounds check against n; validity of p for n elements
    is the unsafe author's contract.
    """
    if operation == "mut_slice_from" and pointer.name not in WRITABLE_POINTER_TYPES:
        checker.fail("E103", f"c.mut_slice_from needs a MutPtr, found {pointer}", args[0])
    checker.check_as(Ty("u64"), args[1])
    from crank_lang.frontend.unsafe_advice import check_size
    check_size(checker, args[0], args[1])
    result = Ty("slice", pointer.args[0])
    n.kind, n.value, n.children = "cast", None, [args[0], args[1]]
    n.attrs = {"type": result, "c_slice_from": True, "raw_slice": True,
               "raw_mutable": operation == "mut_slice_from"}
    return result


def calls_foreign(checker, statement):
    """Whether a statement makes a direct foreign call (outside nested blocks)."""
    pending = [statement]
    while pending:
        node = pending.pop()
        if node.kind == "call":
            fn = checker.functions.get(node.attrs.get("callee"))
            if fn is not None and fn.attrs.get("foreign"): return True
        pending.extend(child for child in node.children if child is not None)
    return False


def check_errno(checker, n, args):
    """c.errno(): the thread's errno, read right after the call it reports on (E219)."""
    if args:
        checker.fail("E108", "c.errno expects no arguments", n)
    if not checker.unsafe_depth:
        checker.fail("E375", "c.errno requires a lexical unsafe block", n)
    checker.unsafe_operations += 1
    previous = checker.previous_statement
    if previous is None or not calls_foreign(checker, previous):
        checker.fail("E219", "c.errno must directly follow the foreign call it reports on", n,
                     "Read it in the statement after the call, or in the first statement of its failure branch.")
    n.kind, n.value, n.children, n.attrs = "c_errno", None, [], {"type": Ty("i32")}
    return Ty("i32")


def check_c_operation(checker, n, operation, args):
    """Check a base:c call: c.null(T), c.non_null(p), c.function_of(name)."""
    from crank_lang.frontend.frontend import type_operand, plain_pointee
    c_records = c_layout_records(checker.records)
    if operation in _UNSAFE_OPERATIONS:
        return check_unsafe_c_operation(checker, n, operation, args, c_records)
    if operation == "errno":
        return check_errno(checker, n, args)
    if len(args) != 1:
        checker.fail("E108", f"c.{operation} expects 1 argument", n)
    if operation == "null":
        ty = type_operand(args[0])
        if not (plain_pointee(ty) or c_pointee(ty, c_records)):
            checker.fail("E370", f"c.null cannot address {ty}", args[0])
        n.kind, n.value, n.children = "c_null", None, []
        n.attrs = {"type": Ty("NullableMutPtr", args=(ty,))}
        return n.attrs["type"]
    if operation in ("size_of", "align_of"):
        # Layout constants of a C type on the native target (section 1.1).
        ty = type_operand(args[0])
        layout = c_field_layout(ty, c_records) if not (c_records.get(ty.name) and c_records[ty.name].attrs.get("c_opaque")) else None
        if layout is None:
            checker.fail("E213", f"c.{operation}({ty}): {ty} has no C layout", args[0])
        value = layout[0 if operation == "size_of" else 1]
        n.kind, n.value, n.children = "cast", None, [Node("literal", n.token, value)]
        n.attrs = {"type": Ty("usize")}
        return checker.expr(n)
    if operation == "function_of":
        target = args[0]
        fn = checker.functions.get(target.value) if target.kind == "name" else None
        if fn is None or not fn.attrs.get("callback"):
            checker.fail("E215", "c.function_of expects an extern \"C\" fn with a body", target,
                         "Declare the callback as extern \"C\" fn name(...) -> R { ... }.")
        ty = c_function_type(fn)
        n.kind, n.value, n.children = "c_function", fn.attrs["c_symbol"], []
        n.attrs = {"type": ty, "callee": fn.value}
        return ty
    if operation in ("pointer_of", "cast", "read"):
        return check_unsafe_c_operation(checker, n, operation, args, c_records)
    if operation == "non_null":
        checker.pointer_operand += 1
        try: ty = checker.expr(args[0])
        finally: checker.pointer_operand -= 1
        if not is_c_pointer(ty):
            checker.fail("E103", f"c.non_null expects a pointer, found {ty}", args[0])
        if not checker.unsafe_depth and not checker.c_boundary:
            pass  # the null test reads no memory (docs/design/interop-design.md section 1.1)
        from crank_lang.frontend.error_handlers import failure_enum
        result = Ty("error", Ty(non_null_form(ty.name), args=ty.args), failure_enum(checker, "compiler.c", "Error"))
        # A cast node keeps every pass walking the operand; the backend lowers
        # it to one compare (backend.expr, c_non_null).
        n.kind, n.value, n.children = "cast", None, [args[0]]
        n.attrs = {"type": result, "c_non_null": True}
        return result
    checker.fail("E101", f"Unknown base:c operation {operation}", n)
