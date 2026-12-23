"""Range facts that let the C emitter drop proven element checks.

The facts and the rules that produce them live in bounds_facts, shared
with the Direct Wasm emitter; this mixin keeps them in CBackend's state
while statements are emitted.
"""

from crank_lang.backends.c.native_freestanding import proven_no_trap_index
from crank_lang.ir import bounds_audit, pass_verify
from crank_lang.ir import bounds_facts as facts_rules
from crank_lang.ir.bounds_facts import may_write_wide as native_may_write  # noqa: F401 (re-exported)


def _source_text(node):
    """A short source spelling of an index expression for the report."""
    if node.kind in {"name", "literal"}: return str(node.value)
    if node.kind == "member": return f"{_source_text(node.children[0])}.{node.value}"
    if node.kind == "index": return f"{_source_text(node.children[0])}[{_source_text(node.children[1])}]"
    if node.kind == "binary" and len(node.children) == 2:
        return f"{_source_text(node.children[0])} {node.value} {_source_text(node.children[1])}"
    return "the index"


def _analysis():
    # Imported on first use; the walks are shared with the Direct Wasm emitter.
    from crank_lang.backends.shared import place_addresses as memory
    return memory


class NativeBoundsFacts:
    """Mixin for CBackend: tracks range facts during statement emission."""

    bounds_audit_function = None
    proven = frozenset()
    stable_views = frozenset()
    bound_aliases = {}
    operand_facts = {}
    sure_reads = frozenset()
    learned_facts = frozenset()
    view_blockers = frozenset()  # names whose slices and buffers hold no fact: their address is taken
    readonly_views = frozenset()
    kept_checks = None  # crank bounds sets a list: (index node, reason ID, missing fact) of each emitted check
    # may_write_index answers of the function being emitted: {(id(node), key): (node, answer)}.
    # write_answer_guard names the function state the answers were computed under.
    write_answers = None
    write_answer_guard = None

    def note_kept_check(self, n, base, index):
        """Record for crank bounds that the access `n` keeps its check, and which fact was missing."""
        if self.kept_checks is not None:
            self.kept_checks.append((n, *self.missing_fact(base, index)))

    def missing_fact(self, base, index):
        """Stable reason ID and display text for a retained check of `base[index]`."""
        ty = self.ty(base)
        shown = facts_rules.offset_name(index)
        lowered = (index.kind == "binary" and index.value == "-" and index.children[1].kind == "literal"
                   and facts_rules.offset_name(index.children[0]) is not None)
        text = _source_text(index)
        if ty.name == "array":
            if shown is None:
                return "index_expression", f"`{text}` is not a literal, a usize `i` or `i + k`: no fact can bound it"
            if facts_rules.key_binding(shown[2]) in getattr(self, "address_taken", ()):
                return "index_alias", f"the address of `{_source_text(shown[0])}` is taken: facts about it are not kept"
            return "array_guard", f"no guard gives `{text} < {ty.size}` (the array size) on every path here"
        if ty.name not in {"slice", "buffer"}:
            return "unsupported_base", f"facts are kept for slices, buffers and fixed arrays, not for {ty.name}"
        if base.kind != "name" or base.attrs.get("binding") not in self.stable_views:
            # A view whose length may change (bounds_facts.VolatileView).
            shown_base = _source_text(base)
            key = facts_rules.view_key(base)
            if key is None:
                return "view_expression", f"`{shown_base}` is not a name or a field of a record name: no fact can follow its length"
            if facts_rules.key_binding(key) in self.view_blockers:
                return "view_alias", f"`{shown_base}` is lent or has its address taken in this function: its length may change unseen"
            return "view_length", f"no guard gives `{text} < {shown_base}.len` since the last use that may change that length"
        if index.kind == "literal":
            return "literal_length", f"no fact gives `{base.value}.len > {text}`"
        if lowered:
            name, drop = _source_text(index.children[0]), index.children[1].value
            return "subtraction_bounds", f"needs both `{name} >= {drop}` and `{name} < {base.value}.len` on every path here"
        if shown is None:
            return "index_expression", f"`{text}` is not a usize `i`, `i + k` or `i - c`: no fact can bound it"
        return "view_guard", f"no guard gives `{text} < {base.value}.len` on every path here, unwritten since"

    def reset_bounds_facts(self, fn, index=None):
        """Start the facts of `fn`; `index` is a FunctionIndex of its present body, if there is one."""
        self.bounds_audit_function = fn.value if pass_verify.enabled() else None
        if self.bounds_audit_function is not None:
            self._audit_body = fn
            self._audit_ranges = None
        memory = _analysis()
        address_taken = getattr(self, "address_taken", set())
        self.stable_views = memory.stable_view_bindings(fn, address_taken, index)
        # A mutable slice parameter used only for its elements, .len and as an
        # argument of a function of the program keeps its descriptor for the whole call.
        # A mut lend to a call is no lasting address: the callee gets the descriptor by value.
        candidates = [p.attrs["binding"] for p in fn.attrs["params"]
                      if p.attrs["type"].name == "slice" and p.attrs["mutable"] and not p.attrs.get("readonly")]
        # Only a function with such a parameter pays for the walk that finds lasting addresses.
        lasting = memory.address_taken_bindings(fn, self.ir, persistent=True) if candidates and address_taken else address_taken
        untouched = [binding for binding in candidates if binding not in lasting
                     and facts_rules.descriptor_untouched(fn, binding, self.ir.functions)]
        if untouched:
            self.stable_views = {**self.stable_views, **{binding: None for binding in untouched}}
        self.proven = frozenset()
        self.bound_aliases = {}
        self.operand_facts = {}
        self.readonly_views = facts_rules.readonly_records(fn)
        self.view_blockers = frozenset(address_taken) - self.readonly_views
        # Answers about the previous function do not carry over, even for a node both share.
        self.write_answers = None

    def may_write_index(self, node, binding):
        """Whether `node` may write the fact key `binding`.

        A statement is asked about the same key once per fact that rests on
        it, and again when it is left and when the facts after it are
        learned. The answer depends only on the node, the key, the
        address-taken bindings and the read-only records, so it is kept
        while those last: reset_bounds_facts drops every answer, and so does
        a change of either set (another object or another size). The node
        is held with its answer, so its id cannot name another node."""
        address_taken = getattr(self, "address_taken", ())
        readonly = self.readonly_views
        guard = self.write_answer_guard
        answers = self.write_answers
        if (answers is None or guard[0] is not address_taken or guard[1] != len(address_taken)
                or guard[2] is not readonly):
            answers = self.write_answers = {}
            self.write_answer_guard = address_taken, len(address_taken), readonly
        slot = id(node), binding
        known = answers.get(slot)
        if known is not None and known[0] is node:
            return known[1]
        if isinstance(binding, facts_rules.VolatileView) and facts_rules.key_binding(binding) in readonly:
            # A read-only record handed on to a callee is not changed by it.
            answer = facts_rules.may_write_wide(node, binding)
        else:
            answer = facts_rules.may_write_index(node, binding, address_taken)
        answers[slot] = node, answer
        return answer

    def result_below_parameters(self, call):
        """Parameter positions whose length bounds the result of `call` (see bounds_facts)."""
        return facts_rules.callee_result_bounds(call, self.ir, self.__dict__.setdefault("result_bounds", {}))

    def steps_exactly(self, n):
        """Whether `n` is `i += k` and a proven `i + j < len` keeps it below the limit of its type."""
        return facts_rules.exact_step(n, self.proven)

    def stepped_facts(self, n):
        """Facts that still hold after `n` when it is `i += k` or `i -= k`."""
        address_taken = getattr(self, "address_taken", ())
        stepped = facts_rules.stepped_facts(n, self.proven, address_taken)
        if self.stable_views and self.proven:
            stepped = stepped | facts_rules.guarded_step_facts(n, self.proven, self.stable_views, self.bound_aliases,
                                                               address_taken)
        return stepped

    def drop_written_facts(self, n):
        """Forget facts whose index `n` may write; returns the facts kept."""
        if self.proven:
            may_write = self.may_write_index
            address_taken = getattr(self, "address_taken", ())
            # An upper bound survives a statement that only lowers its index.
            self.proven = frozenset(fact for fact in self.proven
                                    if facts_rules.fact_survives(fact, n, may_write, address_taken))
        if self.bounds_audit_function is not None:
            bounds_audit.retained(self.bounds_audit_function, (n,), self.proven)
        if self.bound_aliases:
            self.bound_aliases = facts_rules.retained_guard_aliases(self.bound_aliases, n, self.may_write_index)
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
        facts = frozenset(facts_rules.bound_facts(condition, self.stable_views, self.bound_aliases, holds=holds))
        facts = facts | facts_rules.volatile_guard_facts(condition, self.stable_views, self.view_blockers, holds)
        if holds and self.proven:
            # Called where the condition has just held, so what is proven here held beside it.
            facts = facts | facts_rules.transitive_facts(condition, self.proven)
        return facts

    def refuted_facts(self, condition, statement):
        """Facts from index reads every disjunct of a false `condition` ran."""
        if not self.stable_views:
            return frozenset()
        return frozenset(facts_rules.refuted_indexes(condition, statement, self.stable_views))

    def learn_after_statement(self, n, kept):
        """Facts that hold right after `n`, given `kept` held before it."""
        if self.stable_views:
            results = facts_rules.call_result_facts(n, self.stable_views, self.result_below_parameters)
            if results and self.bounds_audit_function is not None:
                from crank_lang.ir import call_bounds_audit
                call_bounds_audit.bound(self.bounds_audit_function, self.ir, n, self.stable_views, results)
            kept = kept | results
        self.proven = facts_rules.facts_after_statement(n, kept, self.stable_views, self.bound_aliases,
                                                        self.may_write_index)
        if self.bounds_audit_function is not None:
            bounds_audit.learned(self.bounds_audit_function, n, kept, self.proven)
        volatile = facts_rules.volatile_facts_after_statement(
            n, self.stable_views, self.view_blockers, self.may_write_index)
        if self.bounds_audit_function is not None:
            bounds_audit.learned(self.bounds_audit_function, n, frozenset(), volatile)
        self.proven = self.proven | volatile
        if self.stable_views:
            length = facts_rules.length_fact(n, self.stable_views) or facts_rules.sum_fact(n, kept)
            if length is not None and length[1] not in getattr(self, "address_taken", ()):
                if self.bounds_audit_function is not None:
                    bounds_audit.assigned(self.bounds_audit_function, n, kept, self.stable_views, (length,))
                self.proven = self.proven | {length}
            floor = facts_rules.floor_fact(n)
            if floor is not None and floor[1] not in getattr(self, "address_taken", ()):
                if self.bounds_audit_function is not None:
                    bounds_audit.assigned(self.bounds_audit_function, n, kept, self.stable_views, (floor,))
                self.proven = self.proven | {floor}
            copied = facts_rules.copy_facts(n, kept)
            if copied and next(iter(copied))[1] not in getattr(self, "address_taken", ()):
                if self.bounds_audit_function is not None:
                    bounds_audit.assigned(self.bounds_audit_function, n, kept, self.stable_views, copied)
                self.proven = self.proven | copied
            alias = facts_rules.guard_alias(n, self.stable_views, self.bound_aliases,
                                           getattr(self, "address_taken", ()))
            if alias is not None:
                self.bound_aliases = {**self.bound_aliases, n.attrs["binding"]: alias}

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

    def note_loop_end(self, n):
        """Record the facts at the end of the body of the while `n`."""
        self.__dict__.setdefault("loop_end_facts", {})[id(n)] = self.proven

    def learn_after_loop(self, n, entry):
        """Add the facts past the while `n` that held at its entry and at its body's end (see loop_invariant_facts)."""
        end = self.__dict__.get("loop_end_facts", {}).pop(id(n), None)
        if end is not None and entry and self.stable_views:
            self.proven = self.proven | facts_rules.loop_invariant_facts(n, entry, end, self.may_write_index)

    def proven_range(self, base, start, end):
        """True when facts put `base[start..end]` in range (see bounds_facts.range_proven)."""
        view = base.attrs.get("binding") if base.kind == "name" else None
        if view is None or view not in self.stable_views or not self.proven:
            return False
        return facts_rules.range_proven(self.proven, view, start, end)

    def proven_array_index(self, index, size):
        """True when `index` is below a fixed array's `size` (see bounds_facts.array_index_proven)."""
        address_taken = getattr(self, "address_taken", ())
        if facts_rules.array_index_proven(self.proven, index, size, address_taken):
            if self.bounds_audit_function is not None:
                bounds_audit.array(self.bounds_audit_function, index, size, self.proven, address_taken)
            return True
        if self.no_trap and proven_no_trap_index(index, size):
            if self.bounds_audit_function is not None:
                bounds_audit.no_trap_index(self.bounds_audit_function, index, size)
            return True
        return False

    def proven_slice_offset(self, base, index):
        """Keep the original expression for masked and strided slice offsets."""
        view = base.attrs.get("binding") if base.kind == "name" else None
        if view not in self.stable_views:
            return False
        length = facts_rules.minimum_view_length(self.proven, view)
        if not proven_no_trap_index(index, length):
            return False
        if self.bounds_audit_function is not None:
            bounds_audit.no_trap_index(self.bounds_audit_function, index, length, facts=self.proven, view=view)
        return True

    def element_from_facts(self, view, index):
        proposal = facts_rules.view_index_proven(self.proven, view, index)
        if proposal is not None and self.bounds_audit_function is not None:
            bounds_audit.element(self.bounds_audit_function, index, view, self.proven, proposal)
        return proposal is not None

    def proven_element_index(self, base, index):
        """True when a fact puts `index` below the length of the view `base`.

        The index is `i` or `i + k` with `i` a usize name and the fact
        `i + j < base.len` with `j >= k >= 0`. A stable view is a name; a
        slice or buffer in another name or in a field of a record name has
        facts that end where its length may change (bounds_facts.VolatileView).
        """
        view = base.attrs.get("binding") if base.kind == "name" else None
        if view is not None and view in self.stable_views:
            if facts_rules.call_index_proven(view, index, self.result_below_parameters):
                if self.bounds_audit_function is not None:
                    from crank_lang.ir import call_bounds_audit
                    call_bounds_audit.index(self.bounds_audit_function, self.ir, view, index)
                return True
            return bool(self.proven) and self.element_from_facts(view, index)
        if not self.proven or self.ty(base).name not in {"slice", "buffer"}:
            return False
        key = facts_rules.view_key(base)
        if key is None or facts_rules.key_binding(key) in self.view_blockers:
            return False
        return self.element_from_facts(facts_rules.VolatileView(key), index)
