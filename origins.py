"""Inferred origin sets for non-owning, read-only views.

A returned view may originate only from read-only slice parameters. Local views
pin all possible backing bindings until their final use. The analysis is deliberately
conservative about branches, loops, fields of the same root, and ambient contexts.
"""
from collections import defaultdict, deque
from frontend import borrowed_type, Fault, BUFFER_MUTATION_INTRINSICS, TYPE_OPERAND_POSITIONS, BYTEBUF_MUTATION_INTRINSICS, ARENA_INTRINSICS, ALLOCATOR_INTRINSICS
from liveness import expression_children
from ownership import owns

TEMPORARY = -1
CONTEXT = -2
EXPIRED = -3


class Origins:
    def __init__(self, ir, *, _analysis_reuse=None):
        if _analysis_reuse is not None:
            from incremental_functions import _Transaction
            if type(_analysis_reuse) is not _Transaction:
                raise TypeError("Analysis reuse requires the compiler's private transaction")
        self._analysis_reuse = _analysis_reuse
        self.ir = ir
        self.info = ir.binding_info
        self.summaries = {name: set() for name, fn in ir.functions.items()
                          if fn.attrs["return"].name == "slice" or borrowed_type(fn.attrs["return"])}
        self.enforce = False
        self.views = {}
        self.live = set()
        self.forced_loans = set()
        self.returned = set()
        self.function = None

    def fail(self, code, message, node):
        raise Fault(code, message, node.token)

    def place_identity(self, node):
        while node.kind in {"member", "index", "slice", "enum_borrow", "prefix", "deref"}:
            node = node.children[0]
        return node.attrs.get("binding") if node.kind == "name" else None

    def iteration_permissions(self, node):
        return self.iteration_places.get(self.place_identity(node), set())

    def ancestors(self, identity):
        result = set()
        identity = self.parents.get(identity)
        while identity is not None and identity not in result:
            result.add(identity)
            identity = self.parents.get(identity)
        return result

    def suspended(self, identity):
        # An authority is suspended while any live descendant reborrows through it,
        # however many levels below.
        return any(identity in self.ancestors(other) for other in self.iterations)

    def check_descriptor_locks(self, roots, node):
        # A writable descriptor redirected onto storage while an alias or mutable
        # iteration held it keeps that storage exclusive for as long as it is live,
        # after the granting scope ends. Only the descriptor itself may reach it.
        holder = self.place_identity(node)
        for identity, backing in self.locks.items():
            if (identity != holder and identity in self.live and identity in self.active
                    and roots & backing):
                self.fail("E172", "Access overlaps storage held by a live redirected slice", node)

    def check_iteration_access(self, roots, node):
        if not self.enforce:
            return
        self.check_descriptor_locks(roots, node)
        if not self.iterations:
            return
        # Grants naming an expired or suspended authority authorize nothing. The
        # exercising authority also covers its ancestors, which it borrowed from.
        allowed = set()
        for grant in self.iteration_permissions(node):
            if grant in self.iterations and not self.suspended(grant):
                allowed.add(grant)
                allowed |= self.ancestors(grant)
        if any(roots & backing for identity, backing in self.iterations.items()
               if identity not in allowed):
            self.fail("E172", "Access overlaps an exclusive iteration", node)

    def writable_backing(self, node):
        identity = self.place_identity(node)
        if identity in self.redirects:
            return self.redirects[identity][1]
        return identity is not None and (self.info[identity]["mutable"] or identity in self.parents)

    def require_writable_redirect(self, node):
        identity = self.place_identity(node)
        if self.enforce and identity in self.redirects and not self.redirects[identity][1]:
            self.fail("E172", "Cannot write through a slice redirected to read-only backing", node)

    def loans(self):
        result = set(self.forced_loans)
        for identity in self.live & self.active:
            if identity in self.views and not self.info[identity]["mutable"] and identity not in self.parents:
                result.update(self.views[identity])
            if identity in self.redirects:
                roots, writable = self.redirects[identity]
                if not writable:
                    result.update(roots)
        return result

    def check_read(self, roots, exclusive, node):
        self.check_iteration_access(roots, node)
        if self.enforce and roots & exclusive:
            self.fail("E172", "Read overlaps an exclusive argument or active mutation", node)

    def check_write(self, roots, borrowed, exclusive, node):
        self.check_iteration_access(roots, node)
        if self.enforce and roots & (self.loans() | borrowed | exclusive):
            names = [self.info[r]["name"] for r in sorted(roots) if r >= 0]
            self.fail("E172", f"Cannot mutate or move {', '.join(names) or 'storage'} while a read-only view or argument is live", node)

    def expression(self, node, borrowed=frozenset(), exclusive=frozenset()):
        kind = node.kind
        if kind == "name":
            identity = node.attrs.get("binding")
            if identity is None:
                roots = {CONTEXT} if node.value == "context" else set()
            elif identity in self.redirects:
                roots, _ = self.redirects[identity]
                if self.enforce and not roots <= self.active:
                    self.fail("E171", "A redirected slice must still refer to live backing storage", node)
            else:
                roots = set(self.views.get(identity, {identity}))
            self.check_read(roots, exclusive, node)
            return roots
        if kind in {"member", "index", "slice", "enum_borrow", "deref"}:
            roots = self.expression(node.children[0], borrowed, exclusive)
            for child in node.children[1:]:
                self.expression(child, borrowed | roots, exclusive)
            return roots
        if kind == "prefix":
            roots = self.expression(node.children[0], borrowed, exclusive)
            if node.value == "move":
                if node.children[0].attrs["resolved"].name == "slice" or borrowed_type(node.children[0].attrs["resolved"]): return roots
                held = set(borrowed)
                for identity in self.live & self.active:
                    if identity in self.redirects:
                        held.update(self.redirects[identity][0])
                self.check_write(roots, held, exclusive, node.children[0])
                return {TEMPORARY}
            if node.value == "ref": return roots
            if node.value == "try":
                self.check_defers(0)
                return roots
            return set()
        if kind == "call":
            return self.call(node, borrowed, exclusive)
        if kind == "binary":
            left = self.expression(node.children[0], borrowed, exclusive)
            left_type = node.children[0].attrs["resolved"]
            keep = left if left_type.name == "slice" or borrowed_type(left_type) or owns(left_type,self.ir.records) else set()
            right = self.expression(node.children[1], borrowed | keep, exclusive)
            return left | right if node.value == "catch" and borrowed_type(node.attrs["resolved"]) else set()
        for child in expression_children(node):
            self.expression(child, borrowed, exclusive)
        if node.attrs.get("resolved") and node.attrs["resolved"].name in {"array", "buffer"}:
            return {TEMPORARY}
        if kind == "record":
            return {TEMPORARY}
        return set()

    def call(self, node, borrowed, exclusive):
        name, arguments = self.ir.call_parts(node)
        if name == "native_allocator": return set()
        function = self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
        held = set(borrowed)
        writes = set(exclusive)
        actual_origins = []
        for index, argument in enumerate(arguments):
            if index == TYPE_OPERAND_POSITIONS.get(name):
                actual_origins.append(set())
                continue
            parameter = function.attrs["params"][index] if function else None
            mutable = (parameter is not None and parameter.attrs["mutable"]) or (
                name in BUFFER_MUTATION_INTRINSICS | BYTEBUF_MUTATION_INTRINSICS | (ARENA_INTRINSICS - {"arena"}) | (ALLOCATOR_INTRINSICS - {"system_allocator"}) | {"bytebuf_with_capacity_in"} and index == 0
            )
            actual = argument.children[0] if mutable else argument
            roots = self.expression(actual, held, writes)
            actual_origins.append(roots)
            if mutable:
                self.require_writable_redirect(actual)
                self.check_write(roots, held, writes, actual)
                writes.update(roots)
            else:
                # Slice arguments and builtin inspection keep storage borrowed for
                # the entire call, including evaluation of later arguments.
                is_view = parameter is not None and (parameter.attrs["type"].name == "slice" or borrowed_type(parameter.attrs["type"]) or parameter.attrs.get("readonly"))
                inspected = not function and name in {"view", "print", "assert_eq", "clone", "write_stdout", "write_stderr", "read_host_file", "write_host_file", "allocator_read_host_file"}
                if is_view or inspected:
                    held.update(roots)
        if function and function.attrs.get("using"):
            self.check_write({CONTEXT}, held, writes, node)
        if name in {"view", "arena_from_slice"}:
            return actual_origins[0]
        if name in self.summaries:
            result = set()
            for index in self.summaries[name]:
                if index < 0:
                    result.add(TEMPORARY)
                elif function.attrs['params'][index].attrs.get('readonly') and not self.stable_ref_result_argument(
                        arguments[index], function.attrs['params'][index].attrs['type']):
                    result.add(TEMPORARY)
                else:
                    result.update(actual_origins[index])
            return result
        return {TEMPORARY} if node.attrs["resolved"].name in {"array", "buffer"} else set()

    def stable_ref_result_argument(self, node, target):
        # A readonly call may materialize an expression or adaptation. That
        # call-local storage must not back a returned view.
        if node.attrs.get('resolved') != target:
            return False
        def place(value):
            if value.kind == 'deref': return True
            if value.kind == 'name':
                return value.attrs.get('binding') is not None
            if value.kind in {'member', 'index', 'enum_borrow'}:
                if (value.kind == 'member' and value.value == 'len'
                        and value.children[0].attrs['resolved'].name in {'array', 'buffer', 'slice', 'str'}):
                    return False
                return place(value.children[0])
            return False
        return place(node)

    def returned_parameter(self, root, info):
        return (info['kind'] == 'parameter' and not info['mutable']
                and (info['type'].name == 'slice' or borrowed_type(info['type']) or root in self.readonly_parameters))

    def validate_view(self, roots, node, returned=False):
        if not self.enforce:
            return
        if not roots or roots & {TEMPORARY, CONTEXT, EXPIRED}:
            self.fail("E171", "A view must refer to stable local storage or a read-only slice parameter, not a temporary or context", node)
        if returned:
            for root in roots:
                info = self.info[root]
                if not self.returned_parameter(root, info):
                    self.fail("E171", "Returned views may originate only from read-only slice or ref parameters; this path refers to local, owned, or mutable storage", node)

    def bind_origins(self, node, roots):
        if roots or node.attrs["resolved"].name != "error": self.validate_view(roots, node)
        identity = node.attrs["binding"]
        self.views[identity] = roots
        self.info[identity]["origins"] = set(roots)
        # The initializer has already checked each read, including the actual
        # arguments of any helper forwarding a slice.
        self.iteration_places[identity] = {iterator for iterator, backing in self.iterations.items()
                                          if roots & backing}

    def bind_mutable_alias(self, node):
        place = node.children[0]
        roots = self.expression(place)
        self.require_writable_redirect(place)
        self.check_write(roots, set(), set(), place)
        self.register_authority(node.attrs["binding"], place, roots)

    def register_authority(self, identity, place, roots):
        parent = self.place_identity(place)
        self.parents[identity] = parent if parent in self.iterations else None
        self.views[identity] = roots
        self.info[identity]["origins"] = set(roots)
        self.iterations = {**self.iterations, identity: roots}
        self.iteration_places[identity] = {identity}
        if self.scopes:
            self.scopes[-1][2] = self.iterations

    def bind_alias(self, node, roots):
        self.bind_origins(node, roots)
        self.forced_loans.update(roots)

    @staticmethod
    def join_redirects(left, right):
        if left is None:
            return right
        if right is None:
            return left
        return {key: (roots | right[key][0], writable and right[key][1])
                for key, (roots, writable) in left.items()}

    def leave_scope(self, active):
        # A loop can create a new binding at the same declaration on its next
        # iteration. A descriptor into the prior instance stays expired.
        return {key: (roots if roots <= active else (roots & active) | {EXPIRED}, writable)
                for key, (roots, writable) in self.redirects.items()}

    def check_defers(self, start):
        saved = self.active, self.forced_loans, self.iterations, self.live
        for active, loans, _, deferred in reversed(self.scopes[start:]):
            self.active, self.forced_loans = active, loans
            for node, self.iterations in reversed(deferred):
                self.live = set(node.attrs["deferred_live"])
                self.expression(node.children[0])
        self.active, self.forced_loans, self.iterations, self.live = saved

    def loop(self, node):
        source = node.children[0]
        entry = self.redirects.copy()
        outer_loans, outer_iterations = self.forced_loans, self.iterations
        initial = ()
        if node.kind == "for":
            roots = self.expression(source)
            identity = node.attrs["binding"]
            initial = (identity,)
            self.forced_loans = outer_loans.copy()
            if node.attrs.get("borrow_alias") and not node.attrs.get("alias_mutable"):
                self.bind_alias(node, roots)
            elif node.attrs["mutable"]:
                self.require_writable_redirect(source)
                self.check_write(roots, set(), set(), source)
                self.views[identity] = roots
                self.info[identity]["origins"] = set(roots)
                self.iteration_places[identity] = self.iteration_permissions(source) | {identity}
                self.iterations = {**outer_iterations, identity: roots}
                parent = self.place_identity(source)
                self.parents[identity] = parent if parent in outer_iterations else None
            elif source.attrs["resolved"].name in {"slice", "buffer"}:
                self.forced_loans.update(roots)
        head = entry
        while True:
            self.redirects = head.copy()
            self.live = set(node.attrs["live_before"])
            if node.kind == "while":
                self.expression(source)
            jumps = {"break": None, "continue": None}
            self.loop_exits.append((len(self.scopes), self.active, jumps))
            reaches_back = self.block(node.attrs["body"], initial)
            self.loop_exits.pop()
            back = self.join_redirects(jumps["continue"], self.redirects if reaches_back else None)
            next_head = self.join_redirects(entry, back)
            if next_head == head:
                self.redirects = self.join_redirects(head, jumps["break"])
                break
            head = next_head
        self.forced_loans, self.iterations = outer_loans, outer_iterations

    def block(self, body, initial=()):
        outer_active, outer_loans, outer_iterations = self.active, self.forced_loans, self.iterations
        self.active = outer_active.union(initial)
        self.forced_loans = outer_loans.copy()
        deferred = []
        self.scopes.append([self.active, self.forced_loans, self.iterations, deferred])
        falls_through = True
        for node in body:
            self.live = set(node.attrs.get("live_before", ()))
            if node.kind == "bind" and node.attrs.get("alias_mutable"):
                self.bind_mutable_alias(node)
                self.active.add(node.attrs["binding"])
            elif node.kind == "bind":
                roots = self.expression(node.children[0])
                if node.attrs.get("borrow_alias"):
                    self.bind_alias(node, roots)
                elif node.attrs["resolved"].name == "slice" or borrowed_type(node.attrs["resolved"]):
                    self.bind_origins(node, roots)
                elif node.attrs["resolved"].name == "Arena" and roots:
                    # Retain backing storage without treating Arena operations
                    # as reads/writes through an ordinary byte-view descriptor.
                    self.info[node.attrs["binding"]]["origins"] = set(roots)
                self.active.add(node.attrs["binding"])
            elif node.kind == "destructure":
                self.expression(node.children[0])
                for binding in node.attrs["bindings"]:
                    self.active.add(binding.attrs["binding"])
            elif node.kind == "assign":
                left, right = node.children
                identity = left.attrs.get("binding")
                if left.kind == "name" and identity in self.redirects:
                    roots = self.expression(right)
                    self.validate_view(roots, right)
                    self.redirects[identity] = (roots, self.writable_backing(right))
                    if self.redirects[identity][1] and any(roots & backing for backing in self.iterations.values()):
                        self.locks[identity] = self.locks.get(identity, set()) | roots
                    self.info[identity]["origins"].update(roots)
                else:
                    roots = self.expression(left)
                    self.require_writable_redirect(left)
                    self.check_write(roots, set(), set(), left)
                    self.expression(right)
            elif node.kind == "return":
                roots = self.expression(node.children[0]) if node.children else set()
                if self.function.attrs["return"].name == "slice" or borrowed_type(self.function.attrs["return"]):
                    if roots or self.function.attrs["return"].name != "error": self.validate_view(roots, node, returned=True)
                    self.returned.update(roots)
                self.check_defers(0)
                falls_through = False
                break
            elif node.kind == "if":
                self.expression(node.children[0])
                before = self.redirects.copy()
                yes = self.redirects if self.block(node.attrs["body"]) else None
                self.redirects = before
                no = self.redirects if self.block(node.attrs["else"]) else None
                joined = self.join_redirects(yes, no)
                if joined is None:
                    falls_through = False
                    break
                self.redirects = joined
            elif node.kind in {"for", "while"}:
                self.loop(node)
            elif node.kind in {"with", "unsafe"}:
                if node.kind == "with": self.expression(node.children[0])
                if not self.block(node.attrs["body"]):
                    falls_through = False
                    break
            elif node.kind == "defer":
                deferred.append((node, self.iterations))
            elif node.kind in {"break", "continue"}:
                scope, active, jumps = self.loop_exits[-1]
                self.check_defers(scope)
                jumps[node.kind] = self.join_redirects(jumps[node.kind], self.leave_scope(active))
                falls_through = False
                break
            else:
                for child in node.children:
                    self.expression(child)
        if falls_through:
            self.check_defers(len(self.scopes) - 1)
        self.scopes.pop()
        self.redirects = self.leave_scope(outer_active)
        self.active, self.forced_loans, self.iterations = outer_active, outer_loans, outer_iterations
        return falls_through

    def analyze_function(self, function):
        self.function = function
        self.readonly_parameters = {p.attrs['binding'] for p in function.attrs['params'] if p.attrs.get('readonly')}
        self.views = {}
        self.returned = set()
        self.forced_loans = set()
        self.active = set()
        self.redirects = {}
        self.iterations = {}
        self.iteration_places = {}
        self.parents = {}
        self.locks = {}
        self.scopes = []
        self.loop_exits = []
        for parameter in function.attrs["params"]:
            identity = parameter.attrs["binding"]
            self.active.add(identity)
            if parameter.attrs["type"].name == "slice" or borrowed_type(parameter.attrs["type"]):
                if parameter.attrs["mutable"]:
                    self.redirects[identity] = ({identity}, True)
                else:
                    self.views[identity] = {identity}
                self.info[identity]["origins"] = {identity}
        self.block(function.children)
        result = set()
        for root in self.returned:
            info = self.info.get(root)
            if info and self.returned_parameter(root, info):
                result.add(info["parameter"])
            else:
                result.add(-1)
        return result

    def run(self):
        callers = defaultdict(set)

        def find_calls(node, caller):
            if node.kind == "call" and node.children[0].value in self.summaries:
                callers[node.children[0].value].add(caller)
            for child in expression_children(node):
                find_calls(child, caller)
            for key in ("body", "else"):
                for child in node.attrs.get(key, ()):
                    find_calls(child, caller)

        for name in self.summaries:
            for node in self.ir.functions[name].children:
                find_calls(node, name)
        pending = deque(self.summaries)
        queued = set(pending)
        iterations = 0
        while pending:
            name = pending.popleft()
            queued.remove(name)
            iterations += 1
            found = self.analyze_function(self.ir.functions[name])
            if not found <= self.summaries[name]:
                self.summaries[name].update(found)
                for caller in callers[name] - queued:
                    queued.add(caller)
                    pending.append(caller)
        self.enforce = True
        for name, function in self.ir.functions.items():
            if (name not in self.summaries and self._analysis_reuse is not None
                    and self._analysis_reuse.skip_origins(function, self.ir)):
                continue
            self.analyze_function(function)
            if name in self.summaries:
                function.attrs["return_origins"] = sorted(self.summaries[name])
        self.ir.analysis_stats["origin_summary_iterations"] = iterations
        self.ir.analysis_stats["view_returning_functions"] = len(self.summaries)


def analyze_origins(ir, *, _analysis_reuse=None):
    Origins(ir, _analysis_reuse=_analysis_reuse).run()
