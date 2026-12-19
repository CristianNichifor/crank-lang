"""Private interpreter probe for scalar arguments over borrowed G3 tables.

The Python context manager models lexical loans on an interpreter place
and its inline record fields. It does not expose a Crank constructor or
change checking. Indexed storage and dereferences remain outside the probe.
"""
from contextlib import contextmanager

from crank_lang.frontend.frontend import Fault, VOID, _PLAIN_SCALARS
from crank_lang.frontend.traits import _shape, impl_for, impl_self_type, implied
from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.interpreter.runtime import Cell, InlineRef


def _target(table, slot):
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
    if using or (result != VOID and result.name not in _PLAIN_SCALARS):
        raise ValueError("probe requires a scalar or void result without capabilities")
    for ty, mutable, readonly, comptime in params[1:]:
        if mutable or readonly or comptime or ty.name not in _PLAIN_SCALARS:
            raise ValueError("probe requires by-value scalar arguments")
    return fn, fn.attrs["params"][len(bindings):], bindings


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
    # Inline record fields are values. Reusing the same fixture dictionary
    # for two siblings must not create an alias between their storage.
    if type(value) is dict:
        return {key: _inline_copy(item) for key, item in value.items()}
    if type(value) in (int, float, bool):
        return value
    raise ValueError("expected an inline record or scalar")


class _Place:
    def __init__(self, concrete, value):
        self.concrete = concrete
        self.cell = Cell(_inline_copy(value))
        self._loans = {}

    def _receiver(self, table, path):
        checker = table.checker
        ty, cell = self.concrete, self.cell
        if path and not checker.view_free(ty):
            raise ValueError("field loans require a view-free root")
        for name in path:
            record = checker.records.get(ty.name)
            if record is None or record.kind != "type":
                raise ValueError("expected a record receiver")
            field = next((f for f in record.children if f.value == name), None)
            if field is None or type(cell.get()) is not dict or name not in cell.get():
                raise ValueError("unknown receiver field")
            ty, cell = field.attrs["type"], InlineRef(cell, name)
        if table.concrete != ty:
            raise ValueError("wrong receiver type")
        return cell

    @contextmanager
    def borrow(self, table, *, mutable, path=()):
        if type(mutable) is not bool:
            raise ValueError("mutable must be a bool")
        if type(path) is not tuple or any(type(name) is not str for name in path):
            raise ValueError("expected a tuple of field names")
        for active, held in self._loans.items():
            if active.table.checker is not table.checker:
                raise ValueError("loan belongs to another checked program")
            if (mutable or active.mutable) and not table.checker.paths_disjoint(path, held):
                raise ValueError("overlapping loan")
        view = _View(self._receiver(table, path), table, mutable)
        self._loans[view] = path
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
        if vm.checker is not self.table.checker:
            raise ValueError("table belongs to another checked program")
        fn, params, bindings = _target(self.table, slot)
        receiver, *values = params
        if len(values) != len(args):
            raise ValueError(f"expected {len(values)} arguments, got {len(args)}")
        cells = {receiver.value: self.cell}
        for param, value in zip(values, args):
            cells[param.value] = _scalar(vm, param, value)
        return vm.invoke(fn, cells, bindings)
