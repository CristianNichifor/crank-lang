"""Private interpreter and compiled adapter probe for scalar arguments over borrowed G3 tables.

The Python context manager models lexical loans on a root place, inline
record fields, fixed-array elements and subslice arguments of a named array.
It does not expose a Crank constructor or change checking. Stored slices,
buffers and dereferences remain outside the probe.

_erased_program tests an alternative to the copying _record_adapters baseline.
One internal environment pointer and a typed function value travel together
for the duration of a checked loan. Different record layouts share the same
indirect caller per slot. This does not model storing a vtable or escaping
the loan. The private fixture supports infallible methods on plain records.
"""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from crank_lang.frontend._borrowed_dispatch import _Layouts
from crank_lang.frontend.frontend import Fault, Node, Parser, Ty, VOID, _PLAIN_SCALARS, function_type
from crank_lang.frontend.modules import compile_path
from crank_lang.frontend.traits import _shape, impl_for, impl_self_type, implied
from crank_lang.integer_types import INTEGER_RANGES, INTEGER_TYPES
from crank_lang.interpreter.runtime import Cell, InlineRef, Interpreter, Ref, view_of
from crank_lang.ir.ir import Lowerer


class _DispatchVM(Interpreter):
    """Lower the selected targets, including defaults a static call never used."""

    def __init__(self, table, *others):
        self.source = table.checker
        lowerer = Lowerer(self.source)
        self.targets = {}
        for layout in (table, *others):
            if layout.checker is not self.source:
                raise ValueError("table belongs to another checked program")
            for slot in layout.slots:
                self.targets[slot] = lowerer.specialize(slot.function, dict(slot.bindings))
        super().__init__(lowerer.lower())


def _validate_target(table, slot):
    """Check the target against its declaring trait before binding any cells."""
    checker = table.checker
    dispatcher = checker.trait_dispatch.get(slot.method)
    if dispatcher is None or slot.method[0] not in implied(checker, [table.trait]):
        raise ValueError("method outside borrowed trait")
    # Use static resolution so a matching default cannot bypass an override.
    try:
        target, bindings = impl_for(checker, slot.method, table.concrete, dispatcher.token)
    except Fault as error:
        raise ValueError("wrong slot target") from error
    fn = checker.functions.get(target)
    if fn is None or slot.function != target:
        raise ValueError("wrong slot target")
    if fn is not dispatcher and fn.attrs.get("trait_impl") != slot.method:
        raise ValueError("wrong slot target")
    head = table.concrete if fn is dispatcher else impl_self_type(fn)
    # The trait dispatcher has a leading comptime Self. A generic impl
    # instead has one leading parameter for each bound type argument.
    expected = _shape(dispatcher, head, skip=1)
    if slot.bindings != tuple(bindings.items()) or _shape(fn, head, skip=len(bindings)) != expected:
        raise ValueError("slot signature mismatch")
    params, result, using = expected
    if params[0][1] != slot.requires_mut:
        raise ValueError("receiver mode mismatch")
    # Inspect the payload only. The lowered method retains every typed
    # result boundary, including outer successes wrapping inner failures.
    while result.name == "error":
        result = result.elem
    if using or (result != VOID and result.name not in _PLAIN_SCALARS):
        raise ValueError("probe requires a scalar or void payload without capabilities")
    for ty, mutable, readonly, comptime in params[1:]:
        if mutable or readonly or comptime or ty.name not in _PLAIN_SCALARS:
            raise ValueError("probe requires by-value scalar arguments")


def _fallible_adapter(layout, index, field, params, arguments, call):
    """Carry the error code above a 32-bit payload or the updated receiver.

    Function values require scalar returns. A typed caller decodes the word,
    writing back mutable state even when the implementation failed.
    """
    slot = layout.slots[index]
    result = layout.checker.trait_dispatch[slot.method].attrs["return"]
    state = field.attrs["type"]
    if slot.requires_mut and result.elem != VOID:
        raise ValueError("mutable error unions need room for both state and payload")
    low = state if slot.requires_mut else result.elem
    integer = INTEGER_TYPES.get(low.name)
    if low != VOID and (integer is None or integer.bits > 32):
        raise ValueError("error unions require a void or at most 32-bit integer payload or state")
    variants = layout.checker.records[result.size.name].children

    def bits(value):
        if low == VOID:
            return "0"
        if integer.signed:
            return f"int.truncate(u32, {value} as i32) as u64"
        return f"{value} as u64"

    bind = "" if result.elem == VOID else "let answer = "
    body = [f"    {bind}{call} catch |err| {{", "        match err {"]
    state_bits = bits(f"item.{field.value}") if slot.requires_mut else "0"
    mode = "mut" if slot.requires_mut else "ref"
    signature = ", ".join(["table: ref Dispatch", f"x: {mode} {state}", *params[1:]])
    actuals = ", ".join(["x", *arguments[1:]])
    decoder = [f"fn dispatch{index}({signature}) -> {result} {{",
               f"    let invoke = table.slot{index}", f"    let word = invoke({actuals})"]
    if slot.requires_mut:
        decoder.append(f"    x = int.truncate({state}, word)")
    decoder.append("    let code = word >> 32")
    for code, variant in enumerate(variants, 1):
        name = f"{result.size}.{variant.value}"
        body.append(f"            {name} {{ return ({code} as u64 << 32) | {state_bits} }}")
        decoder.append(f"    if code == {code} {{ fail {name} }}")
    body.extend(["        }", "    }", "    return " + (state_bits if slot.requires_mut else bits("answer"))])
    decoder.append("    assert(code == 0)")
    if result.elem != VOID:
        decoder.append(f"    return int.truncate({result.elem}, word)")
    decoder.append("}")
    return body, decoder


def _scalar_adapters(table, *others):
    """Emit Crank function tables for concrete records with one scalar field.

    Function values cannot take a borrowed receiver. Pass its scalar state by
    value and return the new state from a mutating void method. This exercises
    indirect signatures and table order without claiming an erased address ABI.
    """
    checker = table.checker
    layouts = _Layouts(checker)
    if not table.slots:
        raise ValueError("adapter needs at least one method")
    fields, functions, decoders, emitted = [], [], [], set()
    for layout in (table, *others):
        if layout.checker is not checker or layout.trait != table.trait:
            raise ValueError("expected one checked trait")
        if layout != layouts.table(table.trait, layout.concrete):
            raise ValueError("invalid dispatch layout")
        ty = layout.concrete
        if ty in emitted:
            continue
        emitted.add(ty)
        record = checker.records.get(ty.name)
        if (ty.args or record is None or record.kind != "type" or len(record.children) != 1
                or record.children[0].attrs["type"].name not in _PLAIN_SCALARS):
            raise ValueError("expected a single scalar field")
        field, = record.children
        state = field.attrs["type"]
        entries = []
        for i, slot in enumerate(layout.slots):
            _validate_target(layout, slot)
            method = checker.trait_dispatch[slot.method]
            declared = method.attrs["return"]
            if declared.name == "error":
                result = Ty("u64")
            elif slot.requires_mut:
                if declared != VOID:
                    raise ValueError("cannot return both state and a result")
                result = state
            else:
                result = declared
            args = [p.attrs["type"] for p in method.attrs["params"][2:]]
            signature = ", ".join(map(str, [state, *args]))
            suffix = "" if result == VOID else f" -> {result}"
            declaration = f"slot{i}: fn({signature}){suffix}"
            if layout is table:
                fields.append(declaration)
            elif declaration != fields[i]:
                raise ValueError("incompatible receiver state")
            name = f"invoke{ty}_{i}"
            entries.append(f"slot{i}: {name}")
            mode, binding = ("mut", "mut") if slot.requires_mut else ("ref", "let")
            params = [f"x: {state}"]
            arguments = [f"{mode} item"]
            for j, arg in enumerate(args):
                params.append(f"arg{j}: {arg}")
                arguments.append(f"arg{j}")
            call = f"{'.'.join(slot.method)}({', '.join(arguments)})"
            functions.append(f"fn {name}({', '.join(params)}){suffix} {{")
            functions.append(f"    {binding} item = {ty} {{ {field.value}: x }}")
            if declared.name == "error":
                body, decoder = _fallible_adapter(layout, i, field, params, arguments, call)
                functions.extend(body)
                if layout is table:
                    decoders.extend(decoder)
            elif slot.requires_mut:
                functions.extend([f"    {call}", f"    return item.{field.value}"])
            else:
                functions.append(f"    {call}" if result == VOID else f"    return {call}")
            functions.append("}")
        functions.append(f"fn make{ty}() -> Dispatch {{ return Dispatch {{ {', '.join(entries)} }} }}")
    return f"type Dispatch {{ {', '.join(fields)} }}\n" + "\n".join(functions + decoders) + "\n"


def _record_adapters(table):
    """Emit checked receiver shims and pointer thunks for one concrete layout.

    Each field travels by its own address. A receiver backed by one fixed
    array needs just the base address. Offsets stay inside that allocation,
    never crossing between record fields. The thunk loads a local record and
    writes it back after a mutable call inside the checked receiver loan.
    """
    checker, ty = table.checker, table.concrete
    if not table.slots or table != _Layouts(checker).table(table.trait, ty):
        raise ValueError("invalid dispatch layout")
    record = checker.records.get(ty.name)
    if ty.args or record is None or record.kind != "type" or not record.children:
        raise ValueError("record adapter requires a nonempty concrete record")
    slots, entries, functions = [], [], []
    for i, slot in enumerate(table.slots):
        _validate_target(table, slot)
        method = checker.trait_dispatch[slot.method]
        result = method.attrs["return"]
        if result.name == "error":
            raise ValueError("record adapter requires an infallible result")
        suffix = "" if result == VOID else f" -> {result}"
        args = [p.attrs["type"] for p in method.attrs["params"][2:]]
        params = [f"arg{j}: {arg}" for j, arg in enumerate(args)]
        values = [f"arg{j}" for j in range(len(args))]
        mode, pointer, source = ("mut", "MutPtr", "of_mut") if slot.requires_mut else ("ref", "Ptr", "of")
        pointers, addresses, setup, loads, stores = [], [], [], [], []
        for j, field in enumerate(record.children):
            shape = field.attrs["type"]
            array = shape.name == "array"
            scalar = shape.elem if array else shape
            if scalar.name not in _PLAIN_SCALARS or (array and (type(shape.size) is not int or shape.size <= 0)):
                raise ValueError("expected a scalar or nonempty fixed array of scalars")
            pointers.append(f"p{j}: {pointer}({scalar})")
            addresses.append(f"ptr.address(ptr.{source}({mode} item.{field.value}))")
            if array:
                zero = {"bool": "false", "f32": "0.0", "f64": "0.0"}.get(scalar.name, "0")
                setup.append(f"        mut data{j} = {shape} {{ repeat {zero} }}")
                loop = f"        for k in 0..{shape.size}"
                setup.append(f"{loop} {{ data{j}[k] = ptr.read(ptr.offset(p{j}, k)) }}")
                loads.append(f"{field.value}: data{j}")
                if slot.requires_mut:
                    stores.append(f"{loop} {{ ptr.write(ptr.offset(p{j}, k), local.{field.value}[k]) }}")
            else:
                loads.append(f"{field.value}: ptr.read(p{j})")
                if slot.requires_mut:
                    stores.append(f"        ptr.write(p{j}, local.{field.value})")
        words = ["usize"] * len(pointers)
        signature = ", ".join([*words, *map(str, args)])
        slots.append(f"slot{i}: fn({signature}){suffix}")
        entries.append(f"slot{i}: unbound{i}")
        # E711 excludes pointer parameters from source function values.
        # Bind the pointer thunk only after lowering erases them to usize.
        erased = [f"p{j}: usize" for j in range(len(words))]
        fallback = {"bool": "false", "f32": "0.0", "f64": "0.0"}.get(result.name, "0")
        tail = "" if result == VOID else f" return {fallback}"
        functions.append(f"fn unbound{i}({', '.join(erased + params)}){suffix} {{ assert(false){tail} }}")
        functions.append(f"fn thunk{i}({', '.join(pointers + params)}){suffix} {{")
        functions.append("    unsafe {")
        functions.extend(setup)
        binding = "mut" if slot.requires_mut else "let"
        functions.append(f"        {binding} local = {ty} {{ {', '.join(loads)} }}")
        call = f"{'.'.join(slot.method)}({', '.join([mode + ' local', *values])})"
        functions.append("        " + ("" if result == VOID else "let answer = ") + call)
        functions.extend(stores)
        if result != VOID:
            functions.append("        return answer")
        functions.extend(["    }", "}"])
        formal = ", ".join(["table: ref Dispatch", f"item: {mode} {ty}", *params])
        functions.append(f"fn dispatch{i}({formal}){suffix} {{")
        functions.append(f"    let invoke = table.slot{i}")
        functions.append(f"    unsafe {{ return invoke({', '.join(addresses + values)}) }}")
        functions.append("}")
    functions.append(f"fn makeDispatch() -> Dispatch {{ return Dispatch {{ {', '.join(entries)} }} }}")
    return f"type Dispatch {{ {', '.join(slots)} }}\n" + "\n".join(functions) + "\n"


def _bind_record_slots(ir):
    """Link only exact lowered signatures, without changing any call operands."""
    factory = ir.functions["makeDispatch"]
    fields = factory.children[0].children[0].attrs["fields"]
    bindings = []
    for i in range(len(fields)):
        ref = fields[f"slot{i}"]
        thunk = ir.functions[f"thunk{i}"]
        params = thunk.attrs["params"]
        signature = function_type(tuple(p.attrs["type"] for p in params), thunk.attrs["return"])
        if (ref.kind != "function_ref" or ref.value != f"unbound{i}" or ref.attrs["resolved"] != signature
                or thunk.attrs["using"] or any(p.attrs["mutable"] or p.attrs.get("readonly") for p in params)):
            raise ValueError("incompatible lowered dispatch slot")
        bindings.append((ref, thunk.value))
    for ref, target in bindings:
        ref.value = target


def _erased_adapters(table, *others):
    """Generate typed one-field storage, checked loans and a common slot caller.

    Storage owns the actual record in place. The outer field lets a mutable
    method replace the entire record. No receiver crosses a raw pointer API.
    """
    checker = table.checker
    layouts = _Layouts(checker)
    lines = []
    for layout in (table, *others):
        ty = layout.concrete
        if (layout.checker is not checker or layout.trait != table.trait or not layout.slots
                or layout != layouts.table(table.trait, ty)):
            raise ValueError("invalid dispatch layout")
        record = checker.records.get(ty.name)
        if ty.args or not record or record.kind != "type" or not checker.plain_value(ty):
            raise ValueError("expected a plain concrete record")
        lines.append(f"type Storage{ty} {{ value: {ty} }}")
        for i, slot in enumerate(layout.slots):
            _validate_target(layout, slot)
            method = checker.trait_dispatch[slot.method]
            result = method.attrs["return"]
            if result.name == "error":
                raise ValueError("expected an infallible result")
            suffix = "" if result == VOID else f" -> {result}"
            args = [p.attrs["type"] for p in method.attrs["params"][2:]]
            extra = "".join(f", arg{j}: {arg}" for j, arg in enumerate(args))
            values = "".join(f", arg{j}" for j in range(len(args)))
            if layout is table:
                signature = ", ".join(["usize", *map(str, args)])
                # A checked placeholder for the private environment word.
                lines.append(f"fn route{i}(invoke: fn({signature}){suffix}, address: usize{extra}){suffix}"
                             f" {{ return invoke(address{values}) }}")
            mode = "mut" if slot.requires_mut else "ref"
            params = f"(item: {mode} Storage{ty}{extra}){suffix}"
            lines.append(f"fn thunk{ty}{i}{params} {{ return {'.'.join(slot.method)}({mode} item.value{values}) }}")
            lines.append(f"fn dispatch{ty}{i}{params} {{ return thunk{ty}{i}({mode} item{values}) }}")
    return "\n".join(lines) + "\n"


def _bind_erased_slots(ir, table, *others):
    """Use the existing environment-word ABI only within checked forwarding calls."""
    env = Ty("EnvPtr")

    def parameter(fn, index, ty):
        p = fn.attrs["params"][index]
        p.attrs.update(type=ty, mutable=False, readonly=False)
        ir.binding_info[p.attrs["binding"]].update(type=ty, mutable=False)

    def convert(value, ty):
        # The existing closure intrinsic preserves an address across a change
        # of its static pointer type. The loan is held by the typed caller.
        return Node("call", value.token, None, [Node("name", value.token, "closure_env_read"), value],
                    dict(resolved=ty, callee="closure_env_read"))

    def body(fn):
        return fn.children[0].children[0]

    for i, slot in enumerate(table.slots):
        route = ir.functions[f"route{i}"]
        ftype = route.attrs["params"][0].attrs["type"]
        signature = function_type((env, *ftype.args[1:]), ftype.elem)
        parameter(route, 0, signature)
        parameter(route, 1, env)
        body(route).children[0].attrs["resolved"] = signature
        body(route).children[1].attrs["resolved"] = env
        for layout in (table, *others):
            ty = layout.concrete
            storage = Ty(f"Storage{ty}")
            thunk = ir.functions[f"thunk{ty}{i}"]
            call = body(ir.functions[f"dispatch{ty}{i}"])
            actual = call.children[1]
            if not slot.requires_mut:
                actual = actual.children[0]
            actual.value = "ref"
            actual.attrs.update(resolved=Ty("ref", storage), mut_place=slot.requires_mut)
            route_name = route.value
            target = Node("function_ref", call.token, thunk.value, attrs=dict(resolved=signature))
            call.children[0].value = call.attrs["callee"] = route_name
            call.children[1:2] = [target, convert(actual, env)]

            parameter(thunk, 0, env)
            receiver = body(thunk).children[1]
            while receiver.kind != "member":
                receiver = receiver.children[0]
            item = receiver.children[0]
            item.attrs["resolved"] = env
            receiver.children[0] = Node("deref", item.token, None, [convert(item, Ty("ref", storage))],
                                        dict(resolved=storage, borrowed_projection=True, mut_through=slot.requires_mut))


def _erased_program(declarations, driver, trait, *records):
    """Compile a private fixture. Only typed dispatch wrappers are callable."""
    def check(source):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(source, encoding="utf-8")
            _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            d = diagnostics[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        return checker

    if not records or len(set(records)) != len(records):
        raise ValueError("expected distinct concrete record names")
    layouts = _Layouts(check(declarations + "\nfn main() {}"))
    tables = [layouts.table(trait, Ty(name)) for name in records]
    generated = _erased_adapters(*tables)
    # No handwritten code may refer to a function whose signature changes
    # after checking, even by taking a function value.
    hidden = {f"route{i}" for i in range(len(tables[0].slots))}
    hidden.update(f"thunk{t.concrete}{i}" for t in tables for i in range(len(t.slots)))
    if any(t.kind == "id" and t.text in hidden for t in Parser(declarations + "\n" + driver).tokens):
        raise ValueError("private dispatch helper referenced by fixture")
    ir = Lowerer(check(declarations + "\n" + generated + driver)).lower()
    _bind_erased_slots(ir, *tables)
    return ir


def _scalar(vm, param, value):
    ty = param.attrs["type"]
    if ty.name in INTEGER_RANGES:
        low, high = INTEGER_RANGES[ty.name]
        valid = type(value) is int and low <= value <= high
    else:
        valid = type(value) is (bool if ty.name == "bool" else float)
    if not valid:
        raise ValueError(f"expected {ty} for {param.value}")
    # Match the interpreter's rounding of f32 at the call boundary.
    return Cell(vm.coerce(value, ty, param))


def _inline_copy(value):
    # Reusing a fixture dictionary or list for two inline values must
    # not create an alias between their storage.
    if type(value) is dict:
        return {key: _inline_copy(item) for key, item in value.items()}
    if type(value) is list:
        return [_inline_copy(item) for item in value]
    if type(value) in (int, float, bool):
        return value
    raise ValueError("expected an inline record, array or scalar")


class _Place:
    def __init__(self, concrete, value):
        self.concrete = concrete
        self.cell = Cell(_inline_copy(value))
        self._loans = {}

    def _receiver(self, table, path, span):
        checker = table.checker
        ty, cell = self.concrete, self.cell
        if path and not checker.view_free(ty):
            raise ValueError("projected loans require a view-free root")
        for key in path:
            if type(key) is int:
                if ty.name != "array" or type(ty.size) is not int:
                    raise ValueError("expected a fixed array")
                length = ty.size if span is None else span[1] - span[0]
                if not 0 <= key < length:
                    raise ValueError("receiver index out of bounds")
                values = cell.get()
                if type(values) is not list or len(values) != ty.size:
                    raise ValueError("wrong array storage")
                if span is not None:
                    cell = Ref(view_of(values, *span), key)
                    span = None  # Only the outermost array is sliced.
                else:
                    cell = InlineRef(cell, key)
                ty = ty.elem
                continue
            record = checker.records.get(ty.name)
            if record is None or record.kind != "type":
                raise ValueError("expected a record receiver")
            field = next((f for f in record.children if f.value == key), None)
            if field is None or type(cell.get()) is not dict or key not in cell.get():
                raise ValueError("unknown receiver field")
            ty, cell = field.attrs["type"], InlineRef(cell, key)
        if table.concrete != ty:
            raise ValueError("wrong receiver type")
        record = checker.records.get(ty.name)
        if record is not None and record.kind == "type" and type(cell.get()) is not dict:
            raise ValueError("wrong record storage")
        return cell

    @contextmanager
    def borrow(self, table, *, mutable, path=(), span=None):
        """A span models a checked literal subslice argument. Its first index is relative."""
        if type(mutable) is not bool:
            raise ValueError("mutable must be a bool")
        if type(path) is not tuple or any(type(key) not in (str, int) for key in path):
            raise ValueError("expected a tuple of field names and integer indices")
        if span is not None:
            if (self.concrete.name != "array" or type(self.concrete.size) is not int
                    or not path or type(path[0]) is not int):
                raise ValueError("subslice requires an indexed array root")
            if (type(span) is not tuple or len(span) != 2 or any(type(n) is not int for n in span)
                    or not 0 <= span[0] <= span[1] <= self.concrete.size):
                raise ValueError("invalid subslice bounds")
        # As in Checker.field_path, the first index ends the path used
        # for exclusivity. The full path still selects the actual receiver.
        prefix = next((path[:i] for i, key in enumerate(path) if type(key) is int), path)
        for active, (held, other) in self._loans.items():
            if active.table.checker is not table.checker:
                raise ValueError("loan belongs to another checked program")
            if not (mutable or active.mutable) or table.checker.paths_disjoint(prefix, held):
                continue
            if span is not None and other is not None and (span[1] <= other[0] or other[1] <= span[0]):
                continue
            raise ValueError("overlapping loan")
        view = _View(self._receiver(table, path, span), table, mutable)
        self._loans[view] = prefix, span
        try:
            yield view
        finally:
            view.cell = None
            del self._loans[view]


class _View:
    def __init__(self, cell, table, mutable):
        self.cell = cell
        self.table = table
        self.mutable = mutable

    def __copy__(self):
        if self.mutable:
            raise ValueError("exclusive loan cannot be copied")
        # A shared alias expires at the same lexical boundary.
        return self

    def __deepcopy__(self, memo):
        return self.__copy__()

    def call(self, vm, owner, method, *args):
        if self.cell is None:
            raise ValueError("expired loan")
        index = self.table.index(owner, method, mutable=self.mutable)
        slot = self.table.slots[index]
        if vm.source is not self.table.checker:
            raise ValueError("table belongs to another checked program")
        _validate_target(self.table, slot)
        if slot not in vm.targets:
            raise ValueError("slot was not lowered for this interpreter")
        fn = vm.checker.functions[vm.targets[slot]]
        receiver, *values = fn.attrs["params"]
        if len(values) != len(args):
            raise ValueError(f"expected {len(values)} arguments, got {len(args)}")
        cells = {receiver.value: self.cell}
        for param, value in zip(values, args):
            cells[param.value] = _scalar(vm, param, value)
        return vm.invoke(fn, cells)
