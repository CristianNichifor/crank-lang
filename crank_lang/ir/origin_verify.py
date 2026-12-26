"""A read-only lower bound on local storage origins and outstanding task loans.

This replay checks independently derivable roots at lifetime boundaries.
The separate place verifier checks simultaneous subslice loans.
"""
from collections import defaultdict, deque
from copy import deepcopy

from crank_lang.frontend.frontend import borrowed_type, dyn_loan_result, expression_children, holds_view
from crank_lang.frontend.task_forms import FLAG
from crank_lang.ir.pass_verify import failure


def _place(node):
    while node.kind in {"member", "index", "slice", "enum_borrow", "deref"} or (
            node.kind == "prefix" and node.value in {"ref", "mut", "move"}):
        node = node.children[0]
    return node.attrs.get("binding") if node.kind == "name" else None


def _walk(body):
    """The nodes of pass_verify.nodes(body), in its order, as one list.

    The replays below visit whole function bodies. Building the list here
    avoids resuming a generator and copying each operand list per node.
    """
    found = []
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        found.append(node)
        attrs = node.attrs
        for key in ("arms", "else", "body"):
            nested = attrs.get(key, ())
            if nested:
                pending.extend(reversed(nested))
        operands = expression_children(node)
        if operands:
            pending.extend(reversed(operands))
    return found


def _carries_view(ir, ty, known):
    if ty.name == "error":
        ty = ty.elem
    return ty.name == "slice" or (ty.name in ir.records and holds_view(
        ty, lambda value: ir.records.get(value.name),
        lambda value: [(field, field.attrs["type"]) for field in ir.records[value.name].children],
        known))


def imported_origins(ir, stage, *, lowered=False):
    """Check separately compiled interfaces before using their parameter indices.

    The exporting unit checked the body. The caller has only a typed stub
    and a frozen interface, so it can validate and replay that contract but
    cannot infer a stronger one. Static storage is never an operand index.
    """
    from crank_lang.semantics.origins import STATIC

    known, returned = {}, {}
    for name, facts in ir.imported.items():
        fn = ir.functions.get(name)
        if fn is None:
            failure(stage, name, None, "import has no concrete declaration")
        if fn.children:
            failure(stage, name, fn, "imported declaration unexpectedly has a body")
        result = fn.attrs["return"]
        origins = facts.origins
        if not (borrowed_type(result) or _carries_view(ir, result, known)):
            if origins is not None or (lowered and "return_origins" in fn.attrs):
                failure(stage, name, fn, "non-view import advertises return origins")
            continue
        if not isinstance(origins, tuple):
            failure(stage, name, fn, "imported view lacks an origin contract")
        params = fn.attrs["params"]
        for index in origins:
            if type(index) is not int or (index != STATIC and not 0 <= index < len(params)):
                failure(stage, name, fn, "invalid imported backing parameter")
            if index == STATIC:
                continue
            param = params[index]
            ty = param.attrs["type"]
            if fn.attrs.get("mut_result"):
                if not param.attrs["mutable"]:
                    failure(stage, name, param, "mutable imported result requires a mutable lender")
            elif param.attrs["mutable"]:
                record = ir.records.get(result.elem.name if result.name == "error" else result.name)
                writable = record and record.kind == "type" and any(
                    f.attrs["type"].name == "slice" and f.attrs.get("mutable") for f in record.children)
                if ty.name != "slice" or not writable:
                    failure(stage, name, param, "imported result cannot borrow this mutable operand")
            elif not (param.attrs.get("readonly") or borrowed_type(ty) or ty.name in {"slice", "str"}
                      or (dyn_loan_result(result) and param.attrs.get("dyn_trait")
                          and ty.name in ir.records and ir.records[ty.name].attrs.get("dyn_methods")
                          and not ir.records[ty.name].attrs.get("dyn_mut"))
                      or (not borrowed_type(result) and _carries_view(ir, ty, known))):
                failure(stage, name, param, "imported result borrows a by-value operand")
        if origins != tuple(sorted(set(origins))):
            failure(stage, name, fn, "noncanonical imported return origins")
        if lowered and fn.attrs.get("return_origins") != list(origins):
            failure(stage, name, fn, "imported return origins disagree with the interface")
        returned[name] = set(origins) - {STATIC}
    return returned


def _moving_views(body):
    """The mut rest: []T locals among these nodes. Each starts without a source: its declaration sets one."""
    return {node.attrs["binding"]: frozenset() for node in body
            if node.kind == "bind" and node.attrs.get("mutable") and node.attrs["resolved"].name == "slice"
            and not node.attrs.get("borrow_alias") and not node.attrs.get("alias_mutable")}


def _blocks(fn):
    """binding -> the blocks around its declaration, outermost first."""
    found = {param.attrs["binding"]: () for param in fn.attrs["params"]}
    pending = [(fn.children, ())]
    while pending:
        body, around = pending.pop()
        for node in body:
            for declared in node.attrs.get("bindings", ()) if node.kind == "destructure" else (node,) if node.kind == "bind" else ():
                found[declared.attrs["binding"]] = around
            for key in ("body", "else"):
                if node.attrs.get(key):
                    inner = around + ((id(node), key),)
                    pending.append((node.attrs[key], inner))
                    if node.kind == "for" and key == "body":
                        found[node.attrs["binding"]] = inner
    return found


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

    walk(body, dict(mutable) if isinstance(mutable, dict) else {identity: frozenset({identity}) for identity in mutable})


class DescriptorDefinitions:
    """Reachable RHS expressions, snapshot before each assignment.

    Use finite definition identities rather than growing offset expressions
    around a back edge. Entry parameters have no defining expression.
    """
    def __init__(self, fn, ir=None, listed=None):
        # `listed` holds the nodes of this unchanged body in _walk order.
        self.before, self.values, self.fixed = {}, {}, {}
        self.ir, self.aliases = ir, {}
        self.iterators = {}
        # A legal field path cannot revisit an inline record type. Also
        # bound malformed cycles that keep prepending the same member.
        self.max_fields = len(ir.records) if ir is not None else 0
        self.only = None  # (a record, the one assignment of it to look at), in apart_by_definition
        order, known = {}, {}
        paths = defaultdict(set)
        replaced, holders = set(), set()  # records with a mut []T field that are set again, and the names that hold views
        for param in fn.attrs["params"]:
            if param.attrs.get("mutable") and param.attrs["type"].name == "slice" and "binding" in param.attrs:
                paths[param.attrs["binding"]].add(())

        def tracked(ty):
            return ty.name == "slice" or (ir is not None and _carries_view(ir, ty, known))

        def target(node):
            fields = []
            while node.kind == "member":
                fields.append(node.value)
                node = node.children[0]
            key = node.attrs.get("binding") if node.kind == "name" else None
            root, prefix = self.aliases.get(key, (key, ()))
            return root, prefix + tuple(reversed(fields))

        for n in _walk(fn.children) if listed is None else listed:
            kind = n.kind
            if kind == "for" and "binding" in n.attrs:
                # An element write updates a value in the borrowed container.
                # It cannot redirect the iteration binding to a new address.
                borrowed = n.attrs.get("mutable") or n.attrs.get("borrow_alias")
                self.iterators[n.attrs["binding"]] = n.children[0] if borrowed else None
            elif kind == "bind" and n.children and "binding" in n.attrs:
                key = n.attrs["binding"]
                if n.attrs.get("alias_mutable") and not n.attrs.get("mutable") and tracked(n.attrs["resolved"]):
                    # An exclusive alias follows later writes to its place,
                    # unlike an ordinary let which snapshots the descriptor.
                    root, fields = target(n.children[0])
                    if root is not None and len(fields) <= self.max_fields:
                        self.aliases[key] = root, fields
                if not n.attrs.get("mutable"):
                    self.fixed[key] = n.children[0]
                elif tracked(n.attrs["resolved"]):
                    paths[key].add(())
            elif kind == "assign" and n.children[0].kind == "member" and tracked(n.children[0].attrs["resolved"]):
                key, fields = target(n.children[0])
                if key is not None:
                    paths[key].add(fields)
            if ir is None:
                continue
            if kind == "bind" and "binding" in n.attrs and tracked(n.attrs["resolved"]):
                holders.add(n.attrs["binding"])
            elif kind == "assign" and n.children[0].kind == "name":
                record = ir.records.get(n.children[0].attrs["resolved"].name)
                if record is not None and any(field.attrs.get("mutable") and field.attrs["type"].name == "slice" for field in record.children):
                    replaced.add(target(n.children[0])[0])

        def made(node, state):
            """The names that this statement sets -> the records whose present values their views came from."""
            key, fields = target(node.children[0]) if node.kind == "assign" else (node.attrs.get("binding"), ())
            found, changed = self.records_in(node.children[-1], state), {}
            if node.kind == "assign" and not fields and key in replaced:  # what came from its last value is of an earlier one now
                earlier = {held: state["made", held] for held in holders if key in state["made", held]}
                changed = {("made", held): records - {key} | {None} for held, records in earlier.items()}
                if key in found:
                    found = found - {key} | {None}
            if key in holders:
                changed["made", key] = found | state["made", key] if fields else found
            return changed

        def visit(node, state):
            for child in _walk(expression_children(node)):
                if child.kind == "name" and (target(child)[0] in paths or replaced and child.attrs.get("binding") in holders):
                    self.before[id(child)] = state
            changed = replace_paths(node, state)
            if replaced and node.children and node.kind in {"bind", "assign"}:
                return {**(changed or {}), **made(node, state)}
            return changed

        def replace_paths(node, state):
            if node.kind == "bind" and node.children:
                key, fields = node.attrs.get("binding"), ()
            elif node.kind == "assign":
                key, fields = target(node.children[0])
            else:
                return
            if key in paths and (not fields or fields in paths[key]):
                token = order.setdefault(id(node), len(order))
                self.values[token] = node.children[-1], len(fields)
                return {(key, path): frozenset({token}) for path in paths[key] if path[:len(fields)] == fields}

        self.replaced, self.holders, self.parameters = replaced, holders, {param.attrs.get("binding") for param in fn.attrs["params"]}
        if paths:
            start = {(key, path): frozenset({(key, path)}) for key in paths for path in paths[key]}
            if replaced:
                start.update({("made", key): frozenset() for key in holders})
            _descriptor_flow(fn.children, start, visit)

    def records_in(self, value, state):
        """The records set again in this function whose present value every view in this expression came from.
        None is among them if one view may come from an earlier value, or from a place that is not followed."""
        found = set()
        for name in _walk([value]):
            if name.kind != "name":
                continue
            key = name.attrs.get("binding")
            if key in self.aliases or self.iterators.get(key) is not None:
                found.add(None)
            elif key in self.replaced or key in self.holders:
                earlier = state.get(("made", key), {None})
                found |= earlier if key not in self.replaced else {None} if None in earlier else {key}
            elif key not in self.parameters and "resolved" in name.attrs and _carries_view(self.ir, name.attrs["resolved"], {}):
                found.add(None)
        return frozenset(found)

    def apart_by_definition(self, left, right, apart):
        """Whether apart() holds for each value, by itself, of one record that the views in both expressions
        came from. The fields of a record are set together: out of one assignment never meets text of another."""
        shared, states = [], []
        for value in (left, right):
            state = next((self.before[id(name)] for name in _walk([value]) if id(name) in self.before), None)
            if state is None:
                return False
            shared.append(self.records_in(value, state))
            states.append(state)
        if None in shared[0] | shared[1]:
            return False

        def holds(key):
            for token in states[0].get((key, ()), ()):
                self.only = key, token
                if not apart():
                    return False
            return bool(states[0].get((key, ())))

        try:
            return any(holds(key) for key in sorted(shared[0] & shared[1]))
        finally:
            self.only = None

    def _sources(self, name, fields):
        state = self.before.get(id(name), {})
        binding = name.attrs.get("binding")
        key, prefix = self.aliases.get(binding, (binding, ()))
        fields = prefix + fields
        # Use the deepest written prefix. Parent writes reset its definition
        # and a sibling write leaves it alone, including across branch joins.
        for depth in range(len(fields), -1, -1):
            tokens = state.get((key, fields[:depth]))
            if tokens and self.only is not None and self.only[0] == key:
                others = state.get((key, ()), frozenset()) - {self.only[1]}
                tokens = tokens - others
            if tokens:
                for token in sorted(tokens, key=lambda x: x if isinstance(x, int) else -1):
                    source, skip = self.values.get(token, (None, 0))
                    if source is None and binding in self.aliases:
                        yield self.fixed[binding], fields[len(prefix):]
                    else:
                        yield source, fields[skip:]
                return

    def reaching(self, name):
        return tuple(source for source, _ in self._sources(name, ()))

    def receiver_sources(self, value, fields):
        """Trace only independently recovered sources, never an enclosing range
        used as a conservative fallback by the overlap checker.
        """
        from crank_lang.ir.descriptor_results import sources
        for source, path, _, widened in sources(self.ir, self, value, fields):
            if not widened:
                yield source, path


class OriginEvidence:
    def __init__(self, ir, stage, *, verify_drops=False, bodies=None):
        self.ir, self.stage = ir, stage
        self.bodies = bodies
        self.backing = {}
        self.view_origins = {}
        self.local_storage = set()
        self.loans_after = {}
        self.before = {}
        self.after = {}
        self.returned = imported_origins(ir, stage, lowered=True) if ir.imported else {}
        self.view_types = {}
        self.replay_view_results()
        for name, function in ir.functions.items():
            if name in ir.imported:
                continue
            self.name = name
            self.parameters = {param.attrs["binding"]: param for param in function.attrs["params"]}
            mutable = {key: frozenset({key}) for key, p in self.parameters.items()
                       if p.attrs.get("mutable") and p.attrs["type"].name == "slice"}
            if name in ir.moving_views:
                self.blocks = _blocks(function)
                mutable.update(_moving_views(self.listed(function)))
            if mutable:
                self.result_roots(function.children, mutable, capture=True)
                self.view_origins.clear()
            self.followed = mutable
            self.handles = set()
            self.block(function.children, {})
            if verify_drops:
                self.check_drops(function)
        # The listing belongs to the pass that supplied it, not to the evidence.
        self.bodies = None

    def listed(self, fn):
        return _walk(fn.children) if self.bodies is None else self.bodies.of(fn)

    def carries_view(self, ty):
        return _carries_view(self.ir, ty, self.view_types)

    def replay_view_results(self):
        """Infer slice and aggregate lenders from concrete bodies, including recursive calls.

        Parameter positions are the only facts propagated between functions.
        Each new position revisits its callers, independent of declaration order.
        Never seed the replay from the summary being checked.
        """
        callers = defaultdict(set)
        redirects = {}
        for name, fn in self.ir.functions.items():
            if name in self.ir.imported or not self.carries_view(fn.attrs["return"]):
                continue
            self.returned[name] = set()
            redirects[name] = {param.attrs["binding"]: frozenset({param.attrs["binding"]}) for param in fn.attrs["params"]
                               if param.attrs["type"].name == "slice" and param.attrs.get("mutable")}
            if name in self.ir.moving_views:
                redirects[name].update(_moving_views(self.listed(fn)))
            for node in self.listed(fn):
                if node.kind == "call" and not node.attrs.get("indirect"):
                    callers[self.ir.call_parts(node)[0]].add(name)

        work = deque(redirects)
        queued = set(work)
        while work:
            name = work.popleft()
            self.name = name
            queued.remove(name)
            fn = self.ir.functions[name]
            params = fn.attrs["params"]
            self.parameters = {param.attrs["binding"]: param for param in params}
            positions = {param.attrs["binding"]: i for i, param in enumerate(params)
                         if param.attrs["binding"] in redirects[name] or
                         (self.carries_view(param.attrs["type"]) and not param.attrs.get("mutable"))}
            roots = self.result_roots(fn.children, redirects[name])
            self.view_origins.clear()
            added = {positions[root] for root in roots if root in positions} - self.returned[name]
            if not added:
                continue
            if not added.issubset(fn.attrs.get("return_origins", ())):
                kind = "slice" if fn.attrs["return"].name == "slice" else "view"
                failure(self.stage, name, fn, f"{kind} result omits a backing parameter")
            self.returned[name].update(added)
            for caller in sorted(callers[name] - queued):
                work.append(caller)
                queued.add(caller)

    def result_roots(self, body, mutable, *, capture=False):
        """Replay the sources of redirected slice descriptors at each use."""
        roots = set()

        def visit(node, state):
            self.view_origins.update(state)
            if capture:
                self.before[id(node)] = state
            if node.kind == "return" and node.children:
                roots.update(self.view_roots(node.children[0]))
            elif node.kind == "assign" and node.children[0].kind == "name":
                identity = node.children[0].attrs["binding"]
                if identity in mutable:
                    replacement = self.view_roots(node.children[1])
                    self.verify_roots(node, replacement, self.ir.binding_info[identity].get("origins", ()),
                                      f"redirect of {node.children[0].value!r}")
                    if capture and identity not in self.parameters:
                        self.verify_scope(node, identity, replacement)
                    return identity, replacement
            elif node.kind == "bind" and node.children:
                identity = node.attrs["binding"]
                ty = node.attrs["resolved"]
                if node.attrs.get("borrow_alias") or node.attrs.get("alias_mutable"):
                    self.view_origins[identity] = self.place_roots(node.children[0])
                elif self.carries_view(ty) or borrowed_type(ty):
                    if not node.attrs.get("mutable"):
                        self.view_origins[identity] = self.view_roots(node.children[0])
                    elif identity in mutable:
                        return identity, self.view_roots(node.children[0])
                elif ty.name not in {"Arena", "Allocator"}:
                    self.local_storage.add(identity)

        _descriptor_flow(body, mutable, visit, self.after if capture else None)
        return roots

    def check_drops(self, function):
        from crank_lang.semantics.liveness import live_block

        original = self.listed(function)
        if not any(node.kind == "drop" for node in original):
            return
        copied = deepcopy(function.children)
        live_block(copied)
        for actual, replayed in zip(original, _walk(copied), strict=True):
            if actual.kind == "drop" and actual.attrs.get("binding") in self.retained(
                    actual, replayed.attrs.get("live_after", ())):
                failure(self.stage, self.name, actual, f"cleanup would destroy live backing storage {actual.value!r}")


    def verify_roots(self, node, roots, advertised, description):
        missing = roots - set(advertised)
        if missing:
            labels = ", ".join(sorted(repr(self.ir.binding_info[root]["name"]) for root in missing))
            failure(self.stage, self.name, node, f"{description} omits backing storage {labels}")

    def verify_scope(self, node, identity, roots):
        """A view that is set again shows only storage declared in its own block or outside it."""
        around = self.blocks[identity]
        for root in sorted(roots):
            if self.blocks[root] != around[:len(self.blocks[root])]:
                failure(self.stage, self.name, node, f"{node.children[0].value!r} is set to a view of "
                        f"{self.ir.binding_info[root]['name']!r}, whose block ends before it")

    def place_roots(self, place):
        """Replay a stable place without trusting binding_info's origin sets.

        A reborrow keeps the address of the immediate alias live, but the
        borrowed value forwards the original lenders, not the intervening
        descriptors. Never guess a mutable descriptor's current backing.
        """
        owner = _place(place)
        if owner in self.view_origins:
            return self.view_origins[owner]
        if owner in self.local_storage:
            return {owner}
        param = self.parameters.get(owner)
        if param is not None and not (param.attrs.get("mutable") and
                                      self.carries_view(param.attrs["type"])):
            return {owner}
        return set()

    def view_roots(self, expression):
        kind = expression.kind
        if kind == "name":
            identity = expression.attrs.get("binding")
            if identity is None:
                return set()
            if identity in self.view_origins:
                return self.view_origins[identity]
            param = self.parameters.get(identity)
            # A mutable slice parameter may have been redirected since entry.
            if param is not None and not param.attrs.get("mutable"):
                return {identity}
            ty = expression.attrs.get("resolved")
            if ty is not None and ty.name in {"array", "buffer"}:
                return {identity}
        elif kind == "record":
            # Use declared field types. A scalar field may itself read another
            # slice (e.g. data.len) without retaining any of its storage.
            roots = set()
            for field in self.ir.records[expression.attrs["resolved"].name].children:
                if self.carries_view(field.attrs["type"]):
                    roots.update(self.view_roots(expression.attrs["fields"][field.value]))
            return roots
        elif kind == "variant":
            for child in expression.children:
                if self.carries_view(child.attrs["resolved"]):
                    return self.view_roots(child)
        elif kind in {"member", "index", "deref"} and _place(expression) in self.view_origins:
            return self.place_roots(expression)
        elif kind in {"member", "enum_take"} and self.carries_view(expression.attrs["resolved"]):
            return self.view_roots(expression.children[0])
        elif kind == "slice":
            base = expression.children[0]
            ty = base.attrs.get("resolved")
            if ty is not None and ty.name in {"array", "buffer", "slice"}:
                return self.view_roots(base)
        elif kind == "prefix" and expression.value == "ref":
            return self.place_roots(expression) or self.view_roots(expression.children[0])
        elif kind == "prefix" and expression.value in {"mut", "move", "try"}:
            return self.view_roots(expression.children[0])
        elif kind == "call" and not expression.attrs.get("indirect"):
            callee, args = self.ir.call_parts(expression)
            if callee in self.returned:
                roots = set()
                for index in self.returned[callee]:
                    if index >= len(args):
                        failure(self.stage, self.name, expression, "slice result has no backing operand")
                    roots.update(self.view_roots(args[index]))
                return roots
            if callee in {"view", "arena_from_slice", "allocator_of"} and args:
                ty = args[0].attrs.get("resolved")
                if callee != "view" or ty is None or ty.name != "str":
                    return self.view_roots(args[0])
        return set()

    def bind(self, node, pending):
        identity = node.attrs["binding"]
        value = node.children[0]
        if "task_spawn" in value.attrs:
            callee, arguments = self.ir.call_parts(value)
            function = self.ir.functions.get(callee)
            if function is None:
                return
            parameters = function.attrs["params"]
            if len(parameters) != len(arguments):
                failure(self.stage, self.name, value, f"task {node.value!r} has the wrong number of operands")
            held = set()
            for parameter, argument in zip(parameters, arguments):
                if parameter.value.startswith(FLAG):
                    continue
                ty = parameter.attrs["type"]
                by_address = (parameter.attrs["mutable"] or parameter.attrs.get("readonly")
                              or parameter.attrs.get("ref_capture") or borrowed_type(ty))
                if by_address:
                    owner = _place(argument)
                    if owner is not None:
                        held.add(owner)
                if ty.name == "slice" or by_address:
                    held.update(self.view_roots(argument))
            self.verify_roots(value, held, value.attrs.get("task_holds", ()), f"task {node.value!r} loan")
            self.verify_roots(node, held, self.ir.binding_info[identity].get("origins", ()),
                              f"task handle {node.value!r} origin")
            self.handles.add(identity)
            pending[identity] = self.closure(held)
            return
        ty = node.attrs["resolved"]
        alias = node.attrs.get("borrow_alias") or node.attrs.get("alias_mutable")
        if ty.name == "slice" and node.attrs.get("mutable") and not alias and identity not in self.followed:
            failure(self.stage, self.name, node, f"the assignments of {node.value!r} were not followed")
        if alias:
            owner = _place(value)
            lenders = self.place_roots(value)
            self.view_origins[identity] = lenders
            roots = lenders | ({owner} if owner is not None else set())
        elif ty.name in {"Arena", "Allocator"} or self.carries_view(ty) or borrowed_type(ty):
            roots = self.view_roots(value)
        else:
            self.local_storage.add(identity)
            return
        if roots:
            self.verify_roots(node, roots, self.ir.binding_info[identity].get("origins", ()),
                              f"binding {node.value!r} origin")
            # Mutable descriptors may change their backing after this bind.
            if alias or not node.attrs.get("mutable"):
                self.backing[identity] = roots
            if not alias and not node.attrs.get("mutable") and (self.carries_view(ty) or borrowed_type(ty)):
                self.view_origins[identity] = roots

    def writable_place(self, place):
        # E713 excludes writable indexed storage of view descriptors.
        # Constant tables may hold views, but never admit exclusive access.
        while place.kind in {"index", "member", "slice", "deref", "enum_borrow"}:
            if place.kind == "index" and self.carries_view(place.attrs["resolved"]):
                failure(self.stage, self.name, place, "writable indexed element contains a stored view")
            place = place.children[0]

    def expression(self, node, pending):
        kind = node.kind
        if kind == "prefix":
            if node.value == "mut":
                self.writable_place(node.children[0])
        elif kind == "binary" and node.value in {"and", "or", "catch"}:
            left, right = node.children
            self.expression(left, pending)
            # The right operand may run, but cannot end an obligation on
            # the path that skips it.
            self.expression(right, pending.copy())
            return
        for child in expression_children(node):
            # A name or literal without operands has nothing to replay.
            if child.children or child.kind not in {"name", "literal"} or child.attrs.get("fields"):
                self.expression(child, pending)
        if kind == "prefix" and node.value == "move" and node.children[0].kind == "name":
            operand = node.children[0]
            identity = operand.attrs.get("binding")
            if identity in self.handles:
                pending.pop(identity, None)
            elif any(identity in roots for roots in pending.values()):
                failure(self.stage, self.name, node, f"move would invalidate outstanding loan of {operand.value!r}")

    def block(self, body, incoming):
        pending = incoming.copy()
        launched = set()
        before = self.before
        for node in body:
            kind = node.kind
            if before:
                state = before.get(id(node))
                if state:
                    self.view_origins.update(state)
            if kind == "assign" or kind == "bind" and node.attrs.get("alias_mutable"):
                self.writable_place(node.children[0])
            if kind == "for" and node.attrs.get("mutable"):
                if self.carries_view(node.children[0].attrs["resolved"].elem):
                    failure(self.stage, self.name, node, "writable indexed element contains a stored view")
            if kind != "defer":
                for child in expression_children(node):
                    self.expression(child, pending)
            if kind == "bind":
                self.bind(node, pending)
                identity = node.attrs["binding"]
                if identity in pending:
                    launched.add(identity)
            elif kind == "drop":
                target = node.attrs.get("binding")
                if pending and any(target in roots for roots in pending.values()):
                    failure(self.stage, self.name, node, f"cleanup would invalidate outstanding loan of {node.value!r}")
            elif kind == "if":
                yes = self.block(node.attrs["body"], pending)
                condition = node.children[0]
                if condition.kind == "literal" and condition.value is True:
                    pending = yes
                else:
                    no = self.block(node.attrs["else"], pending)
                    pending = None if yes is None and no is None else {**(yes or {}), **(no or {})}
            elif kind in {"with", "unsafe"}:
                pending = self.block(node.attrs["body"], pending)
            elif kind in {"for", "while"}:
                self.block(node.attrs["body"], pending)
            if pending is None:
                return None
            if kind in {"return", "break", "continue"}:
                leaving = pending.keys() if kind == "return" else launched & pending.keys()
                self.check_exit(node, leaving)
                return None
            if pending:
                self.loans_after[id(node)] = set().union(*pending.values())
        if launched:
            self.check_exit(body[-1], launched & pending.keys())
        return pending

    def check_exit(self, node, outstanding):
        if outstanding:
            handles = ", ".join(sorted(repr(self.ir.binding_info[handle]["name"]) for handle in outstanding))
            failure(self.stage, self.name, node, f"scope exits before concrete join of {handles}")

    def retained(self, node, live):
        """Close independently observed live bindings over their backing."""
        live = set(live)
        held = live | self.loans_after.get(id(node), set())
        for key, roots in self.after.get(id(node), {}).items():
            if key in live:
                held.update(roots)
        return self.closure(held)

    def closure(self, roots):
        found = set(roots)
        pending = list(found)
        while pending:
            fresh = self.backing.get(pending.pop(), set()) - found
            found.update(fresh)
            pending.extend(fresh)
        return found
