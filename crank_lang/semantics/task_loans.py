"""What a spawned task holds until it is joined (section 2.4 of docs/design/concurrency-design.md).

A task may run beside the code after its spawn, so storage it can reach is frozen
(a view or a ref) or locked (a mut lend) until the task is joined: at
task.join(move handle), or at the end of its scope. Origins calls these functions
at each read and write, with the roots and the field path it has found.
"""
from dataclasses import dataclass, field

from crank_lang.frontend.c_interop import is_c_function, is_c_pointer
from crank_lang.frontend.frontend import Fault, Token, Ty, borrowed_type, core_module_path, expression_children
from crank_lang.frontend.traits import source_name

TEMPORARY, CONTEXT, UNSAFE_BLOCK, STATIC = -1, -2, -4, -5  # origins.py

# place: the binding and field path lent, or None for all of root. task: (name of the handle, spawn number).
@dataclass(frozen=True)
class Loan:
    root: int
    place: tuple | None
    exclusive: bool
    token: bool  # holds a host token, which one task uses at a time
    task: tuple
    origin: Token = field(compare=False)  # diagnostic only, never changes loan identity


def spelled(ty):
    """The type as a message names it, without the number of its module."""
    return str(ty).rsplit("__", 1)[-1]


class TaskTypes:
    """Which types hold something that two tasks cannot share."""
    def __init__(self, records, environments, givable=()):
        self.records = records
        self.givable = frozenset(givable)  # records a shipped module declares task.Givable: holds stops at them
        self.environments = environments  # a closure signature -> the types its closures capture
        self.known = {}

    def holds(self, ty, wanted):
        """The first type in ty, at any depth, that is wanted; also behind buffers, views and refs."""
        key = (ty, wanted)
        if key in self.known: return self.known[key]
        seen, pending, found = set(), [ty], None
        while pending and found is None:
            held = pending.pop()
            if held is None or held in seen: continue
            seen.add(held)
            if wanted(self, held): found = held
            pending += [held.elem, *(part for part in held.args if isinstance(part, Ty))]
            if wanted is TaskTypes.pointer and self.declared_givable(held): continue
            if held.name in self.records: pending += [field.attrs.get("type") for field in self.records[held.name].children]
            pending += [Ty(name) for name in self.environments.get(held.name, ())]
        self.known[key] = found
        return found

    def declared_givable(self, ty):
        record = self.records.get(ty.name)
        return ty.name in self.givable or record is not None and bool(record.attrs.get("givable"))

    def team_owner(self, ty):
        record = self.records.get(ty.name)
        return (record is not None and source_name(record.value) in {"Team", "Pending"}
                and core_module_path(record.token) == "work")

    def pointer(self, ty):
        return is_c_pointer(ty) or is_c_function(ty)

    def field_path(self, ty, found):
        """The field names from ty down to the first field whose type holds found, for a
        message that names the field: ["inner", "p"]. Empty when ty itself is found or it
        is reached without a field (an element, a type argument, a closure capture)."""
        if ty == found: return []
        record = self.records.get(ty.name)
        for field in record.children if record is not None else ():
            held = field.attrs.get("type")
            if held is not None and self.holds(held, lambda types, part: part == found) is not None:
                return [field.value, *self.field_path(held, found)]
        return []


    def host_token(self, ty):
        """A token of core.host with a position or a stream behind it. Files only opens paths, so tasks share it."""
        record = self.records.get(ty.name)
        return (record is not None and bool(record.attrs.get("capability")) and not record.attrs.get("shareable")
                and any(field.attrs.get("private") for field in record.children))

    def shown_token(self, ty):
        """A view, reference or closure through which a host token is reached: another one may show the same token."""
        return (ty.name in {"ref", "slice"} or ty.name in self.environments) and self.holds(ty, TaskTypes.host_token) is not None


def not_givable(types, ty, found):
    """Why a value of type ty may not be given to a task (task.Givable, T-5 of
    docs/design/threads-and-task-io.md), naming the field that holds found."""
    what = "a C function" if is_c_function(found) else "a C pointer"
    if found == ty: return f"{spelled(ty)} is not task.Givable: it is {what}"
    path = types.field_path(ty, found)
    if path:
        record = types.records.get(ty.name)
        part = "variant" if record is not None and record.kind == "enum" and len(path) == 1 else "field"
        return f"{spelled(ty)} is not task.Givable: {part} {'.'.join(path)} is {what}"
    return f"{spelled(ty)} is not task.Givable: it holds {what}, {spelled(found)}"



def task_marks(checker, records):
    """(type, "shareable" or "givable") for the types a shipped module declares task.Shareable (host tokens, core/host.crk) or task.Givable."""
    from crank_lang.frontend.traits import impl_self_type, task_property
    for fn in getattr(checker, "trait_methods", {}).get("", []):
        trait, head = fn.attrs["trait_impl"][0], impl_self_type(fn)
        property = task_property(checker, trait)
        if property == "Shareable" and head.name in records and records[head.name].attrs.get("capability"):
            yield head.name, "shareable"
        if property == "Givable" and head.name in records: yield head.name, "givable"


def mark_shareable(checker, records):
    """Mark those types."""
    for name, mark in task_marks(checker, records): records[name].attrs[mark] = True


def spawned_calls(roots):
    """The spawned calls under roots, in the order of every(), without a resume for each node."""
    return _walk(roots, spawned_only=True)


_NESTED = frozenset({"body", "else", "arms"})


def every(roots):
    """The statements and expressions under roots, each once: the blocks a node nests, last key
    first, then its operands. The statements of an arm are its children and come before its blocks."""
    return _walk(roots, spawned_only=False)


def _walk(roots, *, spawned_only):
    pending = list(reversed(roots))
    pop, extend = pending.pop, pending.extend
    while pending:
        node = pop()
        attrs = node.attrs
        if not spawned_only or "task_spawn" in attrs:
            yield node
        children = expression_children(node) if node.kind == "call" or "fields" in attrs else node.children
        if _NESTED.isdisjoint(attrs):
            if children: extend(reversed(children))
            continue
        arm = node.kind == "arm"
        if children and not arm: extend(reversed(children))
        for key in ("body", "else", "arms"):
            nested = attrs.get(key)
            if nested: extend(reversed(nested))
        if children and arm: extend(reversed(children))


def refuse_pointers(checker):
    """E304 for a caller-owned team or a C pointer, before pointers become plain words."""
    from crank_lang.frontend.task_forms import FLAG
    records = {node.value: node for node in checker.program.children if node.kind in {"type", "enum"}}
    types = TaskTypes(records, checker.program.attrs.get("closure_environments", {}))
    for function in checker.program.children:
        if function.kind not in {"fn", "test"}: continue
        for call in spawned_calls(function.children):
            callee = checker.functions.get(call.children[0].value)
            if callee is None: continue
            for parameter, argument in zip(callee.attrs["params"], call.children[1:]):
                ty = parameter.attrs["type"]
                owner = types.holds(ty, TaskTypes.team_owner)
                if owner is not None:
                    raise Fault("E304", f"{spelled(owner)} stays on the team caller", argument.token,
                                "Give workers a shared borrow of the submission's jobs.")
                pointer = types.holds(ty, TaskTypes.pointer)
                if pointer is None: continue
                raise Fault("E304", f"{not_givable(types, ty, pointer)}, and nothing says "
                            "what other code does with the memory behind it", argument.token,
                            "Copy the data into a Buffer and pass that.")


def refuse_extern(ir):
    """E305 where a task reaches a C function: nothing says that the function may run on two threads at once."""
    from crank_lang.semantics.host_uses import HostUses
    uses, checked, values, indirect = HostUses(ir), {}, None, {}

    def reach(callee):
        """The first C function a task can reach. Any function of the program whose value has the
        type of an indirect call may be its target."""
        nonlocal values
        seen, pending = set(), [callee]
        while pending:
            for name in sorted(uses.reachable(pending) - seen):
                seen.add(name)
                found = uses.direct(name)[0].get("extern")
                if found: return found
            types = set()
            for name in seen:  # a function is read once, however many tasks and rounds reach it
                called = indirect.get(name)
                if called is None:
                    called = indirect[name] = frozenset(
                        node.children[0].attrs["resolved"] for node in every(ir.functions[name].children)
                        if node.kind == "call" and "indirect" in node.attrs)
                types |= called
            if not types: return None
            if values is None:
                values = {(node.value, node.attrs["resolved"]) for function in ir.functions.values()
                          for node in every(function.children) if node.kind == "function_ref"}
            pending = sorted(name for name, ty in values if ty in types and name not in seen)
        return None
    for name in sorted(ir.task_functions):
        for node in spawned_calls(ir.functions[name].children):
            callee = ir.call_parts(node)[0]
            if callee not in checked: checked[callee] = reach(callee)
            if checked[callee] is None: continue
            extern, site = checked[callee]
            raise Fault("E305", f"Task {node.attrs['task_spawn'][0]} reaches the C function {spelled(extern)} (line {site.token.line}), "
                        "and nothing says that it may run on several threads at once", node.token,
                        "Call it from the code that spawns the task.")


def place_of(origins, node):
    """The binding and path a read or write of node reaches, or None for all of it. Unlike node_path it
    goes through constant indices, as in rows[1].left, so two tasks can have two elements of one array."""
    if node.kind == "name":
        alias = origins.iteration_paths.get(node.attrs.get("binding"))
        if id(node) not in origins.place_nodes: return alias
        node = origins.place_nodes[id(node)]
    path = []
    while node.kind in {"member", "index", "slice", "enum_borrow", "deref"}:
        constant = node.kind == "index" and node.children[1].kind == "literal"
        path = [node.value] + path if node.kind == "member" else [node.children[1].value] + path if constant else []
        node = node.children[0]
    return (node.attrs["binding"], tuple(path)) if node.kind == "name" and node.attrs.get("binding") is not None else None


def view_field(origins, place):
    """Whether place is inside one view field of a local record. No two fields of a record reach storage
    that one of them can write (check_fields in origins.py), so each field may go to a task of its own;
    the loan holds the record too, so nothing sets it or its field again before the join."""
    binding, path = place
    if binding not in origins.view_records or binding in origins.iteration_paths: return False
    record = origins.ir.records.get(origins.info[binding]["type"].name)
    field = next((field for field in record.children if field.value == path[0]), None) if record is not None else None
    return field is not None and (field.attrs["type"].name == "slice" or origins.view_value(field.attrs["type"]))


def step_type(origins, place, count):
    """The type of place after count steps of its path, or None."""
    ty = origins.info[place[0]]["type"]
    for step in place[1][:count]:
        if isinstance(step, str):
            while ty is not None and ty.name not in origins.ir.records: ty = ty.elem
            ty = ty and next((field.attrs["type"] for field in origins.ir.records[ty.name].children if field.value == step), None)
        else:
            while ty is not None and ty.name == "ref": ty = ty.elem
            ty = ty and ty.elem
        if ty is None: return None
    return ty


def tokens_apart(origins, left, right):
    """Whether two places that are apart also show different host tokens. Two read-only fields of a record may
    show one stream, so the places must part inside one binding, and no part may reach a token through a view."""
    outer = origins.place_chain(right)
    for a in origins.place_chain(left):
        for b in outer:
            if a[0] != b[0]: continue
            count = next((at for at, (x, y) in enumerate(zip(a[1], b[1]), 1) if x != y), None)
            if count is None: return False
            parts = [step_type(origins, place, count) for place in (a, b)]
            return all(ty is not None and origins.task_types.holds(ty, TaskTypes.shown_token) is None for ty in parts)
    return False


class TokenPairs:
    """The parameters of a function that must show different host tokens: a task holds what one shows while other
    code of the function, or another task, uses the other. Two parameters are two roots to the function, so only
    its caller can see that both show one token. A pair goes on to the callers that pass parameters of their own."""
    def __init__(self, origins):
        self.pairs, self.calls, self.positions = {}, {}, {}  # not origins: a cycle would keep the program of a finished request
        self.active = any(origins.task_types.host_token(Ty(name)) for name in origins.ir.records)

    def token(self, origins, root):
        return root >= 0 and origins.task_types.holds(origins.info[root]["type"], TaskTypes.host_token) is not None

    def parameters(self, origins, roots):
        """The positions of the parameters of this function among roots."""
        info = origins.info
        return {info[root]["parameter"] for root in roots if self.token(origins, root) and info[root]["kind"] == "parameter"}

    def beside(self, origins, roots):
        """What is read or written here is used while tasks hold their loans."""
        used, held = self.parameters(origins, roots), self.parameters(origins, {loan.root for loan in origins.task_loans if loan.token})
        found = {(min(a, b), max(a, b)) for a in used for b in held if a != b}
        if found: self.pairs.setdefault(origins.function.value, set()).update(found)

    def call(self, origins, node, function, arguments, reached):
        """Remember where each argument that shows a host token leads: a pair of the callee may be found later."""
        name = function.value
        positions = self.positions.get(name)
        if positions is None:
            positions = self.positions[name] = [index for index, parameter in enumerate(function.attrs["params"]) if not parameter.attrs["comptime"]
                and origins.task_types.holds(parameter.attrs["type"], TaskTypes.host_token) is not None]
        if len(positions) < 2 or len(arguments) != len(function.attrs["params"]): return
        shown = {}
        for index in positions:
            actual = arguments[index]
            while actual.kind == "prefix" and actual.value in {"mut", "ref", "move"}: actual = actual.children[0]
            owner = origins.place_identity(actual)
            shown[index] = place_of(origins, actual), {root for root in reached[index] | {owner} - {None} if self.token(origins, root)}
        call = self.calls.setdefault(origins.function.value, {}).setdefault(id(node), (node, name, arguments, {}))[3]
        for a in positions:
            for b in positions:
                if a >= b: continue
                (left, left_roots), (right, right_roots) = shown[a], shown[b]
                apart = left is not None and right is not None and tokens_apart(origins, left, right)
                same, passed = call.setdefault((a, b), (set(), set()))
                if not apart: same |= left_roots & right_roots
                passed |= {(min(x, y), max(x, y)) for x in self.parameters(origins, left_roots) for y in self.parameters(origins, right_roots) if x != y}

    def settle(self, origins):
        """Carry the pairs from callees to callers, then refuse a call that gives one token twice."""
        ir = origins.ir
        for name, facts in ir.imported.items():
            if facts.apart: self.pairs[name] = set(facts.apart)
        grown = bool(self.pairs)
        while grown:
            grown = False
            for caller, calls in self.calls.items():
                for _, callee, _, shown in calls.values():
                    found = {pair for wanted in self.pairs.get(callee, ()) if wanted in shown for pair in shown[wanted][1]}
                    if not found <= self.pairs.get(caller, set()):
                        self.pairs.setdefault(caller, set()).update(found)
                        grown = True
        for name in self.pairs: ir.tokens_apart[name] = tuple(sorted(self.pairs[name]))
        for caller in ir.functions:
            for node, callee, arguments, shown in self.calls.get(caller, {}).values():
                for a, b in sorted(self.pairs.get(callee, ())):
                    if not shown.get((a, b), ((),))[0]: continue
                    first, second = (ir.functions[callee].attrs["params"][index] for index in (a, b))
                    root = origins.info[min(shown[a, b][0])]["name"]
                    raise Fault("E172", f"The function called here uses {spelled(first.value)} and {spelled(second.value)} in tasks that run at once, "
                                f"and both may be the same host token of {root}, which has a position", arguments[b].token,
                                "Give each task a token of its own, or do the work one after the other.",
                                notes=(("The other argument is here", arguments[a].token),))


def lend(origins, node, function, arguments, roots):
    """Check the arguments of a spawned call and hold what they reach for the task."""
    from crank_lang.frontend.task_forms import FLAG
    task = node.attrs["task_spawn"]
    loans = []
    for parameter, argument, reached in zip(function.attrs["params"], arguments, roots):
        if parameter.value.startswith(FLAG): continue  # of the scope itself
        ty = parameter.attrs["type"]
        lent = parameter.attrs["mutable"]
        by_address = lent or bool(parameter.attrs.get("readonly") or parameter.attrs.get("ref_capture")) or borrowed_type(ty)
        if not (by_address or ty.name in {"slice", "str"} or origins.view_value(ty)): continue
        actual = argument
        while actual.kind == "prefix" and actual.value in {"mut", "ref", "move"}: actual = actual.children[0]
        if CONTEXT in reached:
            raise Fault("E304", "A context value is not task.Givable: it belongs to the code that set it", argument.token, "Copy it to a local with let and pass that.")
        if UNSAFE_BLOCK in reached:
            raise Fault("E304", "A slice from c.slice_from is not task.Givable: nothing says what other code does with that memory",
                        argument.token, "Copy the data into a Buffer and pass that.")
        place, owner = place_of(origins, actual), origins.place_identity(actual)
        held = {root for root in reached if root >= 0}
        if by_address and owner is not None: held.add(owner)
        shows_view = ty.name == "slice" or origins.view_value(ty)
        if TEMPORARY in reached and shows_view or not held and STATIC not in reached and (shows_view or by_address and origins.keeps_storage(actual)):
            raise Fault("E304", "This value is not task.Givable: it ends with the statement, before the task does", argument.token,
                        "Bind it with let first and pass the local.")
        token = origins.task_types.holds(ty, TaskTypes.host_token) is not None
        exclusive = lent or origins.writes_through(ty) or token
        for root in held:
            known = place is not None and place[1] and (  # an element alias of a loop names one element for the whole scope
                place[0] in origins.iterations and root in {place[0], *origins.views.get(place[0], ())}
                or place[0] == root and root not in origins.views or root in origins.reached_roots(place)
                or view_field(origins, place))
            loans.append(Loan(root, place if known else None, exclusive, token, task, argument.token))
        # An allocator_of local: its owner stays as it is, but others may read it.
        loans += [Loan(root, None, False, False, task, argument.token) for root in origins.allocator_owners.get(owner, ()) if root >= 0]
    origins.task_loans = (*origins.task_loans, *loans)
    origins.ir.task_functions.add(origins.function.value)
    node.attrs["task_holds"] = sorted({loan.root for loan in loans})  # arena_provenance.py and the life of the handle


def join(origins, number):
    origins.task_loans = tuple(loan for loan in origins.task_loans if loan.task[1] != number)


def check(origins, roots, node, write):
    """E172 where code touches what a task that is not joined holds."""
    identity = origins.place_identity(node)
    roots = roots | ({identity} - {None})
    place = place_of(origins, node)
    touched = origins.place_nodes.get(id(node), node).attrs.get("resolved")
    reads_token = touched is None or origins.task_types.holds(touched, TaskTypes.host_token) is not None
    if reads_token: origins.token_pairs.beside(origins, roots)
    for loan in sorted(origins.task_loans, key=lambda loan: loan.root != identity):  # names the place itself if it can
        if loan.root not in roots or not (write or loan.exclusive): continue
        # Indices on opposite sides of a descriptor rebind have different bases.
        held_place = None if loan in origins.rebound_task_loans else loan.place
        if place is not None and held_place is not None and origins.places_apart(place, held_place):
            if not loan.token or not reads_token or tokens_apart(origins, place, held_place): continue
        root, path = held_place or (loan.root, ())
        name = origins.info[root]["name"] + "".join(f".{part}" if isinstance(part, str) else f"[{part}]" for part in path)
        task = loan.task[0]
        held = node.attrs.get("resolved")
        record = origins.ir.records.get(held.name) if held is not None else None
        shared = (f"An atomic cell is shared by ref: give the function of task {task} a ref atomic.AtomicCell parameter "
                  f"and pass {name} without mut." if loan.exclusive and record is not None and record.attrs.get("base_atomic") else "")
        token = origins.task_types.holds(held, TaskTypes.host_token) if loan.exclusive and held is not None else None
        why = ""
        if token is not None:
            path = origins.task_types.field_path(held, token)
            why = (f": {spelled(held)} is not task.Shareable, it has a position" if token == held else
                   f": {spelled(held)} is not task.Shareable, " + (f"field {'.'.join(path)} is " if path else "it holds ")
                   + f"{spelled(token)}, which has a position")
        raise Fault("E172", f"Cannot {'use' if loan.exclusive else 'change or move'} {name} while task {task} "
                    f"{'has it' if loan.exclusive else 'reads it'}{why}", node.token,
                    shared or f"Join the task first with task.join(move {task}), or use {name} after the task_scope block.",
                    notes=((f"{name} lent to task {task} here", loan.origin),))
