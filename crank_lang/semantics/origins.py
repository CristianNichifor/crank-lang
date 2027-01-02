"""Inferred origin sets for borrowed views.

Returned records with writable fields can borrow mut slice parameters. Local views
pin all possible backing bindings until their final use. The analysis is deliberately
conservative about branches, loops, fields of the same root, and ambient contexts.
"""
from crank_lang.frontend.frontend import BOOL, KEPT_VIEW, NUMBERS, VOID, dyn_loan_result, borrowed_type, fallible_view, holds_view, is_slab, Fault, BUFFER_MUTATION_INTRINSICS, TYPE_OPERAND_POSITIONS, BYTE_BUILDER_MUTATION_INTRINSICS, ARENA_INTRINSICS, ALLOCATOR_INTRINSICS
from crank_lang.semantics.arena_provenance import scc_order
from crank_lang.semantics.liveness import effective_live, expression_children
from crank_lang.semantics.ownership import affine, owner_predicate
from crank_lang.semantics.task_loans import TaskTypes, TokenPairs, every as every_node, check as check_task_loans, join as join_task, lend as lend_to_task

TEMPORARY = -1
CONTEXT = -2
EXPIRED = -3
# A c.slice_from view borrows from its enclosing unsafe block; the checker
# keeps it inside the block (E371), so the block is a live origin here.
UNSAFE_BLOCK = -4
# The bytes of a string literal, which live for the whole program.
STATIC = -5
# The result of a call to a function of which no return is known yet, while the
# summaries grow. It is never part of a summary: the function is read again.
UNKNOWN = -6
# Intrinsics that change their first argument, and those that only inspect what they are given.
FIRST_ARGUMENT_MUTATORS = frozenset(
    BUFFER_MUTATION_INTRINSICS | BYTE_BUILDER_MUTATION_INTRINSICS | (ARENA_INTRINSICS - {"arena", "arena_from_address"})
    | (ALLOCATOR_INTRINSICS - {"system_allocator"}) | {"byte_builder.with_capacity_in", "slab_push", "slab_clear", "bytes_move", "store_little_endian"})
INSPECTING_INTRINSICS = frozenset({
    "view", "print", "assert_equal", "clone", "allocator_clone", "write_stdout", "write_stderr", "host_path_open",
    "host_process_pipeline", "host_process_run", "host_process_inherit", "host_process_start", "host_dir_create", "host_dir_change", "host_dir_rename", "host_dir_mode",
    "host_file_write", "host_dir_open", "host_dir_open_file", "host_dir_lock"})


_PROJECTIONS = frozenset({"member", "index", "slice", "enum_borrow", "deref"})


class Origins:
    defer_call_loans = True

    def __init__(self, ir, *, _analysis_reuse=None):
        if _analysis_reuse is not None:
            from crank_lang.incremental.incremental_functions import _Transaction
            if type(_analysis_reuse) is not _Transaction:
                raise TypeError("Analysis reuse requires the compiler's private transaction")
        self._analysis_reuse = _analysis_reuse
        self.ir = ir
        self.info = ir.binding_info
        self.owns = owner_predicate(ir.records)
        self.views_held = {}  # holds_view's answer per type
        self.references = {}  # points_into's answer per record type
        self.parameters_known = {}  # parameter_facts per function
        # Names of scalar types that no declaration of this program takes: a value of one
        # holds no view, borrows nothing and owns nothing, so no type predicate is asked of it.
        self.scalar_names = frozenset((NUMBERS | {"bool"}) - ir.records.keys())
        # No call of an unreachable function (closures_escaping.py) runs: its result borrows nothing.
        self.summaries = {name: {STATIC} if fn.attrs.get("unreachable") else set() for name, fn in ir.functions.items()
                          if fn.attrs["return"].name == "slice" or borrowed_type(fn.attrs["return"])
                          or self.view_result(fn.attrs["return"]) or self.view_value(fn.attrs["return"])}
        for name in self.summaries.keys() & ir.imported.keys(): self.summaries[name] = set(ir.imported[name].origins)
        self.enforce = False
        self.refused = set()  # functions whose checks failed while summaries were read (read_once)
        # Lent roots the argument being checked may read (Checker.mark_settled_read).
        self.settled = frozenset()
        # A name -> the lent roots that argument may also write, through this name only (lent_again).
        self.rewritten = {}
        self.drops = {}  # drops_view's answer per type
        self.only_read = {}  # reads_only's answer per type
        self.task_types = TaskTypes(ir.records, ir.closure_environments)
        self.token_pairs = TokenPairs(self)
        self.ir_drops = any(record.attrs.get("drop") for record in ir.records.values())
        self.views = {}
        self.live = set()
        self.guards, self.pinned, self.given, self.kept_temporaries = set(), set(), set(), set()
        self.waiting = set()
        self.statement = None  # the one being checked
        self.calling = None  # the call or assignment in it that changes a place
        self.rebinding = False  # in the value of an assigned field that holds views
        self.settling = False  # in settle_moving, which asks for places without the checks
        self.forced_loans = set()
        self.returned = set()
        self.function = None
        self.partial = {}
        self.held_partial = {}
        self.path_views = set()
        self.ref_places = {}
        # Task loans whose slice or record was set again since, and the identities of locals made from places in
        # such a record (replace): their places name other storage by now.
        self.rebound_task_loans = frozenset()
        self.view_places, self.result_places = {}, {}
        self.keeps_view = None
        self.access_paths = {}
        self.place_nodes = {}  # a name -> the whole place it starts, for task_loans.py
        self.iteration_paths = {}

    def fail(self, code, message, node, hint="", *, notes=()):
        raise Fault(code, message, node.token, hint, notes=notes)

    def storage_notes(self, roots):
        return tuple((f"Storage {self.info[root]['name']} declared here", self.info[root]["token"])
                     for root in sorted(roots) if root >= 0)

    def loan_use_region(self):
        """Find the innermost returning branch containing the conflict, on the error path only."""
        body = self.function.children
        pending = [(body, body)]
        while pending:
            block, region = pending.pop()
            for statement in block:
                if statement is self.statement: return region
                # Match arms have already become if bodies and an else for the
                # last arm or wildcard. Visit only blocks that Origins.block enters.
                if statement.kind not in {"if", "while", "for", "with", "unsafe"}: continue
                for key in ("body", "else"):
                    nested = statement.attrs.get(key)
                    if nested:
                        # A later use outside this branch cannot follow its return.
                        returning = statement.kind == "if" and nested[-1].kind == "return"
                        pending.append((nested, nested if returning else region))
        return body

    def loan_notes(self, roots, holder):
        """Show source order, not a purported execution order through loops or defers."""
        info = self.info[holder]
        name, token = info["name"], info["token"]
        notes = self.storage_notes(roots - {holder})
        if "@" in name: return notes
        notes += ((f"Borrower {name} declared here", token),)
        region = self.loan_use_region()
        uses = (item.token for item in every_node(region)
                if item.kind == "name" and item.attrs.get("binding") == holder
                and item.token.file == token.file and item.token.text == name)
        last = max(uses, key=lambda use: use.start, default=None)
        if last is not None and last.start > token.start:
            where = "in source order" if region is self.function.children else "in this branch (source order)"
            notes += ((f"Last explicit use of {name} {where}", last),)
        return notes

    def view_record(self, ty):
        """A record that holds a []T at any depth (docs/reference/stored-views.md): its origins are its views'."""
        decl = self.ir.records.get(ty.name) if getattr(ty, "name", None) else None
        return decl is not None and decl.kind == "type" and self.holds_view(ty)

    def holds_view(self, ty):
        return holds_view(ty, lambda held: self.ir.records.get(held.name),
                          lambda held: [(f, f.attrs["type"]) for f in self.ir.records[held.name].children], self.views_held)

    def view_enum(self, ty):
        """An enum with a view payload: its origins are those of the payload it holds."""
        decl = self.ir.records.get(ty.name) if getattr(ty, "name", None) else None
        return decl is not None and decl.kind == "enum" and self.holds_view(ty)

    def view_value(self, ty):
        """view_record(ty) or view_enum(ty), with one lookup of the declaration."""
        decl = self.ir.records.get(ty.name) if getattr(ty, "name", None) else None
        return decl is not None and (decl.kind == "type" or decl.kind == "enum") and self.holds_view(ty)

    def points_into(self, ty):
        """Whether a result of type ty may point at one place, not only at what a view shows: ref T,
        E!ref T, or a record that reaches a reference field. Such a result can point into the storage
        of the argument it was made from, also where that is a number in a record with views."""
        if borrowed_type(ty): return True
        if ty.name == "error": ty = ty.elem
        found = self.references.get(ty)
        if found is None:
            found, seen, pending = False, set(), [ty] if self.view_record(ty) else []
            while pending and not found:
                held = pending.pop()
                if held in seen: continue
                seen.add(held)
                if held.name == "ref": found = True
                elif held.elem is None and self.view_record(held): pending += [f.attrs["type"] for f in self.ir.records[held.name].children]
            self.references[ty] = found
        return found

    def drops_view(self, ty):
        """Whether destroying a value of type ty runs a Cleanup body that can read a view."""
        if ty not in self.drops:
            found, seen, pending = False, set(), [ty]
            while pending and not found:
                held = pending.pop()
                while held.elem is not None and held.size != "id" and held.name not in {"slice", "ref"}: held = held.elem
                if held in seen or held.size == "id" or held.name not in self.ir.records: continue
                seen.add(held)
                found = bool(self.ir.records[held.name].attrs.get("drop")) and self.view_value(held)
                pending.extend(f.attrs["type"] for f in self.ir.records[held.name].children)
            self.drops[ty] = found
        return self.drops[ty]

    def undropped(self, live):
        """The values among the uses live, and behind them, whose Cleanup has still to run.
        insert_last_use_drops destroys a value after the last statement of its block that
        retains it, so every path through that statement ends in its Cleanup."""
        return effective_live(self.ir, live) & self.guards if self.guards else set()

    def live_at(self, node):
        live = set(node.attrs.get("live_before", ()))
        return live | self.pinned | self.undropped(live) if self.guards else live

    def keep_temporary(self, node, roots):
        """A temporary with such a Cleanup is destroyed after its whole statement."""
        while node.kind in {"member", "index", "slice", "enum_borrow"}: node = node.children[0]
        if node.kind not in {"name", "deref", "static_table"} and self.drops_view(node.attrs["resolved"]): self.kept_temporaries |= roots

    def wait(self, node, roots):
        """A value with such a Cleanup, made or moved for a call, an operator or a literal, waits there for
        the later parts. If one of them leaves through try, the value is destroyed before the defers
        (SPEC "Destruction order" rule 7); a return keeps it until after them, so both are covered."""
        if self.ir_drops and node.kind not in {"name", "member", "index", "slice", "enum_borrow", "deref", "static_table"} and not (
                node.kind == "prefix" and node.value in {"ref", "mut"}) and self.drops_view(node.attrs["resolved"]):
            self.waiting = self.waiting | roots

    def view_result(self, ty):
        """E![]T, E!Record or E!Enum with views: its origins are those of the success value."""
        return fallible_view(ty) or ty.name == "error" and self.view_value(ty.elem)

    def only_views(self, ty):
        """A view value that holds nothing else a view could be taken of: passed
        by value, it can be returned, because its origins are the argument's."""
        seen, pending = set(), [ty]
        while pending:
            ty = pending.pop()
            if ty in seen or ty.name == "slice" or ty == VOID or ty == BOOL or ty.name in NUMBERS: continue
            if not self.view_value(ty) or self.mut_view_record(ty): return False
            seen.add(ty)
            pending.extend(f.attrs["type"] for f in self.ir.records[ty.name].children)
        return True

    def mut_view_record(self, ty):
        return self.view_record(ty) and any(f.attrs["type"].name == "slice" and f.attrs["mutable"]
                                            for f in self.ir.records[ty.name].children)

    def returns_mut_view_record(self, ty):
        return self.mut_view_record(ty.elem if ty.name == "error" else ty)

    def writes_through(self, ty):
        """Whether a value of type ty can change what its views borrow."""
        seen, pending = set(), [ty]
        while pending:
            ty = pending.pop()
            if ty in seen: continue
            seen.add(ty)
            if self.mut_view_record(ty): return True
            if ty.elem is not None: pending.append(ty.elem)
            if ty.name in self.ir.records: pending += [f.attrs["type"] for f in self.ir.records[ty.name].children if f.attrs.get("type")]
        return False

    def reads_only(self, ty):
        """Whether a value of type ty is made of numbers, bool, str, read-only slices of plain elements, and
        records, enums, arrays and buffers of these. Whoever may write it writes its own storage and never what its
        slices show, and it points into another value only through a slice. A mut []T, a trait view, a
        reference, a pointer, an atomic cell, a closure, a handle, an allocator and a type without a declaration are none of these."""
        known = self.only_read.get(ty)
        if known is not None: return known
        seen, pending, found = set(), [ty], True
        while pending and found:
            held = pending.pop()
            if held in seen or held == VOID or held == BOOL or held.name == "str" or held.name in NUMBERS: continue
            seen.add(held)
            if held.name in {"slice", "array", "buffer"}:
                found = not is_slab(held)
                pending.append(held.elem)
                continue
            decl = self.ir.records.get(held.name)
            found = decl is not None and decl.kind in {"type", "enum"} and not any(
                decl.attrs.get(key) for key in ("base_atomic", "capability", "intrinsic", "dyn_methods", "exclusive_fields"))
            if found:
                for field in decl.children:
                    if "type" not in field.attrs: continue
                    if any(field.attrs.get(key) for key in ("dyn_trait", "dyn_mut")) or field.attrs["type"].name == "slice" and field.attrs.get("mutable"):
                        found = False
                    pending.append(field.attrs["type"])
        self.only_read[ty] = found
        return found

    def is_value(self, identity):
        """Whether a binding holds a value of its own, and neither names a place in another one nor lends it."""
        return not (identity in self.mut_results or identity in self.alias_owners or identity in self.parents or identity in self.redirects
                    or identity in self.iterations or identity in self.path_views or identity in self.ref_places
                    or identity in self.allocator_owners or identity in self.dyn_lenders or identity in self.locks)

    def written_alone(self, identity):
        """The local record with views, when a write through it reaches nothing but the record: what its views
        show stays as it is, so other views of that may be live. None for every other place."""
        return identity if (identity in self.view_records and self.is_value(identity)
                            and self.reads_only(self.info[identity]["type"])) else None

    def pinned_by(self, holder, alone):
        """The storage that the live value holder pins against a write of the record alone: only the record. A slice
        of storage inside the record has the record among its origins; one of what the record's views show has not."""
        held = self.views[holder]
        return held & {alone} if alone is not None and self.is_value(holder) and self.reads_only(self.info[holder]["type"]) else held

    def shows(self, node):
        """Whether the value of node is a view, which a let binding keeps."""
        ty = node.attrs.get("resolved")
        return ty is not None and (ty.name == "slice" or borrowed_type(ty) or self.view_value(ty) or self.view_result(ty))

    def keeps_storage(self, node):
        """Whether passing node by address points at a temporary that its statement destroys."""
        ty = node.attrs.get("resolved")
        return node.kind not in {"literal", "static_table"} and ty is not None and (ty.name in {"array", "buffer"} or ty.name in self.ir.records)

    def place_identity(self, node):
        while node.kind in {"member", "index", "slice", "enum_borrow", "prefix", "deref"}:
            node = node.children[0]
        return node.attrs.get("binding") if node.kind == "name" else None

    def lent_mutably(self, root):
        return self.info[root]["kind"] == "parameter" and self.info[root]["mutable"]

    def storage_of(self, node):
        # The binding a stored value lives in, or the temporary a call returned it in.
        identity = self.place_identity(node)
        return TEMPORARY if identity is None else identity

    def access_path(self, node):
        # The binding and leading field names of a place, up to the first index.
        # Walk from the outside in. An index or dereference cuts off
        # fields above it, leaving only those leading from the binding.
        path = []
        while node.kind in _PROJECTIONS or (node.kind == "prefix" and node.value == "mut"):
            if node.kind == "member": path.append(node.value)
            elif node.kind != "prefix": path.clear()
            node = node.children[0]
        if node.kind != "name" or node.attrs.get("binding") is None: return None
        path.reverse()
        return node, node.attrs["binding"], tuple(path)

    def disjoint_iteration(self, identity, node):
        # The frontend admitted the access only when its field path diverges from
        # the iterated one; the iteration's backing is then exactly that root.
        if node.kind == "name":
            access = self.access_paths.get(id(node)) or self.iteration_paths.get(node.attrs.get("binding"))
        else:
            place = self.access_path(node)
            access = place and place[1:]
        held = self.iteration_paths.get(identity)
        return access is not None and held is not None and self.places_disjoint(access, held)

    def place_chain(self, place):
        # A path relative to an element alias lies inside the alias's own
        # iterated path, so each place is also contained by the outer ones.
        chain, seen = [place], set()
        while chain[-1][0] in self.iteration_paths and chain[-1][0] not in seen:
            seen.add(chain[-1][0])
            chain.append(self.iteration_paths[chain[-1][0]])
        return chain

    def places_disjoint(self, left, right):
        # Compare at the innermost anchor both places share; disjoint places
        # differ at the first divergence of their field paths there.
        outer = self.place_chain(right)
        for a in self.place_chain(left):
            for b in outer:
                if a[0] == b[0]:
                    return bool(a[1]) and bool(b[1]) and any(x != y for x, y in zip(a[1], b[1]))
        return False

    def places_apart(self, left, right, depth=8):
        """Whether two places share no storage: they part inside one binding, or one is in a view record
        that was made from places which are apart from the other."""
        if self.places_disjoint(left, right): return True
        if left[0] == right[0] or not depth: return False
        return any(self.taken.get(a[0]) and all(self.places_apart(place, b, depth - 1) for place in self.taken[a[0]])
                   for a, b in ((left, right), (right, left)))

    def made_from(self, identity, lender, depth=8):
        """Whether all that the view record identity reaches was taken from lender, at any distance."""
        taken = self.taken.get(identity)
        return bool(taken and depth) and all(place[0] == lender or self.made_from(place[0], lender, depth - 1) for place in taken)

    def beside(self, held, node):
        """Whether a write through node may pass the live view record held: node is in a record made from
        a part of held, which a write through that part of held then refuses in turn, or the two are apart."""
        place = self.access_path(node)
        return place is not None and (self.made_from(place[1], held) or self.places_apart(place[1:], (held, ())))

    def taken_places(self, identity, value):
        """The places that hold all the storage a new view record reaches, or None: its initializer is
        a call, and every argument that can carry storage is a place. Nothing sets the record or the
        bindings of those places again in this function, so the places name that storage for good."""
        while value.kind == "prefix": value = value.children[0]
        if value.kind != "call" or "indirect" in value.attrs: return None
        name, arguments = self.ir.call_parts(value)
        function = self.ir.functions.get(name)
        if function is None or identity in self.rebound_bindings(): return None
        returned = self.summaries.get(name) if self.returns_mut_view_record(function.attrs["return"]) else None
        places = set()
        for index, (argument, parameter) in enumerate(zip(arguments, function.attrs["params"])):
            ty = parameter.attrs["type"]
            # A number lends nothing, but for a ref parameter of a call whose result holds a reference.
            if (ty == BOOL or ty.name in NUMBERS) and not (parameter.attrs.get("readonly") and self.points_into(function.attrs["return"])): continue
            # Scratch slices were exclusive during the call, but lend nothing to the record.
            if returned is not None and ty.name == "slice" and parameter.attrs["mutable"] and index not in returned: continue
            place = self.access_path(argument)
            if place is None or place[1] in self.rebound: return None  # rebound_bindings() ran above
            places.add(place[1:])
        return frozenset(places) or None

    def rebound_bindings(self):
        """The bindings an assignment in this function sets again, found once and only when asked."""
        if self.rebound is None:
            self.rebound = {node.children[0].attrs.get("binding") for node in every_node(self.rebound_roots)
                            if node.kind == "assign" and node.children[0].kind == "name"}
        return self.rebound

    def current(self, places, identity):
        """What view_places or ref_places holds for a local, or None once a place in it names other storage."""
        return None if identity in self.rebound_task_loans else places.get(identity)

    def replace(self, identity):
        """The record identity gets another value. A mut []T field of it may now write what another field showed
        before, so a place in the record says nothing more of a view, a ref or a task that was given it earlier:
        they borrow, at any place, all that the record could show, until they are made again."""
        if not self.mut_view_record(self.info[identity]["type"]): return
        found = {held for held, place in self.ref_places.items() if place[0] == identity}
        found |= {held for held, shown in self.view_places.items() if any(place[0] == identity for places in shown.values() for place in places)}
        self.rebound_task_loans |= found | {loan for loan in self.task_loans if loan.place and loan.place[0] == identity}

    def kept_rebound(self, found):
        """found without the loans of tasks that ended with their scope."""
        return frozenset(item for item in found if type(item) is int or item in self.task_loans)

    def iteration_permissions(self, node):
        return self.iteration_places.get(self.place_identity(node), set())

    def ancestors(self, identity):
        result = set()
        identity = self.parents.get(identity)
        while identity is not None and identity not in result:
            result.add(identity)
            identity = self.parents.get(identity)
        return result

    def suspended(self, identity, node=None):
        # An authority is suspended while any live descendant reborrows through it,
        # however many levels below, unless node reaches a field path disjoint from
        # the descendant's: pair.count beside for mut x in pair.left.
        return any(identity in self.ancestors(other) and not (node is not None and self.disjoint_iteration(other, node))
                   for other in self.iterations)

    def check_descriptor_locks(self, roots, node):
        # A writable descriptor redirected onto storage while an alias or mutable
        # iteration held it keeps that storage exclusive for as long as it is live,
        # after the granting scope ends. Only the descriptor itself may reach it.
        # A local mut dyn descriptor also holds an exclusive loan through its last use.
        if not self.locks: return
        holder = self.place_identity(node)
        for identity, backing in self.locks.items():
            if (identity != holder and identity in self.live and identity in self.active
                    and roots & backing):
                ty = self.info[identity]["type"]
                if ty.name.startswith("mutdyn$") or (ty.name in self.ir.records and self.ir.records[ty.name].attrs.get("exclusive_fields")):
                    # An exclusive result temporarily exercises its ancestor's loan.
                    if identity in self.dyn_lenders.get(holder, ()): continue
                    if identity in self.views.get(holder, ()): continue
                    self.fail("E172", "Access overlaps a live exclusive trait view", node,
                              "Finish using the exclusive view before accessing its lender. Deferred calls that use it keep the borrow live until block exit.",
                              notes=self.loan_notes(roots & backing, identity))
                self.fail("E172", "Access overlaps storage held by a live redirected slice", node,
                          "Finish using the redirected slice before accessing its backing storage, even after the alias or loop ends.",
                          notes=self.loan_notes(roots & backing, identity))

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
            if grant in self.iterations and not self.suspended(grant, node):
                allowed.add(grant)
                allowed |= self.ancestors(grant)
        # Scoped aliases and loop elements share the same access check.
        # Start with the innermost reborrow: its parent is suspended.
        for identity, backing in reversed(self.iterations.items()):
            if identity in allowed or not roots & backing or self.disjoint_iteration(identity, node): continue
            holder = self.info[identity]
            notes = self.storage_notes(roots & backing)
            name = holder["name"]
            if holder["kind"] == "iteration":
                element = name if "@" not in name else "the current element"
                self.fail("E172", "Access overlaps an exclusive iteration", node,
                          f"Use {element} for the current item, or access the collection outside the loop.",
                          notes=notes + (("Mutable iteration starts here", holder["token"]),))
            alias = name if "@" not in name else "the alias"
            self.fail("E172", "Access overlaps a scoped mutable alias", node,
                      f"Use {alias} for the borrowed value, or access the original storage after the block ends.",
                      notes=notes + (("Mutable alias declared here", holder["token"]),))

    def readonly_view(self, node):
        # Whether the place goes through a view field without mut, or a view payload: the
        # record may be a mut local, the bytes behind the field are still read-only.
        while node.kind in {"member", "index", "slice", "enum_borrow", "deref"}:
            base = node.children[0]
            if node.kind in {"member", "enum_borrow"} and node.attrs["resolved"].name == "slice":
                fields = {f.value: f for f in self.ir.records[base.attrs["resolved"].name].children}
                return node.kind == "enum_borrow" or not fields[node.value].attrs["mutable"]
            node = base
        return False

    def writable_backing(self, node):
        if self.readonly_view(node): return False
        identity = self.place_identity(node)
        if identity in self.redirects:
            return self.redirects[identity][1]
        if identity is None or "moves" in self.info[identity]: return False
        return self.info[identity]["mutable"] or identity in self.parents

    def require_writable_redirect(self, node):
        """Every place that writes through a mut slice or makes another one of it asks this."""
        identity = self.place_identity(node)
        if self.enforce and (identity in self.redirects and not self.redirects[identity][1] or self.readonly_view(node)):
            self.fail("E172", "Cannot write through a slice redirected to read-only backing", node)

    def loans(self, node, holders=None, alone=None):
        """What a write through node may not touch: the storage behind the live views. alone: written_alone."""
        # A loan of a loop or an alias inside the record names the record beside what its views borrow.
        result = set(self.forced_loans) if alone is None else self.forced_loans & {alone}
        if not (self.views or self.allocator_owners or self.redirects): return result
        through = self.place_identity(node)
        # Each kind of loan has its own table. Intersect it with liveness
        # first so an unrelated scalar never needs a per-binding check.
        if self.allocator_owners:
            for identity in self.live & self.allocator_owners.keys() & self.active:
                if identity != through and not self.allocated_before(identity):
                    result.update(self.allocator_owners[identity])
        if self.redirects:
            for identity in self.live & self.redirects.keys() & self.active:
                if identity != through and not self.redirects[identity][1]:
                    result.update(self.redirects[identity][0])
        if not self.views: return result
        # The target is the same for every view pinned by this write.
        path_known = False
        for identity in self.live & self.views.keys() & self.active:
            if identity == through: continue
            # A view-carrying record pins its sources whether or not its
            # scalar fields are mutable; writes through the record itself pass.
            if ((identity in self.view_records or not self.info[identity]["mutable"] or "moves" in self.info[identity]) and identity not in self.parents
                    and identity not in self.path_views and not (self.taken and identity in self.view_records and self.beside(identity, node))
                    and not (identity in self.ref_places and self.beside_ref(identity, node))):
                held, known = self.pinned_by(identity, alone), self.current(self.view_places, identity)
                if known:
                    if not path_known:
                        place = self.access_path(node)
                        path = place[1:] if place is not None else None
                        path_known = True
                    if path is not None: held = held - self.apart(known, path)
                result.update(held)
                if holders is not None and held: holders[identity] = held
        return result

    def beside_ref(self, identity, node):
        """Whether node is in another field than the one the local ref identity was made from."""
        place = self.access_path(node)
        made = self.current(self.ref_places, identity)
        return place is not None and made is not None and self.places_disjoint(place[1:], made)

    def ref_place(self, value):
        """The field place a ref expression names, when the checker marked it (argument_field_path)."""
        if value.kind != "prefix" or value.value != "ref": return None
        lent = self.current(self.ref_places, self.place_identity(value.children[0]))
        if lent is None and value.children[0].attrs.get("field_place"):
            place = self.access_path(value.children[0])
            lent = place and place[2] and place[1:]
        return lent or None

    def allocated_before(self, identity):
        """Whether the calls through this allocator_of local all end before the call or assignment being
        checked changes anything: its operands make them, as in buffer.push(mut rows, try clone(mut space,
        row)), in any order of evaluation, and nothing after it uses the local."""
        call, statement = self.calling, self.statement
        if call is None or "body" in statement.attrs: return False
        if identity in effective_live(self.ir, {*statement.attrs["live_after"], *statement.attrs["deferred_live"]}): return False
        inside = {id(name) for name, nested in self.named(identity, call) if nested}
        # A deferred call is checked at an exit, which is not the statement that holds it.
        return bool(inside) and inside == {id(name) for name, _ in self.named(identity, statement)}

    @staticmethod
    def named(identity, root):
        """The names of a binding in an expression or a statement, each with whether a call below root takes it."""
        pending = [(child, False) for child in expression_children(root)]
        while pending:
            node, nested = pending.pop()
            if node.kind == "name" and node.attrs.get("binding") == identity: yield node, nested
            nested = nested or node.kind == "call"
            pending += ((child, nested) for child in expression_children(node))

    def redirect_holder(self, roots, node):
        """The live mut slice, if there is one, that was redirected to storage which a write through node changes."""
        held = [identity for identity in sorted(self.live & self.redirects.keys() & self.active) if self.redirects[identity][1]]
        if not held: return None
        through = self.place_identity(node)
        if through in self.view_records and self.stays_inside(node): roots = {through}
        return next((identity for identity in held if identity != through and roots & self.redirects[identity][0]
                     and identity not in self.lenders(node)), None)

    def stays_inside(self, node):
        """Whether a write of node, a part of a record with views, reaches only the record itself."""
        if self.mut_view_record(node.attrs.get("resolved")): return False
        while node.kind in {"member", "index", "slice", "enum_borrow", "prefix", "deref"}:
            node = node.children[0]
            if node.attrs["resolved"].name == "slice": return False
        return True

    def lenders(self, node):
        """The redirected slices that the storage behind node was taken from: they lent it, so a write
        through node is a write through them."""
        found, place = set(), self.access_path(node)
        pending = [] if place is None else [place[1:]]
        while pending:
            identity, path = pending.pop()
            if identity in found: continue
            found.add(identity)
            lent, apart = self.lent_by.get(identity, ({}, False))
            if path and path[0] in lent and not apart: pending.append(lent[path[0]])
            elif apart or len(set(lent.values())) == 1: pending.extend(lent.values())
        return found

    def lend(self, identity, value):
        """Record where the mut slices in a new binding were taken from: by literal field,
        by returned parameter index for calls, or {None: place} for a single place."""
        lent, written = self.lending_places(value), self.field_writes.get(id(value), {})
        apart = sum(map(len, written.values())) == len(set().union(*written.values()))
        if None in lent.values(): self.lent_by.pop(identity, None)
        else: self.lent_by[identity] = lent, apart

    def lending_places(self, value):
        if value.kind == "record":
            fields = {field.value: field.attrs for field in self.ir.records[value.attrs["resolved"].name].children}
            return {name: self.lending_place(held) for name, held in value.attrs["fields"].items()
                    if fields[name]["type"].name == "slice" and fields[name]["mutable"]}
        if value.kind == "call" and self.returns_mut_view_record(value.attrs["resolved"]):
            name, arguments = self.ir.call_parts(value)
            if name in self.summaries:
                # The call checked these arguments pairwise exclusive. A write through
                # any result field may therefore use their grants, until a descriptor
                # is redirected. A scratch argument absent from the summary lends nothing.
                params = self.ir.functions[name].attrs["params"]
                return {i: self.lending_place(arguments[i]) for i in self.summaries[name]
                        if i >= 0 and params[i].attrs["mutable"]}
        return {None: self.lending_place(value)}

    def lending_place(self, value):
        while value.kind == "prefix": value = value.children[0]
        if value.kind == "call" and (function := self.ir.functions.get(self.ir.call_parts(value)[0])):
            # The storage that the result can write comes from what the call could write.
            places = {self.lending_place(argument) for argument, parameter in zip(self.ir.call_parts(value)[1], function.attrs["params"])
                      if self.mut_view_record(parameter.attrs["type"])
                      or parameter.attrs["type"].name == "slice" and parameter.attrs["mutable"]}
            return places.pop() if len(places) == 1 else None
        place = self.access_path(value)
        return place and place[1:]

    def node_path(self, node):
        # The binding and field path a read or write of node reaches, or None
        # when it may reach the whole root.
        if self.ref_places and (lent := self.current(self.ref_places, self.place_identity(node))): return lent
        if node.kind == "name":
            return self.access_paths.get(id(node)) or self.iteration_paths.get(node.attrs.get("binding"))
        place = self.access_path(node)
        return None if place is None else place[1:]

    def excused(self, roots, node, partial=None):
        # Roots a call argument holds only at field paths that diverge from the
        # path node reaches: f(mut p.right, p.left[0]) touches disjoint places.
        partial = self.partial if partial is None else partial
        if not roots or not partial: return set()
        place, known = self.node_path(node), self.current(self.view_places, self.place_identity(node)) if self.view_places else None
        return {root for root in roots if root in partial and (
            place is not None and all(self.places_disjoint(place, held) for held in partial[root])
            or known and root in known and all(self.places_disjoint(shown, held) for shown in known[root] for held in partial[root]))}

    def field_argument(self, node):
        # A field place that the checker marked, the element alias of an
        # iteration that walks one field path, or a local ref made from a field.
        return (node.attrs.get("field_place") or (node.kind == "name" and node.attrs.get("binding") in self.iteration_paths)
                or self.ref_places and self.place_identity(node) in self.ref_places)

    def places(self, node, roots):
        """root -> the field places through which alone the view node shows storage of that root, or what
        the root borrows. A root that is left out may be shown at any place."""
        while node.kind == "prefix" and node.value in {"ref", "try"}: node = node.children[0]
        base = node
        while base.kind in {"member", "index", "slice", "deref"} or base.kind == "prefix" and base.value == "try": base = base.children[0]
        if base.kind == "call": return self.result_places.get(id(base), {})
        if base.kind != "name": return {}
        if base.attrs.get("binding") in self.rebound_task_loans: return {}
        known = self.view_places.get(base.attrs.get("binding"))
        if known is not None: return known
        place = self.node_path(node) if self.field_argument(node) else None
        if place is None or not place[1]: return {}
        return dict.fromkeys(roots & self.lent_roots(place), (place,))

    def apart(self, known, place):
        """The roots of a view with these places whose storage it shows only beside place."""
        return {root for root, shown in known.items() if all(self.places_disjoint(place, held) for held in shown)}

    def reached_roots(self, place):
        # The storage root a place resolves to: itself, or through element
        # aliases with field paths the root their outermost iteration walks.
        anchor = self.place_chain(place)[-1][0]
        return {anchor} if anchor not in self.views and anchor not in self.redirects else set()

    def lent_roots(self, place):
        """reached_roots for an argument of a call, also for a field of a record with views. No view points
        into the record that holds it, so the call reaches the record, and what its views borrow, only through
        that field, also a mut []T one: nothing else in the record reaches what it can write (lent_apart)."""
        anchor = self.place_chain(place)[-1][0]
        if anchor in self.view_records and anchor not in self.mut_results: return self.views[anchor] | {anchor}
        return self.reached_roots(place)

    def lent_again(self, lenders, exclusive):
        """What a settled_write argument may change: for each name, the roots that the earlier arguments of
        its call lend through that name alone, and what the outer call allows beside them. lenders holds the
        place, the parameter and the roots of each earlier argument that may be written."""
        taken = {}
        for place, parameter, roots in lenders:
            name = self.fixed_owner(place, parameter)
            for root in roots | {self.place_identity(place)}: taken.setdefault(root, set()).add(name)
        found = {name: roots - taken.keys() for name, roots in self.rewritten.items()}
        for root, names in taken.items():
            name = next(iter(names))
            if len(names) == 1 and name is not None and (root not in exclusive or root in self.rewritten.get(name, ())):
                found[name] = found.get(name, frozenset()) | {root}
        return found

    @staticmethod
    def fixed_owner(node, parameter):
        """The name of a mut argument that is a name or a field path of it, without an index: no write through
        the name moves or frees that place. None for a slice, a trait view and an allocator, which are passed
        as what they point to."""
        ty = parameter.attrs["type"] if parameter else node.attrs["resolved"]
        if ty.name in {"slice", "ref", "Allocator"} or parameter and parameter.attrs.get("dyn_trait") or ty != node.attrs["resolved"]: return None
        while node.kind == "member": node = node.children[0]
        return node.attrs.get("binding") if node.kind == "name" else None

    def check_read(self, roots, exclusive, node):
        self.check_iteration_access(roots, node)
        if self.task_loans: check_task_loans(self, roots, node, False)
        if not self.enforce or not exclusive: return
        overlap = (roots & exclusive) - self.settled
        if overlap and overlap - self.excused(overlap, node):
            self.fail("E172", "Read overlaps an exclusive argument or active mutation", node,
                      KEPT_VIEW if self.keeps_view else "Bind the value with let before the call.")

    def write_path(self, node):
        # The binding and field path a write reaches: a field place, or the
        # element alias of a field-path iteration.
        place = self.access_path(node)
        if place is None: return None
        name, identity, path = place
        if identity in self.iteration_paths:
            return self.iteration_paths[identity]
        # A field path of a record with views names storage of the record itself, or what its field shows.
        return None if identity in self.redirects or identity in self.views and identity not in self.view_records else (identity, path)

    def check_path_loans(self, roots, node):
        held = roots & self.loan_paths.keys()
        if not held: return
        place = self.write_path(node)
        for root in held:
            if place is None or place[0] != root or not all(
                    any(a != b for a, b in zip(place[1], path)) for path in self.loan_paths[root]):
                self.fail("E172", f"Cannot mutate or move {self.info[root]['name']} while a read-only iteration of it is live", node)

    @staticmethod
    def through_element(node):
        # Whether a place is inside storage a call could move or release: an element of a buffer or a slice.
        while node.kind in {"member", "index", "enum_borrow", "deref"}:
            if node.kind == "index" and node.children[0].attrs["resolved"].name in {"buffer", "slice"}: return True
            node = node.children[0]
        return False

    def check_assigned(self, roots, node):
        # The place was resolved before the value, which may read its storage but not move it.
        # Through a mut []T a callee writes elements, but can release nothing if they own nothing.
        lent = node.attrs.get("resolved")
        if lent is not None and lent.name == "slice" and not self.owns(lent.elem): return
        held, place = self.assigned
        path = self.node_path(node)
        if roots & held and not (place and path and self.places_disjoint(path, place)):
            names = [self.info[r]["name"] for r in sorted(roots & held) if r >= 0]
            self.fail("E172", f"Cannot mutate or move {', '.join(names) or 'storage'} in the value assigned to one of its elements", node,
                      "Bind the value with let before the assignment.")

    def check_write(self, roots, borrowed, exclusive, node):
        self.check_iteration_access(roots, node)
        if self.task_loans: check_task_loans(self, roots, node, True)
        if self.enforce and self.assigned: self.check_assigned(roots, node)
        through = self.place_identity(node)
        if self.enforce and self.loan_paths: self.check_path_loans(roots | {through} if through in self.view_records else roots, node)
        # Nothing writes static bytes; a view of what the value itself stores names the value.
        roots = roots - {STATIC} | ({through} if through in self.view_records else set())
        alone = self.written_alone(through) if self.enforce and self.view_records else None
        pins = [r for r in sorted(self.live & self.view_records & self.active)
                if r != through and roots & self.pinned_by(r, alone) and not (self.taken and self.beside(r, node))] if self.enforce and self.view_records else []
        if pins:
            notes = self.loan_notes(roots & self.views[pins[0]], pins[0])
            if pins[0] in self.mut_results:
                self.fail("E715", f"Cannot mutate or lend storage while the mut result {self.info[pins[0]]['name']} refers to it", node,
                          "Reading it is allowed; change it after the last use of the result.", notes=notes)
            hint = "Finish using the record before changing its backing storage."
            holder = self.info[pins[0]]
            if self.points_into(holder["type"]):
                name = holder["name"] if "@" not in holder["name"] else "the record"
                hint = f"Change the borrowed storage after the last use of {name}."
                if self.loop_exits:
                    hint += " If iteration keeps the borrow live, apply the changes after the loop."
            self.fail("E715", "Cannot mutate storage borrowed by a live view-carrying record", node, hint, notes=notes)
        if not self.enforce: return
        for identity in sorted((self.live & self.allocator_owners.keys() & self.active) - {through}) if self.allocator_owners else ():
            held = sorted(root for root in roots & self.allocator_owners[identity] if root >= 0)
            if held and not self.allocated_before(identity):
                self.fail("E172", f"Cannot change or move {self.info[held[0]]['name']} while {self.info[identity]['name']}, the allocator of its storage, is live", node,
                          "Finish the calls that allocate through it first, or make it again after this change.",
                          notes=self.loan_notes(set(held), identity))
        names = lambda: ', '.join(self.info[r]["name"] for r in sorted(roots) if r >= 0) or 'storage'
        holder = self.redirect_holder(roots, node) if self.redirects else None
        if holder is not None:
            backing = roots & self.redirects[holder][0]
            out, owner = self.info[holder]["name"], self.info[min((r for r in backing if r >= 0), default=holder)]
            own, lent = owner["name"], "[0..]" if owner["type"].name in {"array", "buffer", "slice"} else ".field[0..]"
            self.fail("E172", f"Cannot mutate or move {names()} while the slice {out} refers to it", node,
                      f"{out} is used again later, and setting it again does not end that use. Make every change of {own} first and set {out} "
                      f"after the last one; until then lend {own} to one call at a time, as in fill(mut {own}{lent}).",
                      notes=self.loan_notes(backing, holder))
        again = self.rewritten.get(through, frozenset()) if self.rewritten else frozenset()
        if roots & (self.loans(node, alone=alone) | self.kept_temporaries | self.waiting | (borrowed - self.excused(roots & borrowed, node, self.held_partial))
                    | (exclusive - again - self.excused(roots & exclusive, node))):
            holders = {}
            self.loans(node, holders, alone)
            holder = min((key for key, sources in holders.items() if roots & sources), default=None)
            notes = self.storage_notes(roots) if holder is None else self.loan_notes(roots & holders[holder], holder)
            hint = "Finish using the view or argument before changing or moving its storage."
            if holder is not None and "moves" in self.info[holder]:
                name = self.info[holder]["name"]
                hint = (f"{name} borrows all that it is ever set to, from its declaration to its last use. "
                        f"Change {names()} before or after that, or declare a new view with let.")
            self.fail("E172", f"Cannot mutate or move {names()} while a read-only view or argument is live", node, hint, notes=notes)

    def expression(self, node, borrowed=frozenset(), exclusive=frozenset(), path_known=False):
        kind = node.kind
        if kind == "name":  # not a call's own result, so views_temporary has nothing to add
            identity = node.attrs.get("binding")
            if identity is None:
                roots = {CONTEXT} if node.value == "context" else set()
            elif identity in self.redirects:
                roots, _ = self.redirects[identity]
                if self.enforce and not roots <= self.active:
                    self.fail("E171", "A redirected slice must still refer to live backing storage", node)
            else:
                held = self.views.get(identity)
                roots = {identity} if held is None else set(held)
            # check_read finds nothing to compare without one of these.
            if self.task_loans or self.enforce and (exclusive or self.locks or self.iterations):
                self.check_read(roots, exclusive, node)
            return roots
        if kind == "literal" and not node.children:
            resolved = node.attrs.get("resolved")
            if resolved is None or resolved.elem is None: return set()
        if not path_known and kind in _PROJECTIONS:
            place = self.access_path(node)
            if place is not None and id(place[0]) not in self.access_paths:
                self.access_paths[id(place[0])] = place[1:]
                self.place_nodes[id(place[0])] = node
        roots = self.origins_of(node, borrowed, exclusive)
        if roots or not self.enforce: return roots
        # Only a slice can be a view of a call's own result: leave every other type out first.
        resolved = node.attrs.get("resolved")
        if resolved is None or resolved.name != "slice": return roots
        return {TEMPORARY} if self.views_temporary(node) else roots

    @staticmethod
    def views_temporary(node):
        # A view taken of a call's own result has no binding behind it. An error
        # union may hold no view at all, so nothing later would miss the origin.
        resolved = node.attrs.get("resolved")
        if resolved is None or resolved.name != "slice": return False
        if node.kind == "call": return node.children[0].value == "view"
        if node.kind not in {"slice", "member", "index"}: return False
        while node.kind in {"slice", "member", "index", "enum_borrow", "deref"}: node = node.children[0]
        return node.kind != "static_table"

    def move_writes(self, identity, ty, roots):
        # Moving an owner or a host token with read-only views invalidates its own storage.
        # The referents are still read (and lent to the new owner). Keep the
        # whole-root check when either side can write through a shared view.
        if (identity not in self.view_records or not self.view_record(ty)
                or not affine(ty, self.ir.records) or self.writes_through(ty)):
            return roots
        for other in self.live & self.active - {identity}:
            if other in self.redirects and roots & self.redirects[other][0]: return roots
            if (other in self.view_records and roots & self.views[other]
                    and (other in self.mut_results or self.writes_through(self.info[other]["type"]))):
                return roots
        return {identity}

    def origins_of(self, node, borrowed, exclusive):
        kind = node.kind
        if kind == "static_table": return {STATIC}
        if kind in _PROJECTIONS:
            # The outermost projection has already walked this base.
            # Index and range operands still start independent paths.
            roots = self.expression(node.children[0], borrowed, exclusive, path_known=True)
            for child in node.children[1:]:
                self.expression(child, borrowed | roots, exclusive)
            if self.stored_inside(node) and not self.in_static_table(node):
                roots = roots | {self.storage_of(node)}
            if self.ir_drops: self.keep_temporary(node, roots)
            return roots
        if kind == "prefix":
            roots = self.expression(node.children[0], borrowed, exclusive)
            if "task_join" in node.attrs: join_task(self, node.attrs["task_join"])
            if node.value == "move":
                ty = node.children[0].attrs["resolved"]
                if ty.name == "slice" or borrowed_type(ty): return roots
                held = set(borrowed)
                if self.redirects:
                    for identity in self.live & self.redirects.keys() & self.active:
                        held.update(self.redirects[identity][0])
                given = node.children[0].attrs.get("binding")
                self.check_write(self.move_writes(given, ty, roots), held, exclusive, node.children[0])
                if given in self.guards:  # its new owner destroys it
                    self.pinned = self.pinned - {given}
                    self.given.add(given)
                # The views of a moved record still borrow what they borrowed.
                return roots if self.view_value(ty) else {TEMPORARY}
            if node.value == "ref":
                # A reference into a view-carrying value points at the value, not at what it borrows.
                place = node.children[0]
                while place.kind in {"member", "index", "enum_borrow"}:
                    place = place.children[0]
                    if self.view_value(place.attrs.get("resolved")):
                        return roots if self.in_static_table(place) else roots | {self.storage_of(place)}
                return roots
            if node.value == "try":
                self.check_defers(0)
                return roots
            return set()
        if kind == "call":
            if node.attrs.get("iteration_advance") and self.enforce:
                # for mut steps the cursor right after binding the item alias
                # and before the body runs: advance takes the collection by ref
                # and only reads it, and no write through the alias has
                # happened yet, so the read cannot observe a torn state.
                self.enforce = False
                try:
                    return self.call(node, borrowed, exclusive)
                finally:
                    self.enforce = True
            return self.call(node, borrowed, exclusive)
        if kind == "binary":
            left = self.expression(node.children[0], borrowed, exclusive)
            left_type = node.children[0].attrs["resolved"]
            # An operand that carries a view is read again by the operator, after the right one ran.
            # A scalar cannot lend to its sibling or need a deferred Cleanup.
            # Both expressions must still run their own checks. The right
            # operand can project from a temporary with a Cleanup.
            if left_type.elem is None and left_type.name in self.scalar_names and node.value != "catch":
                right = self.expression(node.children[1], borrowed, exclusive)
                if self.ir_drops: self.keep_temporary(node.children[1], right)
                return set()
            keep = left if left and (
                left_type.name == "slice" or borrowed_type(left_type) or self.view_value(left_type)
                or self.view_result(left_type) or self.owns(left_type)) else set()
            outer_waiting = self.waiting
            if node.value != "catch":  # the fallback runs when there is no value
                if self.ir_drops and keep: self.keep_temporary(node.children[0], keep)
                self.wait(node.children[0], left)
            right = self.expression(node.children[1], borrowed | keep, exclusive)
            self.waiting = outer_waiting
            if self.ir_drops and node.value != "catch": self.keep_temporary(node.children[1], right)
            if node.value == "catch" and (borrowed_type(node.attrs["resolved"]) or self.view_result(left_type)):
                if self.enforce and TEMPORARY in right:
                    self.fail("E171", "A view of a temporary made in a catch fallback ends with the fallback; bind its owner with let first", node.children[1])
                return left | right
            return set()
        if kind == "variant" and self.view_enum(node.attrs["resolved"]):
            for child in node.children:
                found = self.expression(child, borrowed, exclusive)
                if child.attrs["resolved"].name == "slice" or self.view_value(child.attrs["resolved"]): return found
            # A variant without a view borrows nothing, like a literal.
            return {STATIC}
        if kind == "enum_take" and (node.attrs["tag"] == "value" or self.view_enum(node.children[0].attrs["resolved"])):
            # The payload of a held result keeps the roots the result was bound with.
            roots = self.expression(node.children[0], borrowed, exclusive)
            ty = node.attrs["resolved"]
            return roots if ty.name == "slice" or borrowed_type(ty) or self.view_value(ty) else {TEMPORARY} if ty.name in {"array", "buffer"} else set()
        outer_waiting = self.waiting
        for child in expression_children(node):
            self.wait(child, self.expression(child, borrowed, exclusive))
        self.waiting = outer_waiting
        if kind == "cast" and node.attrs.get("raw_slice"):
            return {UNSAFE_BLOCK}
        if node.attrs.get("resolved") and node.attrs["resolved"].name in {"array", "buffer"}:
            return {TEMPORARY}
        if kind == "record" and self.view_record(node.attrs["resolved"]):
            # Fields run in written order; a later one cannot write what an earlier view borrows.
            roots, written, viewed, apart = set(), {}, {}, node.attrs.get("apart_fields", ())
            fields = {field.value: field.attrs for field in self.ir.records[node.attrs["resolved"].name].children}
            for name, value in node.attrs["fields"].items():
                # Once an exclusive descriptor exists even reading its backing
                # through a later field initializer would bypass the grant.
                found = self.expression(value, borrowed | roots, exclusive)
                mutable = fields[name]["type"].name == "slice" and fields[name]["mutable"]
                if mutable: self.require_writable_redirect(value)
                if fields[name].get("dyn_mut"):
                    exclusive = exclusive | found
                    self.partial = {root: held for root, held in self.partial.items() if root not in found}
                    mutable = True
                if fields[name].get("dyn_trait") or fields[name]["type"].name in ("slice", "ref") or self.view_value(fields[name]["type"]):
                    others = {**written, **viewed} if mutable else written
                    self.check_fields(found, set().union(*(held for other, held in others.items() if (name, other) not in apart)), value)
                    roots |= found
                    (written if mutable else viewed)[name] = found
            self.field_writes[id(node)] = written
            return roots or {TEMPORARY}
        if kind == "record":
            return {TEMPORARY}
        return set()

    def written(self, value, roots):
        """The roots that a new record can write: those of its mut fields, or all of them for the result of a call."""
        fields = self.field_writes.get(id(value))
        return roots if fields is None else set().union(*fields.values())

    def check_fields(self, roots, others, node):
        """Storage that a record can write through one field is behind no other field of it. So two
        fields of any record are apart, for the tasks that get one each (task_loans.py) as well."""
        shared = sorted(self.info[root]["name"] for root in roots & others if root >= 0)
        if self.enforce and shared:
            self.fail("E172", f"Two fields of this record would reach {shared[0]}, and one of them can write it", node,
                      f"Give each field a range of its own, as in {shared[0]}[0..n] and {shared[0]}[n..], with let n. "
                      "Or keep one view in a local, or copy what it shows.")

    def lends_itself(self, function, index, owner):
        # A reference returned through a ref or mut parameter can point at a
        # scalar field of a view record, whose read alone names only its views.
        parameter = function.attrs["params"][index]
        # An immutable local made entirely of shared references (e.g. map.Pairs)
        # has no inline storage that a returned record can borrow. Its fields
        # lend their referents, already in actual_origins. A bare ref result
        # could still name the local itself, so keep that case conservative.
        if owner in self.view_records and parameter.attrs.get("readonly"):
            local = self.info[owner]
            ty = parameter.attrs["type"]
            if (local["kind"] == "local" and not local["mutable"] and local["type"] == ty
                    and self.view_record(ty) and self.view_record(function.attrs["return"])
                    and all(f.attrs["type"].name == "ref" for f in self.ir.records[ty.name].children)):
                return False
        # So can a reference field of a returned record.
        if (owner in self.view_records and self.points_into(function.attrs["return"])
                and (parameter.attrs.get("readonly") or parameter.attrs["mutable"])):
            return True
        # A view-carrying ref argument may also lend a view of its own storage.
        return (bool(parameter.attrs.get("readonly")) and self.view_value(parameter.attrs["type"])
                and (self.points_into(function.attrs["return"]) or not self.only_views(parameter.attrs["type"])))

    @staticmethod
    def in_static_table(node):
        while node.kind in {"member", "index", "slice", "enum_borrow"}: node = node.children[0]
        return node.kind == "static_table"

    def stored_inside(self, node):
        # An owned or inline field of a view-carrying record lives in the record,
        # not in the storage its views borrow. So does a payload matched in place.
        if node.kind not in {"member", "enum_borrow"}: return False
        base, ty = node.children[0].attrs.get("resolved"), node.attrs.get("resolved")
        if ty is not None and ty.elem is None and ty.name in self.scalar_names: return False
        return (base is not None and ty is not None and self.view_value(base)
                and (ty.name in {"array", "buffer"} or self.owns(ty)
                     or ty.name in self.ir.records and not self.view_value(ty)))

    @staticmethod
    def track_spans(spans, roots, held, base):
        """Keep a root's exemption only while every loan uses one named base.

        A different descriptor can reach the same root at another offset.
        Once a non-span or another base holds it, the whole root stays held.
        This includes the outer call's loans, which start in held.
        """
        for root in roots:
            if root not in held and base is not None:
                spans[root] = base
            elif spans.get(root) != base:
                spans.pop(root, None)

    def parameter_facts(self, name, function):
        """For each parameter: itself, whether it is mutable, whether its argument stays borrowed for the
        call, and whether it takes a trait view. Declarations do not change during the pass, so each
        function is asked once, whatever the number of its calls."""
        facts = self.parameters_known.get(name)
        if facts is None:
            facts = self.parameters_known[name] = [(
                parameter, parameter.attrs["mutable"],
                bool(parameter.attrs["type"].name == "slice" or borrowed_type(parameter.attrs["type"])
                     or self.view_value(parameter.attrs["type"]) or parameter.attrs.get("readonly")),
                parameter.attrs["type"].name.startswith("mutdyn$"), bool(parameter.attrs.get("dyn_trait")))
                for parameter in function.attrs["params"]]
        return facts

    def call(self, node, borrowed, exclusive):
        name, arguments = self.ir.call_parts(node)
        if name == "native_allocator": return set()
        function = self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
        # Only later arguments consume these loans. A call using context
        # has an implicit write after its final explicit argument. Its
        # result, tasks and tokens separately consume actual_origins.
        using = function and function.attrs.get("using")
        retain = len(arguments)
        outer_partial, outer_held_partial = self.partial, self.held_partial
        self.held_partial = {}
        if self.defer_call_loans:
            if not using: retain -= 1
            # Copy the outer sets and field paths only before extending
            # them. Only disjoint subslices need the span dictionaries.
            held, writes = borrowed, exclusive
            span_held = span_writes = None
        else:
            held, writes = set(borrowed), set(exclusive)
            span_held, span_writes = {}, {}
            self.partial = outer_partial.copy()
        outer_keeps, keeps = self.keeps_view, self.keeps_view is None or self.keeps_view and self.shows(node)
        summary = self.summaries.get(name)
        shown = {} if (self.enforce or self.settling) and (name == "view" or summary is not None) else None
        outer_settled, outer_waiting, outer_rewritten = self.settled, self.waiting, self.rewritten
        actual_origins, lenders = [], []
        type_operand = TYPE_OPERAND_POSITIONS.get(name)
        parameters = self.parameter_facts(name, function) if function else None
        changes_first = name in FIRST_ARGUMENT_MUTATORS
        inspected = not function and name in INSPECTING_INTRINSICS
        for index, argument in enumerate(arguments):
            if index == type_operand:
                actual_origins.append(set())
                continue
            parameter, mutable, is_view, writes_trait, takes_trait = parameters[index] if function else (None, False, False, False, False)
            mutable = mutable or changes_first and index == 0
            actual = argument.children[0] if mutable else argument
            trait_loan = parameter and (takes_trait or index == 0 and function.attrs.get("dyn_loan") == "caller")
            # A trait descriptor can lend its backing before this argument's
            # own write check. Detach first so seen_* observes that update.
            if trait_loan or index < retain and mutable:
                if writes is exclusive: writes = set(exclusive)
                if self.partial is outer_partial: self.partial = outer_partial.copy()
            if held is borrowed and (trait_loan or index < retain and not mutable and (is_view or inspected)):
                held = set(borrowed)
            base = self.place_identity(actual) if argument.attrs.get("subslice_span") else None
            if base is not None and argument.attrs.get("disjoint_subslice"):
                seen_held = {root for root in held if span_held.get(root) != base} if span_held else set(held)
                seen_writes = {root for root in writes if span_writes.get(root) != base} if span_writes else set(writes)
            else:
                seen_held, seen_writes = held, writes
            if argument.attrs.get("settled_read"):
                # Nothing is written through the earlier mut arguments before
                # the callee starts; check_write still refuses any write here.
                self.settled = outer_settled | (writes - exclusive)
            if argument.attrs.get("settled_write"): self.rewritten = self.lent_again(lenders, exclusive)
            elif outer_rewritten and lenders:
                # What this call lends is not free for its other arguments, whatever the outer call allows.
                lent = set().union(*(roots for _, _, roots in lenders))
                self.rewritten = {name: roots - lent for name, roots in outer_rewritten.items()}
                if not argument.attrs.get("settled_read"): self.settled = outer_settled - lent
            self.keeps_view = keeps and (is_view or not function and self.shows(actual))
            roots = self.expression(actual, seen_held, seen_writes)
            actual_origins.append(roots)
            # A call's summary is fixed for this pass. Only sources of
            # its result need a projection beyond this argument list.
            if shown is not None and (name == "view" or index in summary):
                shown[index] = self.places(actual, roots)
            if writes_trait:
                # Pin the descriptor as well as its backing storage. A loan
                # through a child view also suspends each forwarding parent.
                holder = self.place_identity(actual)
                if function.attrs.get("dyn_loan") == "caller":
                    actual_origins[-1] = roots | {holder} | self.dyn_lenders.get(holder, set())
                elif self.enforce and (parameter.attrs.get("dyn_write") or parameter.attrs.get("dyn_mut")):
                    if holder in self.loans(actual) | held | self.kept_temporaries | self.waiting:
                        self.fail("E172", "Cannot mutate or forward a trait view while a method result is live", actual)
            if trait_loan:
                # The erased descriptor travels by value, but its lender
                # stays borrowed until every argument has been consumed.
                if parameter.attrs.get("dyn_mut"):
                    if self.enforce and roots & (held | writes):
                        self.fail("E172", "Exclusive trait arguments overlap another live loan", argument)
                    writes.update(roots)
                    for root in roots: self.partial.pop(root, None)
                    lenders.append((actual, parameter, roots))
                else:
                    self.check_read(roots, writes, argument)
                    held.update(roots)
                    for root in roots: self.held_partial.pop(root, None)
            if mutable:
                self.require_writable_redirect(actual)
                outer_calling, self.calling = self.calling, node
                self.check_write(roots, seen_held, seen_writes, actual)
                self.calling = outer_calling
                if index >= retain:
                    self.settled, self.rewritten = outer_settled, outer_rewritten
                    continue
                if base is not None or span_writes:
                    if span_writes is None: span_writes = {}
                    self.track_spans(span_writes, roots, writes, base)
                place = self.node_path(actual) if self.field_argument(actual) else None
                # The outer call lets this argument change these roots, so only this call's own loans count.
                again = outer_rewritten.get(place[0], frozenset()).difference(*(lent for _, _, lent in lenders)) if outer_rewritten and place else ()
                lenders.append((actual, parameter, roots))
                for root in roots:
                    if place is not None and place[1] and root in self.lent_roots(place) and (root not in writes or root in self.partial or root in again):
                        self.partial[root] = self.partial.get(root, ()) + (place,)
                    else:
                        self.partial.pop(root, None)
                writes.update(roots)
            else:
                # Slice arguments and builtin inspection keep storage borrowed for
                # the entire call, including evaluation of later arguments.
                if index < retain and (is_view or inspected):
                    if base is not None or span_held:
                        if span_held is None: span_held = {}
                        self.track_spans(span_held, roots, held, base)
                    # The same projection also describes the loan held
                    # during this call. No other operand has run since.
                    found = shown[index] if shown is not None and index in shown else self.places(actual, roots)
                    for root in roots:
                        if root in found and (root not in held or root in self.held_partial):
                            self.held_partial[root] = self.held_partial.get(root, ()) + found[root]
                        else:
                            self.held_partial.pop(root, None)
                    held.update(roots)
                if self.ir_drops: self.wait(actual, roots)
            self.settled, self.rewritten = outer_settled, outer_rewritten
        self.partial, self.held_partial, self.waiting = outer_partial, outer_held_partial, outer_waiting
        self.keeps_view = outer_keeps
        if function and self.token_pairs.active: self.token_pairs.call(self, node, function, arguments, actual_origins)
        if self.enforce and "task_spawn" in node.attrs: lend_to_task(self, node, function, arguments, actual_origins)
        if using: self.check_write({CONTEXT}, held, writes, node)
        # A generated shared adapter restores its receiver from the first
        # parameter. Its paired caller invokes the slot on that same address.
        # Neither can select a by-value sibling as the source of a loan.
        role = self.function.attrs.get("dyn_loan")
        if ((role == "caller" and node.attrs.get("indirect")) or
                (role == "adapter" and name == "closure_env_read")):
            return actual_origins[0]
        if name == "view" and arguments[0].attrs["resolved"].name == "str":
            return {STATIC}  # every str is a literal (SPEC.md, "String bytes"; tests/test_str_views.py)
        # A branch may select any shared input. Keep all possible lenders
        # through the last use of the result, excluding by-value selectors.
        if node.attrs.get("dyn_local") and function and function.attrs.get("dyn_return"):
            return set().union(*(roots for param, roots in zip(function.attrs["params"], actual_origins)
                                 if param.attrs.get("readonly") or param.attrs["mutable"] or param.attrs.get("dyn_trait")))
        # A local trait view borrows the maker’s sole, named receiver.
        if name == "view" and shown: self.result_places[id(node)] = shown[0]
        if name in {"view", "arena_from_slice", "allocator_of"} or node.attrs.get("dyn_local") or node.attrs.get("dyn_made"):
            return actual_origins[0]
        if summary is not None:
            result = set() if self.enforce or summary else {UNKNOWN}
            found, whole = {}, set()  # the places of the result, and the roots it may show at any place
            for index in summary:
                if index < 0:
                    result.add(STATIC if index == STATIC else TEMPORARY)
                else:
                    lent = actual_origins[index] - (self.beside_view(arguments[index]) if self.rebinding else set())
                    owner = self.place_identity(arguments[index])
                    if owner is not None and self.lends_itself(function, index, owner): lent = lent | {owner}
                    parameter = function.attrs["params"][index].attrs
                    if parameter.get("readonly") and not self.stable_ref_result_argument(arguments[index], parameter["type"]):
                        # The record ends with the call, but what it shows does not: a write must still see it.
                        lent = lent | {TEMPORARY}
                    result.update(lent)
                    if shown is None: continue
                    held = shown.get(index, {})
                    whole |= lent - held.keys()
                    for root in lent & held.keys(): found[root] = found.get(root, ()) + held[root]
            if shown is not None and "indirect" not in node.attrs: self.result_places[id(node)] = {root: at for root, at in found.items() if root not in whole}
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

    def temporary_ref_notes(self, node):
        """Locate the temporary on the error path without evaluating the call again."""
        if node.kind not in {"bind", "return"} or not node.children: return ()
        call = node.children[0]
        if call.kind == "prefix" and call.value == "try": call = call.children[0]
        if call.kind != "call": return ()
        name, arguments = self.ir.call_parts(call)
        if name not in self.summaries: return ()
        # Only parameters that can lend to this result matter. An unrelated
        # expression passed by ref can safely end with the call.
        for index in sorted(self.summaries[name]):
            if index < 0: continue
            parameter = self.ir.functions[name].attrs["params"][index]
            actual = arguments[index]
            if parameter.attrs.get("readonly") and not self.stable_ref_result_argument(actual, parameter.attrs["type"]):
                return (("This argument uses temporary storage that ends with the call", actual.token),
                        ("The result can borrow through this ref parameter", parameter.token))
        return ()

    def returned_parameter(self, root, info):
        # A shared trait parameter copies the descriptor, but a scalar
        # loan returned by its methods still points into caller storage.
        if info["kind"] == "parameter" and dyn_loan_result(self.function.attrs["return"]):
            view = self.ir.records.get(info["type"].name)
            if view and view.attrs.get("dyn_methods") and not view.attrs.get("dyn_mut"):
                return True
        if self.function.attrs.get("dyn_loan"):
            return root == self.function.attrs["params"][0].attrs["binding"]
        if self.function.attrs.get("mut_result"):
            # E!mut V projects from the one mut parameter; the caller pins its argument.
            return info['kind'] == 'parameter' and info['mutable']
        if info['kind'] == 'parameter' and info['mutable'] and info['type'].name == 'slice':
            # Only records with writable view fields may return mutable slice
            # origins. The caller pins the union across all return paths.
            return self.returns_mut_view_record(self.function.attrs["return"])
        return (info['kind'] == 'parameter' and not info['mutable']
                and (info['type'].name in {'slice', 'str'} or borrowed_type(info['type']) or root in self.readonly_parameters
                     or info['type'].name in self.ir.records and self.only_views(info['type'])
                     and not self.points_into(self.function.attrs["return"])))

    def validate_view(self, roots, node, returned=False):
        if not self.enforce:
            return
        if not roots or roots & {TEMPORARY, CONTEXT, EXPIRED}:
            if TEMPORARY in roots and not returned and (notes := self.temporary_ref_notes(node)):
                self.fail("E171", "The borrowed result would outlive a temporary argument", node,
                          "Bind the argument with let using the parameter’s value type, then pass that local by ref.", notes=notes)
            self.fail("E171", "A view must refer to stable local storage or a read-only slice parameter, not a temporary or context", node,
                      "" if returned else "Bind the value to a local of its own first, as in let text = name(), then view that local.")
        if returned:
            for root in roots - {STATIC}:
                if root == UNSAFE_BLOCK:
                    self.fail("E371", "A slice from c.slice_from cannot be returned: it borrows from its unsafe block", node)
                info = self.info[root]
                if not self.returned_parameter(root, info):
                    self.fail("E171", "Returned views may originate only from read-only slice or ref parameters; this path refers to local, owned, or mutable storage", node,
                              "Borrow from a read-only slice or ref parameter, or return an owned value.",
                              notes=self.storage_notes({root}))

    def bind_origins(self, node, roots):
        if roots or node.attrs["resolved"].name != "error": self.validate_view(roots, node)
        identity = node.attrs["binding"]
        self.views[identity] = roots
        if self.rebound_task_loans: self.rebound_task_loans -= {identity}
        self.info[identity]["origins"] = set(roots)
        # The initializer has already checked each read, including the actual
        # arguments of any helper forwarding a slice.
        self.iteration_places[identity] = {iterator for iterator, backing in self.iterations.items()
                                          if roots & backing}

    def bind_moving_view(self, node, roots):
        """mut rest: []T borrows all that the function ever sets it to, from its declaration to its last
        use (SPEC.md, "Read-only views and origins"). settle_moving found the views that are assigned later."""
        identity = node.attrs["binding"]
        # The block of the declaration, which later declarations of the same block join.
        self.moving_scopes[identity] = self.active, roots
        self.add_source(identity, node.children[0], roots)
        self.bind_origins(node, set(self.moving[identity]))
        shown = {root: tuple(places) for root, places in self.moving[identity].items() if places}
        if shown: self.view_places[identity] = shown
        else: self.view_places.pop(identity, None)

    def add_source(self, identity, value, roots):
        """Add what value borrows to the sources of a mut view: root -> the field places it is shown at, as
        in view_places, or None when a source shows it at any place."""
        shown, scope = self.places(value, roots), self.moving_scopes[identity][0]
        known = self.moving[identity] = self.moving.get(identity, {}).copy()
        for root in roots:
            places = shown.get(root)
            if root in known and known[root] is None or not places or not all(place[0] in scope for place in places): known[root] = None
            else: known[root] = known.get(root, frozenset()) | frozenset(places)

    def move_view(self, identity, right, roots):
        self.validate_view(roots, right)
        scope, first = self.moving_scopes[identity]
        if self.enforce:
            name = self.info[identity]["name"]
            if UNSAFE_BLOCK in roots - first:
                self.fail("E371", f"{name} cannot be set to a slice from c.slice_from: it borrows from its unsafe block", right,
                          "Copy the elements into owned storage inside the unsafe block.")
            inner = sorted(root for root in roots if root >= 0 and root not in scope)
            if inner:
                source = self.info[inner[0]]["name"]
                self.fail("E245", f"{name} cannot be set to a view of {source}, which ends before {name}", right,
                          f"Declare {source} before the block, or {name} inside it.", notes=self.loan_notes({inner[0]}, identity))
        self.add_source(identity, right, roots)
        if self.rebound_task_loans: self.rebound_task_loans -= {identity}
        if self.task_loans:
            # A task keeps the view it was given; the name now shows another part.
            self.rebound_task_loans |= {loan for loan in self.task_loans if loan.place and loan.place[0] == identity}

    def settle_moving(self, function):
        """What each mut view of the function is ever set to: read without checks until nothing is added,
        since one such view can be set to another one."""
        enforce, self.enforce, self.settling = self.enforce, False, True
        self.moving = {}
        known = None
        while known != self.moving:
            known = self.moving.copy()
            self.read_function(function)
        self.enforce, self.settling = enforce, False

    def bind_field(self, binding, roots):
        # A view, or a value with views, taken out of a record by a pattern borrows what the record did.
        identity = binding.attrs["binding"]
        if self.view_value(self.info[identity]["type"]): self.view_records.add(identity)
        elif self.info[identity]["type"].name not in ("slice", "ref"): return
        if not str(binding.value).startswith("_@"): self.validate_view(roots, binding)
        self.views[identity] = roots
        self.info[identity]["origins"] = set(roots)
        self.iteration_places[identity] = {iterator for iterator, backing in self.iterations.items() if roots & backing}

    def bind_mutable_alias(self, node):
        place = node.children[0]
        roots = self.expression(place)
        self.require_writable_redirect(place)
        self.check_write(roots, set(), set(), place)
        self.register_authority(node.attrs["binding"], place, roots)

    def register_authority(self, identity, place, roots):
        parent = self.place_identity(place)
        self.parents[identity] = parent if parent in self.iterations else None
        self.lend(identity, place)
        self.views[identity] = roots
        self.info[identity]["origins"] = set(roots)
        self.keep_owner(identity, place)
        self.iterations = {**self.iterations, identity: roots}
        self.iteration_places[identity] = {identity}
        if self.scopes:
            self.scopes[-1][2] = self.iterations

    def beside_view(self, node):
        """The values whose storage a view field taken out of them, or a part of it, does not borrow."""
        while node.kind == "slice" and node.children[0].attrs["resolved"].name == "slice": node = node.children[0]
        return self.holders(node) if node.kind == "member" and node.attrs["resolved"].name == "slice" else set()

    def holders(self, place):
        """The values that place lies in, also through aliases, where they do not borrow themselves.
        Their own storage is among the roots of the place but not among what its views borrow."""
        found, identity = set(), self.place_identity(place)
        while identity is not None and identity not in found:
            found.add(identity)
            identity = self.alias_owners.get(identity)
        return {identity for identity in found if identity not in self.views.get(identity, {identity})}

    def keep_owner(self, identity, place):
        """An alias points into the value it names, whatever that value borrows: the value is
        destroyed after the last use of the alias (effective_live)."""
        owner = self.place_identity(place)
        if owner is not None and owner != identity:
            self.info[identity]["origins"].add(owner)
            self.alias_owners[identity] = owner

    def bind_alias(self, node, roots):
        self.bind_origins(node, roots)
        self.keep_owner(node.attrs["binding"], node.children[0])
        self.forced_loans.update(roots)
        # The alias points into the value itself, which borrows other storage.
        place = self.place_identity(node.children[0])
        if place in self.view_records: self.forced_loans.add(place)

    @staticmethod
    def join_redirects(left, right):
        if left is None:
            return right
        if right is None:
            return left
        return {key: (roots | right[key][0], writable and right[key][1])
                for key, (roots, writable) in left.items()}

    @staticmethod
    def common_lenders(first, second):
        """A grant survives a join only if both incoming paths still have the same lender."""
        return {held: lender for held, lender in first.items() if second.get(held) == lender}

    def leave_scope(self, active):
        # A loop can create a new binding at the same declaration on its next
        # iteration. A descriptor into the prior instance stays expired.
        return {key: (roots if roots - {UNKNOWN} <= active else (roots & active) | {EXPIRED}, writable)
                for key, (roots, writable) in self.redirects.items()}

    def check_defers(self, start, live=(), undropped=None, *, captured=(), falls_through=False):
        # live: what the code reached after cleanup still uses. Each defer's
        # deferred_live includes itself and the calls still to run in LIFO order.
        # undropped: the values whose Cleanup runs after the defers of their scope.
        if not any(scope[3] for scope in self.scopes[start:]): return
        if undropped is None: undropped = (self.live & self.guards | self.pinned) - self.given
        saved = self.active, self.forced_loans, self.iterations, self.live, self.assigned, self.task_loans
        given, pinned = self.given.copy(), self.pinned
        self.assigned = None  # an exit leaves the statement before it stores
        for active, loans, _, deferred, task_loans in reversed(self.scopes[start:]):
            # Every task of a scope has ended before the defers of its block run.
            self.active, self.forced_loans, self.task_loans = active, loans, task_loans
            # Return captures the result before cleanup. Its backing must
            # survive every exiting scope, even after the last named read.
            if deferred and captured: self.forced_loans = loans | captured
            for node, self.iterations in reversed(deferred):
                # What an earlier deferred call of this exit took is destroyed by then.
                kept = ({*undropped, *self.undropped(node.attrs["deferred_live"])}) - (self.given - given)
                self.live = {*node.attrs["deferred_live"], *live, *kept}
                self.expression(node.children[0])
        if not falls_through: self.given, self.pinned = given, pinned  # taken on this exit only
        self.active, self.forced_loans, self.iterations, self.live, self.assigned, self.task_loans = saved

    def static_views(self):
        """The view values a literal may reach now; a loop repeats until its body adds none at the head."""
        return {identity for identity in self.view_records if STATIC in self.views.get(identity, ())}

    def loop(self, node):
        source = node.children[0]
        entry = self.redirects.copy()
        outer_loans, outer_iterations = self.forced_loans, self.iterations
        outer_loan_paths = self.loan_paths
        initial = ()
        if node.kind == "for":
            roots = self.expression(source)
            identity = node.attrs["binding"]
            initial = (identity,)
            self.forced_loans = outer_loans.copy()
            place = self.access_path(source)
            field_place = place is not None and place[2] and node.attrs.get("disjoint_fields")
            if node.attrs.get("borrow_alias") and not node.attrs.get("alias_mutable"):
                if field_place and roots == {place[1]}:
                    # A read-only element alias of one field keeps only that
                    # field path loaned; sibling fields stay writable.
                    self.bind_origins(node, roots)
                    self.path_views.add(identity)
                    self.loan_paths = {**self.loan_paths, place[1]: self.loan_paths.get(place[1], ()) + (place[2],)}
                else:
                    self.bind_alias(node, roots)
            elif node.attrs["mutable"]:
                self.require_writable_redirect(source)
                self.check_write(roots, set(), set(), source)
                self.lend(identity, source)
                self.views[identity] = roots
                self.info[identity]["origins"] = set(roots)
                self.iteration_places[identity] = self.iteration_permissions(source) | {identity}
                self.iterations = {**outer_iterations, identity: roots}
                # Through an outer element alias the path is relative to that
                # alias: pair.left beside pair.count, both inside one element.
                through_alias = place is not None and place[1] in outer_iterations and roots == self.views.get(place[1])
                if field_place and (roots == {place[1]} or through_alias):
                    self.iteration_paths[identity] = place[1:]
                parent = self.place_identity(source)
                self.parents[identity] = parent if parent in outer_iterations else None
            elif source.kind == "static_table" and roots == {STATIC} and (
                    (item := source.attrs["resolved"].elem).name == "slice" or self.view_value(item)):
                # The views in an element are of static bytes. The element itself is a copy, like any
                # loop variable: its arrays and fields live in this binding, not in the table.
                self.views[identity] = roots
                self.info[identity]["origins"] = set(roots)
                if item.name != "slice": self.view_records.add(identity)
            elif source.attrs["resolved"].name in {"slice", "buffer"}:
                if field_place and roots == {place[1]}:
                    self.loan_paths = {**self.loan_paths, place[1]: self.loan_paths.get(place[1], ()) + (place[2],)}
                else:
                    # A view of fields that a local or a call gives keeps those fields too.
                    shown = self.places(source, roots)
                    fields = {root: tuple(held[1] for held in shown[root]) for root in roots & shown.keys() if all(held[0] == root for held in shown[root])}
                    if fields: self.loan_paths = {**self.loan_paths, **{root: self.loan_paths.get(root, ()) + paths for root, paths in fields.items()}}
                    self.forced_loans.update(roots - fields.keys())
                    # What it walks was read from this record, which stays as it is (written_alone).
                    held = self.place_identity(source)
                    if held in self.view_records and roots - {STATIC}: self.forced_loans.add(held)
        head, given = entry, self.given.copy()
        while True:
            rebound = self.rebound_task_loans
            self.redirects, static, lent, locks = head.copy(), self.static_views(), self.lent_by.copy(), self.locks.copy()
            self.live = self.live_at(node)
            if node.kind == "while":
                outer_temporaries = self.kept_temporaries.copy()
                self.expression(source)
                self.kept_temporaries = outer_temporaries  # destroyed before the body
            jumps = {"break": None, "continue": None}
            if self.redirects and lent:
                jumps["break_lenders"] = jumps["continue_lenders"] = lent
            self.loop_exits.append((len(self.scopes), self.active, jumps, node))
            reaches_back = self.block(node.attrs["body"], initial, live_out=node.attrs["live_before"])
            self.loop_exits.pop()
            back = self.join_redirects(jumps["continue"], self.redirects if reaches_back else None)
            # The head is also reached from the entry, where a view that the body makes again may be out of date.
            self.rebound_task_loans = self.rebound_task_loans | rebound if reaches_back else rebound
            if "rebound_continue" in jumps:
                self.rebound_task_loans |= self.kept_rebound(jumps["rebound_continue"])
            next_head = self.join_redirects(entry, back)
            # Only fallthrough and continue reach the next step. Break jumps
            # contribute to the exit below once the loop head has settled.
            if "continue_lenders" in jumps:
                if not reaches_back:
                    self.lent_by = jumps["continue_lenders"]
                elif jumps["continue_lenders"] is not lent:
                    self.lent_by = self.common_lenders(jumps["continue_lenders"], self.lent_by)
            settled = all(self.lent_by.get(held) == places for held, places in lent.items())
            # Shifting a slice can keep its root but change the next iteration's indices.
            if (next_head == head and self.static_views() == static and settled and self.locks == locks
                    and self.rebound_task_loans == rebound):
                self.redirects = self.join_redirects(head, jumps["break"])
                if "break_lenders" in jumps and jumps["break_lenders"] is not lent:
                    self.lent_by = self.common_lenders(jumps["break_lenders"], self.lent_by)
                if "rebound_break" in jumps:
                    self.rebound_task_loans |= self.kept_rebound(jumps["rebound_break"])
                break
            head = next_head
        self.forced_loans, self.iterations = outer_loans, outer_iterations
        self.loan_paths = outer_loan_paths
        self.given = given  # what the body moved from outside it (E332: before a return) is still owned here

    def block(self, body, initial=(), *, live_out=()):
        outer_active, outer_loans, outer_iterations = self.active, self.forced_loans, self.iterations
        self.active = outer_active.union(initial)
        self.forced_loans = outer_loans.copy()
        deferred = []
        outer_task_loans = self.task_loans
        self.scopes.append([self.active, self.forced_loans, self.iterations, deferred, outer_task_loans])
        outer_live, outer_guards, outer_pinned, outer_temporaries = self.live, self.guards, self.pinned, self.kept_temporaries
        self.guards, self.pinned = self.guards.copy(), (self.pinned | self.live & self.guards) - self.given
        outer_given, self.given, given = self.given, set(), set()
        falls_through = True
        for node in body:
            # A value moved on one path through a statement is moved on every path that goes on (E332).
            if self.ir_drops:  # these sets hold only values with a Cleanup
                given |= self.given
                self.pinned = self.pinned - given
                self.given, self.kept_temporaries = set(), outer_temporaries.copy()
            self.live, self.statement = self.live_at(node), node
            if node.kind == "bind" and node.attrs.get("alias_mutable"):
                self.bind_mutable_alias(node)
                self.active.add(node.attrs["binding"])
            elif node.kind == "bind":
                roots = self.expression(node.children[0])
                ty = node.attrs["resolved"]
                if (ty.elem is None and ty.name in self.scalar_names and not node.attrs.get("borrow_alias")
                        and "dyn_trait" not in node.attrs and not node.children[0].attrs.get("task_holds")):
                    self.active.add(node.attrs["binding"])
                    continue
                if self.ir_drops and not node.attrs.get("borrow_alias") and self.drops_view(ty): self.guards.add(node.attrs["binding"])
                if node.attrs.get("borrow_alias"):
                    self.bind_alias(node, roots)
                elif node.attrs["mutable"] and node.attrs["resolved"].name == "slice":
                    self.bind_moving_view(node, roots)
                elif node.attrs["resolved"].name == "slice" or borrowed_type(node.attrs["resolved"]) or "dyn_trait" in node.attrs:
                    self.bind_origins(node, roots)
                    lent = self.ref_place(node.children[0])
                    if lent: self.ref_places[node.attrs["binding"]] = lent
                    else: self.ref_places.pop(node.attrs["binding"], None)
                    shown = {} if node.attrs.get("mut_result") or "dyn_trait" in node.attrs else self.places(node.children[0], roots)
                    if shown: self.view_places[node.attrs["binding"]] = shown
                    else: self.view_places.pop(node.attrs["binding"], None)
                    if node.attrs.get("dyn_mut"):
                        # The maker has checked the initial exclusive lend. Keep it
                        # live until the last use, including deferred method calls.
                        self.locks[node.attrs["binding"]] = roots
                        source = node.children[0]
                        if source.kind == "call":
                            for lender in source.children[1:]:
                                if lender.attrs.get("dyn_forwarded"):
                                    parent = self.place_identity(lender)
                                    if parent is None:
                                        self.fail("E171", "An exclusive trait result needs a stable lender", lender)
                                    self.dyn_lenders[node.attrs["binding"]] = self.dyn_lenders.get(parent, set()) | {parent}
                    # A mut result pins its argument as a view record with a mut view field does.
                    if node.attrs.get("mut_result"):
                        self.view_records.add(node.attrs["binding"])
                        self.mut_results.add(node.attrs["binding"])
                        taken = self.taken_places(node.attrs["binding"], node.children[0])
                        if taken: self.taken[node.attrs["binding"]] = taken
                        else: self.taken.pop(node.attrs["binding"], None)
                elif self.view_value(node.attrs["resolved"]) or self.view_result(node.attrs["resolved"]):
                    self.bind_origins(node, roots)
                    self.lend(node.attrs["binding"], node.children[0])
                    taken = self.taken_places(node.attrs["binding"], node.children[0])
                    if taken: self.taken[node.attrs["binding"]] = taken
                    else: self.taken.pop(node.attrs["binding"], None)
                    self.writes[node.attrs["binding"]] = self.written(node.children[0], roots)
                    if node.children[0].attrs.get("exclusive_slot"):
                        self.locks[node.attrs["binding"]] = self.writes[node.attrs["binding"]]
                    if not fallible_view(node.attrs["resolved"]): self.view_records.add(node.attrs["binding"])
                elif node.attrs["resolved"].name == "Allocator" and node.children[0].kind == "call":
                    # allocator_of: the owner stays where it is, and alive, while its allocator is used.
                    self.allocator_owners[node.attrs["binding"]] = roots
                    self.info[node.attrs["binding"]]["origins"] = {root for root in roots if root >= 0}
                    self.keep_owner(node.attrs["binding"], node.children[0].children[1].children[0])
                elif node.attrs["resolved"].name == "Arena" and roots:
                    # Retain backing storage without treating Arena operations
                    # as reads/writes through an ordinary byte-view descriptor.
                    self.info[node.attrs["binding"]]["origins"] = set(roots)
                if node.children[0].attrs.get("task_holds"):
                    # What the task reads lives until its handle is joined.
                    self.info[node.attrs["binding"]]["origins"] = set(node.children[0].attrs["task_holds"])
                self.active.add(node.attrs["binding"])
            elif node.kind == "destructure":
                roots = self.expression(node.children[0])
                for binding in node.attrs["bindings"]:
                    self.bind_field(binding, roots)
                    if self.ir_drops and self.drops_view(binding.attrs["resolved"]): self.guards.add(binding.attrs["binding"])
                    self.active.add(binding.attrs["binding"])
            elif node.kind == "assign":
                left, right = node.children
                identity = left.attrs.get("binding")
                if left.kind == "name" and identity in self.redirects:
                    roots = self.expression(right)
                    if STATIC in roots:
                        if self.enforce:
                            self.fail("E171", "A mut []u8 cannot refer to the bytes of a str: they are read-only", right)
                        roots = roots - {STATIC} | {TEMPORARY}
                    self.validate_view(roots, right)
                    self.redirects[identity] = (roots, self.writable_backing(right))
                    if self.task_loans:
                        # The task kept the old element, even if the new slice shares its root.
                        self.rebound_task_loans |= {loan for loan in self.task_loans
                                                    if loan.place and loan.place[0] == identity}
                    # What was taken from it before is another name for the old storage.
                    self.lent_by = {held: lender for held, lender in self.lent_by.items() if all(place[0] != identity for place in lender[0].values())}
                    if self.redirects[identity][1] and any(roots & backing for backing in self.iterations.values()):
                        self.locks[identity] = self.locks.get(identity, set()) | roots
                    self.info[identity]["origins"].update(roots)
                elif left.kind == "name" and identity in self.moving:
                    self.move_view(identity, right, self.expression(right))
                else:
                    roots = self.expression(left)
                    if identity in self.view_records and identity in self.lent_by and self.lent_by[identity][0] != self.lending_places(right): del self.lent_by[identity]
                    self.require_writable_redirect(left)
                    # A field that holds views is written where the record is, not where its views point.
                    viewed = left.kind == "member" and self.view_value(left.attrs["resolved"])
                    owner = self.place_identity(left) if viewed else identity
                    self.calling = node
                    self.check_write({owner} if (viewed or left.kind == "name") and owner in self.view_records else roots, set(), set(), left)
                    self.calling = None
                    if self.through_element(left): self.assigned = roots, self.node_path(left)
                    self.rebinding = viewed
                    found = self.expression(right)
                    self.assigned, self.rebinding = None, False
                    if viewed and right.kind == "member" and self.view_value(right.attrs["resolved"]): found = found - self.holders(right)  # a copy
                    if self.enforce and (viewed or left.kind == "name" and self.view_value(left.attrs["resolved"])) and not found <= roots - self.holders(left) | {STATIC}:
                        new_roots = found - (roots - self.holders(left) | {STATIC})
                        notes = (self.loan_notes(new_roots, owner) if owner is not None
                                 else self.storage_notes(new_roots))
                        self.fail("E245", f"{left.value} cannot be rebound to borrow from other storage", right,
                                  "Bind a new view within the lifetime of the new storage.", notes=notes)
                    if left.kind == "name" and identity in self.view_records: self.replace(identity)
                    if owner in self.writes and self.view_value(left.attrs["resolved"]):
                        if left.kind == "name": self.writes[owner] = self.writes[owner] | self.written(right, found)
                        elif self.mut_view_record(self.info[owner]["type"]): self.check_fields(found, self.writes[owner], right)
                    if self.enforce and viewed and any(root >= 0 and self.lent_mutably(root) for root in found):
                        # One id stands for the storage of a mut parameter and for what its views
                        # borrow, so the value may be a view of the parameter itself.
                        self.fail("E245", f"{left.value} is reached through a mut parameter and can be rebound only to static bytes", right,
                                  "Change the record in place, or build a new one and return it.")
                    if STATIC in found and (viewed or left.kind == "name") and owner in self.view_records and STATIC not in roots:
                        self.views[owner] = self.views[owner] | {STATIC}
            elif node.kind == "return":
                roots = self.expression(node.children[0]) if node.children else set()
                result = self.function.attrs["return"]
                if result.elem is None and result.name in self.scalar_names:
                    self.check_defers(0)
                    falls_through = False
                    break
                if (self.view_record(result) or self.view_result(result) and self.view_record(result.elem)) and self.enforce and any(
                        root < 0 or not self.returned_parameter(root, self.info[root]) for root in roots - {STATIC}):
                    if self.points_into(result):
                        hint = ("Borrow caller storage through a ref parameter, or return an owned value "
                                "and construct the borrowing record in the caller.")
                    else:
                        hint = ("Borrow from read-only parameters or static storage. "
                                "A record with mut view fields may also borrow mut []T parameters.")
                    notes = self.storage_notes({root for root in roots if root >= 0 and not self.returned_parameter(root, self.info[root])})
                    if TEMPORARY in roots: notes += self.temporary_ref_notes(node)
                    self.fail("E713", "A returned record contains a view that cannot leave this function", node, hint, notes=notes)
                returns_view = result.name == "slice" or borrowed_type(result) or self.view_result(result) or self.view_value(result)
                if returns_view:
                    if roots or result.name != "error": self.validate_view(roots, node, returned=True)
                    self.returned.update(roots)
                self.check_defers(0, captured=roots if returns_view else ())
                falls_through = False
                break
            elif node.kind == "if":
                self.expression(node.children[0])
                before, given_before = self.redirects.copy(), self.given.copy()
                rebound_before = self.rebound_task_loans
                lenders_before = self.lent_by.copy() if self.redirects and self.lent_by else None
                test = node.children[0]
                failed = {test.children[0].attrs.get("binding")} if test.kind == "enum_is" and test.attrs["tag"] == "error" else set()
                # In the branch of a failed result there is no value to destroy, at any depth.
                guards, pinned = self.guards, self.pinned
                self.guards, self.pinned = guards - failed, pinned - failed
                yes = self.redirects if self.block(node.attrs["body"], live_out=node.attrs["live_after"]) else None
                self.guards, self.pinned = guards, pinned
                self.redirects, given_then, self.given = before, self.given, given_before
                rebound_yes, self.rebound_task_loans = self.rebound_task_loans, rebound_before
                if lenders_before is not None:
                    lenders_yes, self.lent_by = self.lent_by, lenders_before
                # An absent else has no bindings to end. Preserve scope
                # exit for redirects and task loans that can expire there.
                if node.attrs["else"] or self.redirects or self.rebound_task_loans:
                    no = self.redirects if self.block(node.attrs["else"], live_out=node.attrs["live_after"]) else None
                else:
                    no = self.redirects
                if no is None: self.rebound_task_loans = rebound_yes
                elif yes is not None: self.rebound_task_loans |= rebound_yes
                if lenders_before is not None and yes is not None:
                    self.lent_by = lenders_yes if no is None else self.common_lenders(lenders_yes, self.lent_by)
                # A branch that leaves keeps what it moved to itself: the other path still destroys it.
                if no is None: self.given = given_before
                if yes is not None: self.given = self.given | given_then
                joined = self.join_redirects(yes, no)
                if joined is None:
                    falls_through = False
                    break
                self.redirects = joined
            elif node.kind in {"for", "while"}:
                self.loop(node)
            elif node.kind in {"with", "unsafe"}:
                if node.kind == "with": self.expression(node.children[0])
                if not self.block(node.attrs["body"], live_out=node.attrs["live_after"]):
                    falls_through = False
                    break
            elif node.kind == "defer":
                deferred.append((node, self.iterations))
            elif node.kind in {"break", "continue"}:
                scope, active, jumps, loop = next(frame for frame in reversed(self.loop_exits)
                                                  if node.value in {None, frame[3].attrs.get("label")})
                self.check_defers(scope, loop.attrs["live_after" if node.kind == "break" else "live_before"])
                jumps[node.kind] = self.join_redirects(jumps[node.kind], self.leave_scope(active))
                if "break_lenders" in jumps:
                    key = node.kind + "_lenders"
                    jumps[key] = self.common_lenders(jumps[key], self.lent_by)
                if self.rebound_task_loans:
                    key = "rebound_" + node.kind
                    jumps[key] = jumps.get(key, frozenset()) | self.rebound_task_loans
                falls_through = False
                break
            else:
                for child in node.children:
                    self.expression(child)
        if falls_through and deferred:
            # A view's final deferred use can end its loan, while owners
            # retained by that use are still awaiting destruction.
            retained = self.pinned | self.undropped(body[-1].attrs["live_after"])
            self.check_defers(len(self.scopes) - 1, live_out, retained, falls_through=True)
        self.live, self.guards, self.pinned, self.kept_temporaries = outer_live, outer_guards, outer_pinned, outer_temporaries
        self.given = outer_given | given | self.given
        self.scopes.pop()
        self.redirects = self.leave_scope(outer_active)
        self.active, self.forced_loans, self.iterations = outer_active, outer_loans, outer_iterations
        self.task_loans = outer_task_loans
        if self.rebound_task_loans: self.rebound_task_loans = self.kept_rebound(self.rebound_task_loans)
        return falls_through

    def analyze_function(self, function):
        self.moving, self.moving_scopes = {}, {}  # a mut view -> what it is set to (add_source); the block it is declared in
        if function.value in self.ir.moving_views: self.settle_moving(function)
        return self.read_function(function)

    def read_function(self, function):
        self.function = function
        self.readonly_parameters = {p.attrs['binding'] for p in function.attrs['params'] if p.attrs.get('readonly')}
        self.views = {}
        self.live, self.guards, self.pinned, self.given, self.kept_temporaries = set(), set(), set(), set(), set()
        self.view_records = set()
        self.mut_results = set()
        self.alias_owners = {}
        self.allocator_owners = {}  # allocator_of locals, with the storage of their owner
        self.returned = set()
        self.forced_loans = set()
        self.active = set()
        self.redirects = {}
        self.iterations = {}
        self.iteration_places = {}
        self.iteration_paths = {}
        self.access_paths = {}
        self.place_nodes = {}
        self.loan_paths = {}
        self.partial = {}
        self.held_partial = {}
        self.path_views = set()
        self.parents = {}
        self.locks = {}
        self.dyn_lenders = {}
        self.lent_by = {}  # a binding -> (lending_places, apart)
        self.taken = {}  # a view record or mut result -> the places that hold all it reaches (taken_places)
        self.ref_places = {}  # a local ref -> the field place it was made from
        self.view_places = {}  # a local slice or ref -> its places (places)
        self.result_places = {}  # a call that returns a view -> its places
        self.keeps_view = None  # in a call: whether the value being read ends up in the view it gets
        # Bindings that an assignment sets again; walked only when a view record is made (rebound_bindings).
        self.rebound, self.rebound_roots = None, function.children
        self.field_writes, self.writes = {}, {}  # a record literal -> {mut field: roots}, a binding -> all of them
        self.scopes = []
        self.loop_exits = []
        self.assigned = None
        self.task_loans = ()
        self.rebound_task_loans = frozenset()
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
        for root in self.returned - {UNKNOWN}:
            info = self.info.get(root)
            if info and self.returned_parameter(root, info):
                result.add(info["parameter"])
            else:
                result.add(STATIC if root == STATIC else -1)
        return result

    def read_once(self, name):
        """The summary of a function, and whether it also passed every check. An error found here is
        not reported: run checks the function again in its fixed order, so the first error stays the
        same. Such a function is read for its summary alone, now and in any later round."""
        function = self.ir.functions[name]
        outer = self.settled, self.waiting, self.calling, self.rebinding, self.statement, self.rewritten
        self.enforce = True
        try:
            return self.analyze_function(function), True
        except Fault:
            self.settled, self.waiting, self.calling, self.rebinding, self.statement, self.rewritten = outer
            self.refused.add(name)
        finally:
            self.enforce = False
        return self.analyze_function(function), False

    def summary_callees(self, function):
        """Functions whose return origins this summary can depend on.

        Edge order is immaterial: scc_order uses declaration order. Calls
        and field literals need expression_children to select runtime
        operands. Every other node already has them in children.
        """
        found = set()
        pending = list(function.children)
        pop, extend = pending.pop, pending.extend
        while pending:
            node = pop()
            attrs, children = node.attrs, node.children
            if node.kind == "call":
                name = children[0].value
                if "indirect" not in attrs and name in self.summaries:
                    found.add(name)
                children = expression_children(node)
            elif "fields" in attrs:
                children = expression_children(node)
            if children: extend(children)
            if "body" in attrs: extend(attrs["body"])
            if "else" in attrs: extend(attrs["else"])
        return found

    def run(self):
        """Summaries first, then every check. A summary starts as nothing known and only grows. The
        functions of a recursive group are read together against the summaries of the round before,
        callees before callers, so the order of declarations cannot change a result.

        One reading gives both the summary and the checks where the summaries it used are the final
        ones (read_once). A later round reads only the functions that call one whose summary grew."""
        captured = getattr(self.ir, "_summary_callees", {})
        callees = {name: captured[name] & self.summaries.keys() if name in captured
                   else self.summary_callees(self.ir.functions[name]) for name in self.summaries}
        iterations = 0
        checked = set()  # functions that passed every check against final summaries
        for group in scc_order(self.summaries, callees):
            if group[0] in self.ir.imported: continue
            waiting = group
            while waiting:
                found = {}
                for name in waiting:
                    # While a callee has no known return, its result is UNKNOWN: too early to check.
                    ready = name not in self.refused and all(self.summaries[callee] for callee in callees[name])
                    found[name], passed = self.read_once(name) if ready else (self.analyze_function(self.ir.functions[name]), False)
                    (checked.add if passed else checked.discard)(name)
                iterations += len(waiting)
                grown = {name for name in waiting if not found[name] <= self.summaries[name]}
                for name in waiting: self.summaries[name] |= found[name]
                waiting = [name for name in group if callees[name] & grown]
        self.enforce = True
        # An escaping local appears as a temporary in the caller's summary.
        # Diagnose its return before a caller reports a secondary E171.
        for name, roots in self.summaries.items():
            if TEMPORARY in roots and name not in self.ir.imported and name not in checked:
                self.analyze_function(self.ir.functions[name])
        for name, function in self.ir.functions.items():
            if (name not in self.summaries and self._analysis_reuse is not None
                    and self._analysis_reuse.skip_origins(function, self.ir)):
                continue
            if name not in self.ir.imported and name not in checked: self.analyze_function(function)
            if name in self.summaries:
                function.attrs["return_origins"] = sorted(self.summaries[name])
        if self.token_pairs.active: self.token_pairs.settle(self)
        self.ir.analysis_stats["origin_summary_iterations"] = iterations
        self.ir.analysis_stats["view_returning_functions"] = len(self.summaries)


def analyze_origins(ir, *, _analysis_reuse=None):
    Origins(ir, _analysis_reuse=_analysis_reuse).run()


class Brands:
    """Static brands for Id values (rules H1 to H7 of docs/design/handles-design.md).

    A brand is the slab place that minted an id. Brands of locals are a
    flow-insensitive union, parameters start symbolic and are bound to a slab
    parameter by their first use, and a place is named only by a parameter or
    an owning local and its fields. Every accepted slab[id] is marked
    proof="slab-brand"; anything the pass cannot name is rejected.
    """

    def __init__(self, ir):
        self.ir = ir
        self.info = ir.binding_info
        self.requirements = {name: {} for name in ir.functions}
        self.results = {name: set() for name in ir.functions}
        self.clears = {name: set() for name in ir.functions}
        for name, known in ir.imported.items():
            self.requirements[name], self.results[name], self.clears[name] = dict(known.slabs), set(known.ids), set(known.clears)
        self.enforce = False
        self._has_id = {}
        self._has_slab = {}

    def fail(self, code, message, node):
        raise Fault(code, message, node.token)

    def required(self):
        """Check the union of has_id and has_slab in one walk of the reachable declarations.
        Both stop at a buffer. Only a binding itself can require the extra H5 check
        for stray ids under ordinary buffers, never a field reached through a record.
        """
        records = self.ir.records
        pending, seen = [], set()

        def visit(ty, binding=False):
            while ty is not None:
                if ty.size == "id": return True
                if ty.name == "buffer":
                    return ty.size == "slab" or (binding and self.stray_ids(ty))
                if ty.elem is None:
                    if ty.name in records and ty.name not in seen:
                        seen.add(ty.name)
                        pending.append(ty.name)
                    break
                ty = ty.elem
            return False

        for ty in {info["type"] for info in self.info.values()}:
            if visit(ty, binding=True): return True
        while pending:
            for field in records[pending.pop()].children:
                # Large enums of unit variants have no payload to inspect.
                held = field.attrs.get("type")
                if held is not VOID and visit(held): return True
        return False

    def has_id(self, ty):
        if ty is None: return False
        if ty.size == "id": return True
        if ty.name == "buffer": return False
        if ty.elem is not None: return self.has_id(ty.elem)
        return self.reaches(ty, self._has_id, lambda held: held.size == "id", lambda held: held.name == "buffer")

    def has_slab(self, ty):
        if ty is None or ty.size == "id": return False
        if ty.name == "buffer": return ty.size == "slab"
        if ty.elem is not None: return self.has_slab(ty.elem)
        return self.reaches(ty, self._has_slab, lambda held: held.name == "buffer" and held.size == "slab",
                            lambda held: held.size == "id" or held.name == "buffer")

    def reaches(self, root, known, wanted, closed):
        """Whether a field of the record or enum root, at any depth, has a wanted type; a
        closed type is not entered. Its own stack: declarations nest deeper than the host's calls."""
        if root.name not in self.ir.records: return False
        if root.name in known: return known[root.name]
        parents, pending = {root.name: None}, [root.name]
        while pending:
            name = pending.pop()
            found = known.get(name)
            if found is None:
                for field in self.ir.records[name].children:
                    held = field.attrs.get("type")
                    while held is not None and not wanted(held) and not closed(held) and held.elem is not None: held = held.elem
                    if held is None: continue
                    if wanted(held): found = True
                    elif not closed(held) and held.name in self.ir.records and held.name not in parents:
                        parents[held.name] = name
                        pending.append(held.name)
            if found:
                while name is not None: known[name], name = True, parents[name]
                return True
        known.update(dict.fromkeys(parents, False))
        return False

    def stray_ids(self, ty):
        # H5: ids live in locals, parameters, results and their own slab only.
        if ty is None or ty.size == "id": return False
        if ty.name == "buffer": return ty.size != "slab" and (self.has_id(ty.elem) or self.stray_ids(ty.elem))
        if ty.elem is not None: return self.stray_ids(ty.elem)
        return False

    def place(self, node):
        while node.kind == "deref" or (node.kind == "prefix" and node.value in {"mut", "ref"}):
            node = node.children[0]
        if node.kind == "name":
            identity = node.attrs.get("binding")
            if identity is None or identity in self.aliases: return None
            return (identity, ())
        if node.kind == "member":
            base = self.place(node.children[0])
            return None if base is None else (base[0], base[1] + (node.value,))
        return None

    @staticmethod
    def overlaps(left, right):
        if left[0] != right[0]: return False
        size = min(len(left[1]), len(right[1]))
        return left[1][:size] == right[1][:size]

    def demand(self, brand, place, code, node, strict=False):
        """Require every id in a value to be branded with one slab place."""
        if place is None:
            if self.enforce: self.fail(code, "The slab must be named by a parameter or an owning local so its ids can be checked", node)
            return False
        if self.enforce and any(self.overlaps(place, killed) for killed in self.statement_kills):
            self.fail("E242", "Id used after its slab was cleared, moved or destroyed", node)
        root = self.info[place[0]]
        for item in brand:
            if item == ("place",) + place: continue
            if item[0] == "param" and root["kind"] == "parameter" and item[1] not in self.requirements[self.name]:
                self.requirements[self.name][item[1]] = (root["parameter"], place[1])
                self.changed = True
                continue
            if self.enforce:
                self.fail(code, "Id does not belong to this slab" if code == "E240" else "Stored value links outside its own slab", node)
            return False
        if not brand and strict:
            # A stored value may hold no id at all; an index always has one.
            if self.enforce: self.fail(code, "The slab of this id is unknown", node)
            return False
        return True

    def kill(self, place, node):
        """H4: clearing, moving or destroying a slab ends its brand."""
        if place is None:
            if self.enforce: self.fail("E242", "A slab can be cleared or moved only through a parameter or an owning local", node)
            return
        if self.deferring and self.enforce:
            self.fail("E242", "A slab cannot be cleared or moved in a defer: ids would outlive it unchecked", node)
        root = self.info[place[0]]
        if root["kind"] == "parameter":
            entry = (root["parameter"], place[1])
            if entry not in self.clears[self.name]:
                self.clears[self.name].add(entry)
                self.changed = True
        self.statement_kills.append(place)
        for identity, brand in self.brands.items():
            for item in brand:
                if (item[0] == "place" and self.overlaps(item[1:], place)) or (item[0] == "param" and root["kind"] == "parameter"):
                    self.stale.add(identity)

    def add(self, identity, brand):
        current = self.brands.setdefault(identity, set())
        if not brand <= current:
            current |= brand
            self.local_changed = True

    def expression(self, node):
        kind = node.kind
        ty = node.attrs.get("resolved")
        if kind == "name":
            identity = node.attrs.get("binding")
            if not self.has_id(ty): return set()
            if identity is None: return {("unknown",)}
            if self.enforce and identity in self.stale:
                self.fail("E242", "Id used after its slab was cleared, moved or destroyed", node)
            return set(self.brands.get(identity, (("unknown",),)))
        if kind == "index" and is_slab(node.children[0].attrs["resolved"]):
            base, index = node.children
            self.expression(base)
            place = self.place(base)
            if index.kind == "cast" and index.attrs.get("id_index"): index = index.children[0]
            if self.demand(self.expression(index), place, "E240", node, strict=True) and self.enforce:
                node.attrs["proof"] = "slab-brand"
            return {("place",) + place} if place is not None else set()
        if kind == "prefix" and node.value == "move":
            brand = self.expression(node.children[0])
            if self.has_slab(node.children[0].attrs.get("resolved")):
                self.kill(self.place(node.children[0]), node)
            return brand
        if kind == "call":
            return self.call(node)
        if kind in {"member", "index", "slice", "enum_borrow", "deref"}:
            brand = self.expression(node.children[0])
            for child in node.children[1:]:
                self.expression(child)
            return brand if self.has_id(ty) else set()
        brand = set()
        for child in expression_children(node):
            brand |= self.expression(child)
        return brand if self.has_id(ty) else set()

    def call(self, node):
        name, arguments = self.ir.call_parts(node)
        ty = node.attrs.get("resolved")
        type_index = 0 if name == "native_allocator" else TYPE_OPERAND_POSITIONS.get(name)
        values = [set() if index == type_index else self.expression(argument) for index, argument in enumerate(arguments)]
        function = self.ir.functions.get(name)
        if function is None:
            if name == "slab_push":
                place = self.place(arguments[0])
                if self.has_id(arguments[1].attrs.get("resolved")):
                    self.demand(values[1], place, "E241", node)
                elif place is None and self.enforce:
                    self.fail("E240", "The slab must be named by a parameter or an owning local so its ids can be checked", node)
                return {("place",) + place} if place is not None else set()
            if name == "slab_clear":
                self.kill(self.place(arguments[0]), node)
                return set()
            if name in self.ir.foreign_functions and self.enforce and (self.has_id(ty) or any(
                    self.has_id(a.attrs.get("resolved")) for a in arguments)):
                self.fail("E243", "Ids cannot cross a foreign call", node)
            if name in self.ir.foreign_functions: return set()
            return set().union(*values) if self.has_id(ty) else set()
        places = [self.place(argument) for argument in arguments]

        def actual(entry):
            index, path = entry
            return None if places[index] is None else (places[index][0], places[index][1] + path)
        for index, entry in sorted(self.requirements[name].items()):
            self.demand(values[index], actual(entry), "E240", arguments[index])
        for entry in sorted(self.clears[name]):
            self.kill(actual(entry), node)
        brand = set()
        for item in self.results[name]:
            if item[0] == "id": brand |= values[item[1]]
            else:
                place = actual(item[1:])
                if place is not None: brand.add(("place",) + place)
                elif self.enforce: self.fail("E240", "The slab must be named by a parameter or an owning local so its ids can be checked", node)
        return brand if self.has_id(ty) else set()

    def store(self, left, brand, node):
        target = left
        while target.kind in {"member", "index", "enum_borrow", "deref"}:
            if target.kind == "index" and is_slab(target.children[0].attrs["resolved"]):
                self.demand(brand, self.place(target.children[0]), "E241", node)
                return
            target = target.children[0]
        identity = target.attrs.get("binding") if target.kind == "name" else None
        if identity is None or identity in self.aliases or self.info[identity]["kind"] == "parameter":
            if self.enforce: self.fail("E243", "Ids cannot be stored here; use Pool handles for long-lived links", node)
            return
        self.add(identity, brand)

    def declare(self, identity, ty, brand):
        if self.enforce and self.stray_ids(ty):
            self.fail("E243", "Ids cannot be stored here; use Pool handles for long-lived links", self.function)
        if self.has_id(ty): self.add(identity, brand)
        self.stale.discard(identity)
        if any(item[0] == "place" and self.overlaps(item[1:], killed) for item in brand for killed in self.statement_kills):
            self.stale.add(identity)

    def block(self, body, scoped=True):
        owned = []
        for node in body:
            self.statement_kills = []
            kind = node.kind
            if kind == "bind":
                ty = node.attrs["resolved"]
                identity = node.attrs["binding"]
                if node.attrs.get("alias_mutable") or node.attrs.get("borrow_alias") or borrowed_type(ty) or ty.name == "slice":
                    self.aliases.add(identity)
                self.declare(identity, ty, self.expression(node.children[0]))
                if self.has_slab(ty) and identity not in self.aliases: owned.append(identity)
            elif kind == "destructure":
                brand = self.expression(node.children[0])
                for binding in node.attrs["bindings"]:
                    self.declare(binding.attrs["binding"], binding.attrs.get("resolved") or self.info[binding.attrs["binding"]]["type"], brand)
            elif kind == "assign":
                left, right = node.children
                brand = self.expression(right)
                self.expression(left)
                if self.has_slab(left.attrs.get("resolved")): self.kill(self.place(left), node)
                if self.has_id(right.attrs.get("resolved")): self.store(left, brand, node)
            elif kind == "return":
                brand = self.expression(node.children[0]) if node.children else set()
                for item in brand:
                    if item[0] == "unknown":
                        if self.enforce: self.fail("E240", "The slab of this id is unknown", node)
                        continue
                    if item[0] == "param": entry = ("id", item[1])
                    elif self.info[item[1]]["kind"] == "parameter":
                        entry = ("slab", self.info[item[1]]["parameter"], item[2])
                        if self.enforce and any(self.overlaps(item[1:], killed) for killed in self.statement_kills):
                            self.fail("E242", "Id used after its slab was cleared, moved or destroyed", node)
                    else:
                        if self.enforce: self.fail("E242", "Returned id outlives its slab", node)
                        continue
                    if entry not in self.results[self.name]:
                        self.results[self.name].add(entry)
                        self.changed = True
            elif kind == "if":
                self.expression(node.children[0])
                self.block(node.attrs["body"])
                self.block(node.attrs["else"])
            elif kind in {"for", "while"}:
                # The body runs twice so a clear late in one iteration reaches
                # the uses early in the next.
                for _ in range(2):
                    brand = self.expression(node.children[0])
                    if kind == "for":
                        identity = node.attrs["binding"]
                        self.aliases.add(identity)
                        self.declare(identity, self.info[identity]["type"], brand)
                    self.block(node.attrs["body"])
            elif kind in {"with", "unsafe"}:
                if kind == "with": self.expression(node.children[0])
                self.block(node.attrs["body"])
            elif kind == "defer":
                self.deferring += 1
                for child in node.children:
                    self.expression(child)
                self.block(node.attrs.get("body", ()), scoped=False)
                self.deferring -= 1
            else:
                for child in node.children:
                    self.expression(child)
                for key in ("body", "else"):
                    if key in node.attrs: self.block(node.attrs[key])
        if scoped:
            # Leaving the scope destroys its slabs (H4).
            self.statement_kills = []
            deferring, self.deferring = self.deferring, 0
            for identity in owned:
                self.kill((identity, ()), body[-1])
            self.deferring = deferring

    def analyze(self, name, function):
        self.name, self.function = name, function
        self.aliases = set()
        self.brands = {}
        for index, parameter in enumerate(function.attrs["params"]):
            identity = parameter.attrs["binding"]
            ty = parameter.attrs["type"]
            if self.enforce and self.stray_ids(ty):
                self.fail("E243", "Ids cannot be stored here; use Pool handles for long-lived links", parameter)
            if self.has_id(ty):
                entry = self.requirements[name].get(index)
                slab = entry and function.attrs["params"][entry[0]].attrs["binding"]
                self.brands[identity] = {("place", slab, entry[1])} if entry else {("param", index)}
        # Brands reach their fixed point first; only the final walk, over
        # complete brands, reports errors and marks proofs.
        enforce, self.enforce = self.enforce, False
        while True:
            self.local_changed = False
            self.stale = set()
            self.deferring = 0
            self.statement_kills = []
            self.block(function.children, scoped=False)
            if not self.local_changed:
                if self.enforce == enforce: break
                self.enforce = enforce

    def run(self):
        functions = {name: function for name, function in self.ir.functions.items() if name not in self.ir.imported}
        while True:
            self.changed = False
            for name, function in functions.items():
                self.analyze(name, function)
            if not self.changed: break
        self.enforce = True
        for name, function in functions.items():
            self.analyze(name, function)
        if self.changed:
            raise AssertionError("brand summaries changed while enforcing")


def analyze_brands(ir):
    """Check Id brands and mark every proven slab[id]; a no-op without slabs or ids. Returns the Brands."""
    brands = Brands(ir)
    if brands.required():
        brands.run()
    return brands
