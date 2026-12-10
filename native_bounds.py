"""Range facts that let the C emitter drop proven element checks.

A fact (view, index, k) says `index + k < view.len` holds at the current
point of emission. Facts come from dominating guards, the same ones the
direct Wasm emitter uses (see bound_facts in direct_wasm_memory):

- a while condition holds at the start of each body iteration;
- an if condition holds in its then-branch and fails in its else-branch;
- past `if c { ...; return }` the condition was false;
- the right operand of `a and b` runs only when `a` held, and of
  `a or b` only when `a` failed.

Only stable views count: immutable slice bindings whose address is never
taken, so their length cannot change while the function runs. A fact is
dropped before any statement that may write its index, and facts learned
inside a nested statement never outlive it.
"""


def _analysis():
    # Imported on first use: the Wasm emitter is only needed for its
    # target-neutral fact helpers.
    import direct_wasm_memory as memory
    return memory


# Parents under which a usize name is only read. A call argument is a copy
# unless it is lent with mut/move/ref (a prefix node) or bound to a
# readonly parameter (then the binding is address-taken and never holds a
# fact).
READING_PARENTS = frozenset({"index", "binary", "call", "return", "cast", "if", "while", "expr"})
READING_PREFIXES = frozenset({"-", "!", "not"})


def native_may_write(node, binding):
    """Whether `binding` appears in `node` anywhere but as a plain read.

    Wider than direct_wasm_memory.may_write: a let initializer, an
    assignment's right side and a by-value call argument also only read.
    Unknown parents count as writes."""
    from frontend import expression_children
    pending = [(node, None)]
    while pending:
        item, parent = pending.pop()
        if item.kind == "name" and item.attrs.get("binding") == binding:
            if parent is None:
                return True
            if parent.kind == "assign":
                if parent.children[0] is item:
                    return True
            elif parent.kind == "bind":
                if parent.attrs.get("borrow_alias"):
                    return True
            elif parent.kind == "prefix":
                if parent.value not in READING_PREFIXES:
                    return True
            elif parent.kind not in READING_PARENTS:
                return True
        pending.extend((child, item) for child in expression_children(item))
        pending.extend((child, item) for child in item.attrs.get("body", ()))
        pending.extend((child, item) for child in item.attrs.get("else", ()))
    return False


def breaks_out(body):
    """Whether a break in `body` can leave the loop that owns it."""
    pending = list(body)
    while pending:
        item = pending.pop()
        if item.kind == "break":
            return True
        if item.kind in {"while", "for"}:
            continue
        pending.extend(item.attrs.get("body", ()))
        pending.extend(item.attrs.get("else", ()))
    return False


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
        self.stable_views = memory.stable_view_bindings(fn, getattr(self, "address_taken", set()))
        self.proven = frozenset()
        self.remaining_views = {}
        self.operand_facts = {}

    def may_write_index(self, node, binding):
        if binding in getattr(self, "address_taken", ()):
            return True
        return native_may_write(node, binding)

    def stepped_facts(self, n):
        """Facts that still hold after `n` when it is `i += k` or `i -= k`.

        From `i + j < len`: after `i += k` with k <= j, `i + (j - k) < len`;
        after `i -= k`, `i + (j + k) < len`. Both steps are checked, so a
        step that wraps traps before the fact is used."""
        if not (n.kind == "assign" and n.value in {"+=", "-="} and self.proven):
            return frozenset()
        target, step = n.children
        if (target.kind != "name" or target.attrs.get("resolved") is None
                or target.attrs["resolved"].name != "usize"
                or step.kind != "literal" or type(step.value) is not int or step.value < 0):
            return frozenset()
        binding = target.attrs.get("binding")
        if binding in getattr(self, "address_taken", ()):
            return frozenset()
        k = step.value
        facts = set()
        for view, index, j in self.proven:
            if index != binding:
                continue
            if isinstance(view, tuple):
                # `i < L` survives a step down, or a zero step.
                if n.value == "-=" or k == 0:
                    facts.add((view, index, j))
            elif n.value == "+=":
                if j >= k:
                    facts.add((view, index, j - k))
            else:
                facts.add((view, index, j + k))
        return frozenset(facts)

    def drop_written_facts(self, n):
        """Forget facts whose index `n` may write; returns the facts kept."""
        if self.proven:
            may_write = self.may_write_index
            self.proven = frozenset(fact for fact in self.proven if not may_write(n, fact[1]))
        if self.remaining_views:
            may_write = self.may_write_index
            self.remaining_views = {key: span for key, span in self.remaining_views.items()
                                    if not may_write(n, span[1])}
        return self.proven

    def enter_statement(self, n):
        """Start collecting the checked reads `n` runs on every path; returns the outer state."""
        outer = self.sure_reads, self.learned_facts
        self.sure_reads = frozenset(_analysis().sure_indexes(n)) if self.stable_views else frozenset()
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
        return frozenset(fact for fact in learned if not may_write(n, fact[1]))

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
        memory = _analysis()
        facts = memory.bound_facts(condition, self.stable_views, self.remaining_views, holds=holds)
        return frozenset(facts)

    def refuted_facts(self, condition, statement):
        """Facts from index reads every disjunct of a false `condition` ran."""
        if not self.stable_views:
            return frozenset()
        return frozenset(_analysis().refuted_indexes(condition, statement, self.stable_views))

    def learn_after_statement(self, n, kept):
        """Facts that hold right after `n`, given `kept` held before it."""
        self.proven = kept
        if n.kind == "while" and not breaks_out(n.attrs.get("body") or ()):
            # Without a break the loop ends only when its condition fails, and
            # nothing runs between that test and the next statement.
            condition = n.children[0]
            self.proven = kept | self.refuted_facts(condition, n) | self.guard_facts(condition, holds=False)
        body = n.attrs.get("body") or ()
        otherwise = n.attrs.get("else") or ()
        exits = {"return", "break", "continue"}
        if n.kind == "if" and not n.attrs.get("match_scope") and body and body[-1].kind in exits:
            # Control reaches past `if c { ...; return }` only when c was
            # false: through no else, or through an else that wrote nothing
            # the facts name.
            condition = n.children[0]
            learned = self.refuted_facts(condition, n) | self.guard_facts(condition, holds=False)
            if otherwise:
                learned = frozenset(fact for fact in learned if not self.may_write_index(n, fact[1]))
            self.proven = kept | learned
        elif (n.kind == "if" and not n.attrs.get("match_scope") and otherwise
              and otherwise[-1].kind in exits):
            # Past `if c { ... } else { ...; return }` c held, unless the
            # then-branch wrote the index.
            self.proven = kept | frozenset(fact for fact in self.guard_facts(n.children[0])
                                           if not self.may_write_index(n, fact[1]))
        if self.stable_views:
            alias = _analysis().remaining_alias(n, self.stable_views)
            if alias is not None:
                self.remaining_views = {**self.remaining_views, n.attrs["binding"]: alias}

    def note_short_circuit(self, n):
        """Record facts for the right operand of `a and b` / `a or b`."""
        if n.value not in {"and", "or"}:
            return
        left, right = n.children
        if n.value == "and":
            may_write = self.may_write_index
            extra = frozenset(fact for fact in self.guard_facts(left) if not may_write(right, fact[1]))
        else:
            extra = self.refuted_facts(left, n)
        if extra:
            self.operand_facts = {**self.operand_facts, id(right): extra}

    def operand_extra_facts(self, operand):
        """Facts recorded for `operand` by note_short_circuit, consumed once."""
        extra = self.operand_facts.get(id(operand))
        if extra is not None:
            self.operand_facts = {key: value for key, value in self.operand_facts.items() if key != id(operand)}
        return extra

    def proven_array_index(self, index, size):
        """True when `index` is below a fixed array's `size`.

        A literal below the size, or a usize `i` or `i + k` with a fact
        `i < L` from a guard such that L + k <= size."""
        if index.kind == "literal":
            return type(index.value) is int and 0 <= index.value < size
        if index.kind == "name":
            name, offset = index, 0
        elif (index.kind == "binary" and index.value == "+" and index.children[0].kind == "name"
              and index.children[1].kind == "literal" and type(index.children[1].value) is int):
            name, offset = index.children[0], index.children[1].value
        else:
            return False
        if (not self.proven or name.attrs.get("resolved") is None or name.attrs["resolved"].name != "usize"
                or offset < 0 or name.attrs.get("binding") in getattr(self, "address_taken", ())):
            return False
        binding = name.attrs.get("binding")
        return any(isinstance(fact[0], tuple) and fact[0][0] == "limit" and fact[1] == binding
                   and fact[0][1] + offset <= size for fact in self.proven)

    def proven_element_index(self, base, index):
        """True when a fact puts `index` below the length of the view `base`.

        The index is `i` or `i + k` with `i` a usize name and the fact
        `i + j < base.len` with `j >= k >= 0`.
        """
        if not self.proven or base.kind != "name":
            return False
        view = base.attrs.get("binding")
        if view not in self.stable_views:
            return False
        if index.kind == "name":
            name, offset = index, 0
        elif (index.kind == "binary" and index.value == "+" and index.children[0].kind == "name"
              and index.children[1].kind == "literal" and isinstance(index.children[1].value, int)
              and not isinstance(index.children[1].value, bool)):
            name, offset = index.children[0], index.children[1].value
        else:
            return False
        if name.attrs.get("resolved") is None or name.attrs["resolved"].name != "usize" or offset < 0:
            return False
        binding = name.attrs.get("binding")
        return any(fact[0] == view and fact[1] == binding and fact[2] >= offset for fact in self.proven)
