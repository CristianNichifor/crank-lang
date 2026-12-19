"""Private interpreter probe for receiver-only calls over borrowed G3 tables.

The Python context manager models a lexical loan on a single interpreter
place. It does not expose a Crank constructor, change checking, or model
overlapping subplaces. Only the probe creates places and passes views.
"""
from contextlib import contextmanager

from crank_lang.interpreter.runtime import Cell


class _Place:
    def __init__(self, concrete, value):
        self.concrete = concrete
        self.cell = Cell(value)
        self.readers = 0
        self.writer = False

    @contextmanager
    def borrow(self, table, *, mutable):
        if table.concrete != self.concrete:
            raise ValueError("wrong receiver type")
        if self.writer or (mutable and self.readers):
            raise ValueError("overlapping loan")
        if mutable:
            self.writer = True
        else:
            self.readers += 1
        view = _View(self.cell, table, mutable)
        try:
            yield view
        finally:
            view.cell = None
            if mutable:
                self.writer = False
            else:
                self.readers -= 1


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

    def call(self, vm, owner, method):
        if self.cell is None:
            raise ValueError("expired loan")
        index = self.table.index(owner, method, mutable=self.mutable)
        slot = self.table.slots[index]
        fn = vm.checker.functions[slot.function]
        params = [p for p in fn.attrs["params"] if not p.attrs["comptime"]]
        if len(params) != 1:
            raise ValueError("probe requires receiver-only methods")
        return vm.invoke(fn, {params[0].value: self.cell}, dict(slot.bindings))
