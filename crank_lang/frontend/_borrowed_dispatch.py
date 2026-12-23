"""Trait slot layouts for opt-in borrowed dispatch."""
from dataclasses import dataclass, field

from crank_lang.frontend.frontend import Fault, Ty, VOID, _PLAIN_SCALARS, borrowed_type, dyn_slice_argument, fallible_view
from crank_lang.frontend.traits import _borrowed_view_methods, _shape, impl_for, impl_self_type, implements, implied


@dataclass(frozen=True)
class _Slot:
    method: tuple[str, str]
    requires_mut: bool
    function: str
    bindings: tuple[tuple[str, Ty], ...]


@dataclass(frozen=True)
class _Table:
    trait: str
    concrete: Ty
    slots: tuple[_Slot, ...]
    checker: object = field(repr=False)

    def index(self, owner, method, *, mutable):
        """Resolve a qualified call before erasure. Shared views never renumber slots."""
        for index, slot in enumerate(self.slots):
            if slot.method == (owner, method):
                if slot.requires_mut and not mutable:
                    raise ValueError("mutable receiver required")
                return index
        raise ValueError("method outside borrowed trait")


def _ordered_methods(checker, trait, methods):
    """Parent declaration order, then local methods. Visit diamond bases once."""
    by_owner = {}
    for tag in methods:
        by_owner.setdefault(tag[0], []).append(tag)
    seen, order = set(), []

    def append(owner):
        if owner in seen:
            return
        seen.add(owner)
        for parent in checker.trait_supers[owner]:
            append(parent)
        order.extend(by_owner.get(owner, ()))

    try: append(trait)
    finally: append = None  # its own closure cell would keep the checker until a full collection
    return tuple(order)


class _Layouts:
    """One immutable table per requested pair, local to one checked program."""

    def __init__(self, checker):
        self.checker = checker
        self._tables = {}

    def table(self, trait, concrete):
        key = trait, concrete
        if key in self._tables:
            return self._tables[key]
        checker = self.checker
        if trait not in checker.trait_supers:
            raise ValueError("unknown trait")
        methods = _borrowed_view_methods(checker, trait, mutable=True)
        if methods is None:
            raise ValueError("trait is not object safe")
        if not implements(checker, trait, concrete):
            raise ValueError("missing implementation")
        slots = []
        for tag in _ordered_methods(checker, trait, methods):
            dispatcher = checker.trait_dispatch[tag]
            function, bindings = impl_for(checker, tag, concrete, dispatcher.token)
            receiver = dispatcher.attrs["params"][1]
            slots.append(_Slot(tag, receiver.attrs["mutable"], function, tuple(bindings.items())))
        table = _Table(trait, concrete, tuple(slots), checker)
        self._tables[key] = table
        return table


def _view_width(checker, ty):
    """Slot arguments consumed by a source value, or zero for an inadmissible shape."""
    if dyn_slice_argument(ty): return 1
    # Id(T) and nominal host values can share a scalar representation.
    if ty.name in _PLAIN_SCALARS:
        return int(ty == Ty(ty.name))
    # The storage checker rejects cycles and excessive depth before descent.
    # Count shared subtrees once, even for an exponentially wide declaration.
    if not checker.plain_value(ty):
        return 0
    widths = {}
    def width(t):
        if t.name in _PLAIN_SCALARS: return int(t == Ty(t.name))
        if t in widths: return widths[t]
        record = checker.records.get(t.name)
        if not record or record.kind != "type" or record.attrs.get("distinct"): return 0
        count = 0
        for field in record.children:
            if field.attrs.get("private"): return 0
            words = width(field.attrs["type"])
            if not words: return 0
            count += words
        widths[t] = count
        return count
    try: return width(ty)
    finally: width = None  # its own closure cell would keep the checker until a full collection


def _borrowed_result(ty):
    return borrowed_type(ty) or ty.name == "slice" or fallible_view(ty)


def _validate_target(table, slot, *, allow_records=False, allow_borrowed_result=False):
    """Check the target against its declaring trait before binding any cells."""
    checker = table.checker
    dispatcher = checker.trait_dispatch.get(slot.method)
    if dispatcher is None or slot.method[0] not in implied(checker, [table.trait]):
        raise ValueError("method outside borrowed trait")
    if dispatcher.attrs.get("mut_return"):
        raise ValueError("borrowed dispatch does not support mutable reference results")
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
    loan_result = allow_borrowed_result and _borrowed_result(result)
    if loan_result and slot.requires_mut:
        raise ValueError("borrowed results require a shared receiver for dispatch")
    while result.name == "error":
        result = result.elem
    valid_result = (checker.function_value_part(result, nested=True) if allow_records
                    else result.name in _PLAIN_SCALARS)
    if using or (result != VOID and not (valid_result or loan_result)):
        allowed = "scalar, plain record or void" if allow_records else "scalar or void"
        raise ValueError(f"borrowed dispatch requires a {allowed} payload without capabilities")
    for ty, mutable, readonly, comptime in params[1:]:
        # Build-time selected calls may return a loan tied to the receiver.
        # Keep that ABI single-lender even if the current slot returns scalars.
        aggregate = allow_records and _view_width(checker, ty)
        if allow_borrowed_result and dyn_slice_argument(ty): aggregate = False
        if mutable or readonly or comptime or (ty.name not in _PLAIN_SCALARS and not aggregate):
            allowed = "scalar or plain record" if allow_records else "scalar"
            raise ValueError(f"borrowed dispatch requires by-value {allowed} arguments")
    return expected
