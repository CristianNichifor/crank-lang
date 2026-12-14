"""Range facts that let the C emitter drop proven element checks.

The facts and the rules that produce them live in bounds_facts, shared
with the Direct Wasm emitter; this mixin keeps them in CBackend's state
while statements are emitted.
"""

from crank_lang.ir import bounds_facts as facts_rules
from crank_lang.ir.bounds_facts import breaks_out, may_write_wide as native_may_write  # noqa: F401 (re-exported)


def _analysis():
    # Imported on first use: stable_view_bindings sits with the Wasm emitter.
    from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
    return memory


class NativeBoundsFacts:
    """Mixin for CBackend: tracks range facts during statement emission."""

    proven = frozenset()
    stable_views = frozenset()
    remaining_views = {}
    operand_facts = {}
    sure_reads = frozenset()
    learned_facts = frozenset()

    def reset_bounds_facts(self, fn):
        memory = _analysis()
        address_taken = getattr(self, "address_taken", set())
        self.stable_views = memory.stable_view_bindings(fn, address_taken)
        # A mutable slice parameter used only for its elements and .len keeps
        # its descriptor for the whole call.
        untouched = [p.attrs["binding"] for p in fn.attrs["params"]
                     if p.attrs["type"].name == "slice" and p.attrs["mutable"] and not p.attrs.get("readonly")
                     and p.attrs["binding"] not in address_taken
                     and facts_rules.descriptor_untouched(fn, p.attrs["binding"])]
        if untouched:
            self.stable_views = {**self.stable_views, **{binding: None for binding in untouched}}
        self.proven = frozenset()
        self.remaining_views = {}
        self.operand_facts = {}

    def may_write_index(self, node, binding):
        return facts_rules.may_write_index(node, binding, getattr(self, "address_taken", ()))

    def result_below_parameters(self, call):
        """Parameter positions whose length bounds the result of `call` (see bounds_facts)."""
        return facts_rules.callee_result_bounds(call, self.ir, self.__dict__.setdefault("result_bounds", {}))

    def steps_exactly(self, n):
        """Whether `n` is `i += k` and a proven `i + j < len` keeps it below the limit of its type."""
        return facts_rules.exact_step(n, self.proven)

    def stepped_facts(self, n):
        """Facts that still hold after `n` when it is `i += k` or `i -= k`."""
        return facts_rules.stepped_facts(n, self.proven, getattr(self, "address_taken", ()))

    def drop_written_facts(self, n):
        """Forget facts whose index `n` may write; returns the facts kept."""
        if self.proven:
            may_write = self.may_write_index
            address_taken = getattr(self, "address_taken", ())
            # An upper bound survives a statement that only lowers its index.
            self.proven = frozenset(fact for fact in self.proven
                                    if facts_rules.fact_survives(fact, n, may_write, address_taken))
        if self.remaining_views:
            may_write = self.may_write_index
            self.remaining_views = {key: span for key, span in self.remaining_views.items()
                                    if not may_write(n, span[1])}
        return self.proven

    def enter_statement(self, n):
        """Start collecting the checked reads `n` runs on every path; returns the outer state."""
        outer = self.sure_reads, self.learned_facts
        self.sure_reads = frozenset(facts_rules.sure_indexes(n)) if self.stable_views else frozenset()
        self.learned_facts = frozenset()
        return outer

    def leave_statement(self, n, outer):
        """Restore the outer state; returns the facts `n` proved by its checked reads.

        A read checked on every path stays below the length until something
        may write its index."""
        learned = self.learned_facts
        self.sure_reads, self.learned_facts = outer
        if not learned:
            return frozenset()
        may_write = self.may_write_index
        return frozenset(fact for fact in learned if not facts_rules.fact_written(fact, n, may_write))

    def note_checked_read(self, n, base, index):
        """Record that the checked read `n` passed, when it runs on every path.

        Code emitted after it in the same statement runs after the check,
        so the fact holds there at once, and past the statement through
        leave_statement."""
        if id(n) not in self.sure_reads or base.kind != "name" or index.kind != "name":
            return
        view = base.attrs.get("binding")
        if view not in self.stable_views:
            return
        fact = (view, index.attrs["binding"], 0)
        self.learned_facts = self.learned_facts | {fact}
        self.proven = self.proven | {fact}

    def guard_facts(self, condition, holds=True):
        """Facts that hold while `condition` is true (or false, with holds off)."""
        return frozenset(facts_rules.bound_facts(condition, self.stable_views, self.remaining_views, holds=holds))

    def refuted_facts(self, condition, statement):
        """Facts from index reads every disjunct of a false `condition` ran."""
        if not self.stable_views:
            return frozenset()
        return frozenset(facts_rules.refuted_indexes(condition, statement, self.stable_views))

    def learn_after_statement(self, n, kept):
        """Facts that hold right after `n`, given `kept` held before it."""
        if self.stable_views:
            kept = kept | facts_rules.call_result_facts(n, self.stable_views, self.result_below_parameters)
        self.proven = facts_rules.facts_after_statement(n, kept, self.stable_views, self.remaining_views,
                                                        self.may_write_index)
        if self.stable_views:
            length = facts_rules.length_fact(n, self.stable_views) or facts_rules.sum_fact(n, kept)
            if length is not None and length[1] not in getattr(self, "address_taken", ()):
                self.proven = self.proven | {length}
            alias = facts_rules.remaining_alias(n, self.stable_views)
            if alias is not None:
                self.remaining_views = {**self.remaining_views, n.attrs["binding"]: alias}

    def note_short_circuit(self, n):
        """Record facts for the right operand of `a and b` / `a or b`."""
        if n.value not in {"and", "or"}:
            return
        left, right = n.children
        # Facts the right operand may invalidate before its reads are dropped.
        may_write = self.may_write_index
        if n.value == "and":
            extra = frozenset(fact for fact in self.guard_facts(left) if not facts_rules.fact_written(fact, right, may_write))
        else:
            extra = self.refuted_facts(left, n) | frozenset(
                fact for fact in self.guard_facts(left, holds=False) if not facts_rules.fact_written(fact, right, may_write))
        if extra:
            self.operand_facts = {**self.operand_facts, id(right): extra}

    def operand_extra_facts(self, operand):
        """Facts recorded for `operand` by note_short_circuit, consumed once."""
        extra = self.operand_facts.get(id(operand))
        if extra is not None:
            self.operand_facts = {key: value for key, value in self.operand_facts.items() if key != id(operand)}
        return extra

    def proven_array_index(self, index, size):
        """True when `index` is below a fixed array's `size` (see bounds_facts.array_index_proven)."""
        return facts_rules.array_index_proven(self.proven, index, size, getattr(self, "address_taken", ()))

    def proven_element_index(self, base, index):
        """True when a fact puts `index` below the length of the view `base`.

        The index is `i` or `i + k` with `i` a usize name and the fact
        `i + j < base.len` with `j >= k >= 0`.
        """
        if base.kind != "name":
            return False
        view = base.attrs.get("binding")
        if view not in self.stable_views:
            return False
        if facts_rules.call_index_proven(view, index, self.result_below_parameters):
            return True
        return bool(self.proven) and facts_rules.view_index_proven(self.proven, view, index) is not None
