"""Reachable control flow shared by interface summaries and independent descriptor replay."""


def _descriptor_flow(body, mutable, visit, after=None):
    """Propagate descriptor values over reachable edges, including labelled jumps.
    mutable: the bindings to follow, or a dict of what each one holds at the start."""
    loops = []

    def join(left, right):
        if left is None:
            return right
        if right is None:
            return left
        return {key: left[key] | right[key] for key in mutable}

    def walk(statements, state):
        for node in statements:
            if state is None:
                break
            kind = node.kind
            replacement = visit(node, state)
            if kind == "if":
                yes = walk(node.attrs["body"], state)
                no = walk(node.attrs["else"], state)
                state = join(yes, no)
            elif kind in {"with", "unsafe"}:
                state = walk(node.attrs["body"], state)
            elif kind in {"while", "for"}:
                # Entry includes the zero-trip path. Recompute the head
                # until no new parameter can reach a later iteration.
                head = state
                jumps = {"continue": None, "break": None}
                loops.append((node.attrs.get("label"), jumps))
                while True:
                    back = walk(node.attrs["body"], head)
                    merged = join(head, join(back, jumps["continue"]))
                    if merged == head:
                        break
                    head = merged
                loops.pop()
                if kind == "while" and head != state:
                    # The condition runs again with each back edge.
                    visit(node, head)
                state = join(head, jumps["break"])
            elif kind in {"break", "continue"}:
                for label, jumps in reversed(loops):
                    if node.value is None or label == node.value:
                        jumps[kind] = join(jumps[kind], state)
                        break
                return None
            elif kind in {"return", "fail"}:
                return None
            elif isinstance(replacement, dict):
                # A record write also replaces all tracked descendant fields.
                state = {**state, **replacement}
            elif replacement is not None:
                key, value = replacement
                state = {**state, key: frozenset(value)}
            if after is not None and state is not None:
                after[id(node)] = state
        return state

    try:
        walk(body, dict(mutable) if isinstance(mutable, dict) else {identity: frozenset({identity}) for identity in mutable})
    finally:
        # The recursive cell would otherwise retain visit and the expression
        # trees in its summary until the editor next runs cyclic collection.
        walk = None
