"""Private G3 layout experiment. No parser or lowering path calls this module."""
from dataclasses import dataclass, field

from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.traits import _borrowed_view_methods, impl_for, implements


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
        # Dispatchers can precede their parents in the source. Walk the declared
        # parent list in order, emitting a diamond's common parent just once.
        by_owner = {}
        for tag in methods:
            by_owner.setdefault(tag[0], []).append(tag)
        slots = []
        seen = set()

        def append(owner):
            if owner in seen:
                return
            seen.add(owner)
            for parent in checker.trait_supers[owner]:
                append(parent)
            for tag in by_owner.get(owner, ()):
                dispatcher = checker.trait_dispatch[tag]
                function, bindings = impl_for(checker, tag, concrete, dispatcher.token)
                receiver = dispatcher.attrs["params"][1]
                slots.append(_Slot(tag, receiver.attrs["mutable"], function, tuple(bindings.items())))

        append(trait)
        table = _Table(trait, concrete, tuple(slots), checker)
        self._tables[key] = table
        return table
