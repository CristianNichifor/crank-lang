"""Conservative affine ownership analysis for process-allocator-owned buffers.

No partial moves: a move consumes a complete local/parameter binding. Loops may
borrow owners but may not transfer an owner declared outside the loop. Branches
join with 'possibly moved'; later use requires a definitely live binding.
"""
from crank_lang.frontend.error_handlers import diverges
from crank_lang.frontend.frontend import Diagnostic, Node, Ty, Fault, BUFFER_MUTATION_INTRINSICS, BYTE_BUILDER_MUTATION_INTRINSICS, expression_children, is_host

def owns(ty, records):
    if ty.name in {"ref", "slice"} or ty.size == "id": return False  # An Id names its element type without holding one.
    if ty.name in {"buffer", "ByteBuilder", "Arena", "NativeAllocator"}: return True
    if ty.elem: return owns(ty.elem,records)
    if ty.name not in records: return False
    # Its own stack: declaration chains nest deeper than the host's calls.
    seen, pending = {ty.name}, [ty.name]
    while pending:
        record = records[pending.pop()]
        if record.attrs.get("drop"): return True
        for field in record.children:
            held = field.attrs["type"]
            while held.elem and held.name not in {"ref", "slice", "buffer"} and held.size != "id": held = held.elem
            if held.name in {"ref", "slice"} or held.size == "id": continue
            if held.name in {"buffer", "ByteBuilder", "Arena", "NativeAllocator"}: return True
            if held.name in records and held.name not in seen:
                seen.add(held.name)
                pending.append(held.name)
    return False

def affine(ty, records):
    """Owners, host tokens and inline atomic cells. Copying a cell would bypass its atomic operations."""
    if ty.name in {"ref", "slice"} or ty.size == "id": return False
    if owns(ty, records): return True
    if ty.elem: return affine(ty.elem, records)
    declaration = records.get(ty.name)
    if declaration is None: return False
    if (declaration.attrs.get("capability") or declaration.attrs.get("base_atomic")) and any(
            f.attrs.get("private") for f in declaration.children): return True
    if declaration.attrs.get("intrinsic"): return bool(declaration.children)  # IO holds two streams
    return declaration.kind in {"type", "enum"} and any(affine(f.attrs["type"], records) for f in declaration.children)

def cleanup_trait(checker, name):
    """A trait of base/cleanup.crk, found by the module that declares it and never by spelling alone."""
    from crank_lang.frontend.traits import source_name
    for (trait, method), fn in getattr(checker, "trait_dispatch", {}).items():
        if method == "" and fn.attrs.get("trait_module") == "base.cleanup" and source_name(trait) == name: return trait
    return None

def _has_try(node):
    if node.kind == "prefix" and node.value == "try": return True
    nested = [*node.children, *node.attrs.get("body", ()), *node.attrs.get("else", ())]
    fields = node.attrs.get("fields")
    if isinstance(fields, dict): nested += fields.values()
    return any(_has_try(child) for child in nested if hasattr(child, "kind"))

def drop_predicate(checker, records):
    """The Cleanup test for one checked program, or None when no type has a Cleanup impl.

    Marks each record that has an impl as an owner, so its moves are tracked like
    any other owner's. The predicate is true for such a type and for any value
    that holds one: those may not be moved on only some paths (E332), which is
    what lets every backend know statically whether a value is still live.
    """
    from crank_lang.frontend.traits import implements, impl_self_type, show
    trait = cleanup_trait(checker, "Cleanup")
    impls = [fn for fn in getattr(checker, "trait_methods", {}).get("cleanup", [])
             if trait is not None and fn.attrs["trait_impl"][0] == trait]
    if not impls: return None
    for fn in impls:
        head = impl_self_type(fn)
        if head.name not in checker.records:
            raise Fault("E330", f"Cleanup is implemented for a named record or enum, not {show(checker, head)}", fn.token)
        if any(_has_try(statement) for statement in fn.children):
            raise Fault("E330", "A Cleanup body cannot use try: destruction is infallible, so catch the failure here", fn.token)
    direct = {}
    for name, record in records.items():
        direct[name] = implements(checker, trait, Ty(name))
        if direct[name]: record.attrs["drop"] = True
    known = {}
    def has_drop(ty):
        if ty not in known:
            known[ty] = False  # a recursive type is decided by its other fields
            known[ty] = (ty.name not in {"ref", "slice"} and (
                direct.get(ty.name, False)
                or (ty.elem is not None and has_drop(ty.elem))
                or (ty.name in records and any(has_drop(f.attrs["type"]) for f in records[ty.name].children))))
        return known[ty]
    has_drop.direct = lambda ty: direct.get(ty.name, False)
    return has_drop

def bind_drop_functions(checker, ir):
    """Name each Cleanup record's impl function in record.attrs["drop"], for the CallDrop plan action."""
    from crank_lang.frontend.traits import impl_self_type
    trait = cleanup_trait(checker, "Cleanup")
    for name, fn in ir.functions.items():
        impl = fn.attrs.get("trait_impl")
        if impl and impl[0] == trait and impl[1] == "cleanup" and not fn.attrs.get("trait_generic"):
            head = impl_self_type(fn)
            if head.name in ir.records: ir.records[head.name].attrs["drop"] = name
    for record in ir.records.values():
        if record.attrs.get("drop") is True:
            # Fail closed: accepting an impl that never runs would be silent wrong behaviour.
            raise Fault("E330", f"Cleanup for generic type {record.value} is not lowered yet", record.token)

def must_consume_predicate(checker, records):
    """The MustConsume test for one checked program, or None when no type opts in.

    A type must be consumed when it implements the marker trait MustConsume
    (base/cleanup.crk) or contains such a value, except Host: its directory is the
    working directory, which has no handle to close. None keeps the ownership pass
    free of any extra work for programs that never name the marker.
    """
    from crank_lang.frontend.traits import implements, impl_self_type, show
    marker = cleanup_trait(checker, "MustConsume")
    markers = [fn for fn in getattr(checker, "trait_methods", {}).get("", [])
               if marker is not None and fn.attrs["trait_impl"][0] == marker]
    if not markers: return None
    traits = {fn.attrs["trait_impl"][0] for fn in markers}
    for fn in markers:
        head = impl_self_type(fn)
        if not fn.attrs.get("trait_generic") and head.name in records and not affine(head, records):
            raise Fault("E334", f"MustConsume type {show(checker, head)} holds no owner, so its values are copied, not moved; "
                        "give it an owning field or drop the marker", fn.token)
    known = {Ty(name): False for name, record in records.items() if is_host(record)}
    def must_consume(ty):
        if ty not in known:
            known[ty] = False  # a recursive type is decided by its other fields
            known[ty] = (ty.name not in {"ref", "slice"} and ty.size != "id" and (
                any(implements(checker, trait, ty) for trait in traits)
                or (ty.elem is not None and must_consume(ty.elem))
                or (ty.name in records and any(must_consume(f.attrs["type"]) for f in records[ty.name].children))))
        return known[ty]
    leaks = {}
    def leaks_on_try(ty):
        """Whether abandoning ty releases nothing: it is, or holds, a marked host token, which has no destruction plan."""
        if ty not in leaks:
            leaks[ty] = False
            leaks[ty] = must_consume(ty) and (
                (not owns(ty, records) and any(implements(checker, trait, ty) for trait in traits))
                or (ty.elem is not None and leaks_on_try(ty.elem))
                or (ty.name in records and any(leaks_on_try(f.attrs["type"]) for f in records[ty.name].children)))
        return leaks[ty]
    must_consume.leaks_on_try = leaks_on_try
    return must_consume

def names_used(node):
    """Every name a statement reads, including those in nested blocks and deferred calls."""
    found=set(); stack=[node]; seen=set()
    while stack:
        n=stack.pop()
        if id(n) in seen: continue
        seen.add(id(n))
        if isinstance(n,list): stack.extend(n); continue
        if not isinstance(n,Node): continue
        if n.kind=="name": found.add(n.value)
        stack.extend(n.children)
        stack.extend(v for v in n.attrs.values() if isinstance(v,(list,Node)))
        if isinstance(n.attrs.get("fields"),dict): stack.extend(n.attrs["fields"].values())
    return found

class Ownership:
    def __init__(self, ir, analysis_reuse=None, must_consume=None, has_drop=None):
        self.must_consume=must_consume
        self.has_drop=has_drop
        self.declared={}
        self.ir=ir
        self.analysis_reuse=analysis_reuse
        self.env={}
        self.loops=[]
        self.labels=[]
        self.deferred=set()
        self.discharged=set()
        self.pending=[]
        self.protected=set()
        # Where each dead binding gave up its value: name -> (token, verb). Read only for a binding
        # that is not live, and dropped when the name is bound again.
        self.moved={}
    def roots(self,n):
        roots={n.value} if n.kind=="name" and n.value in self.env and affine(self.env[n.value][0],self.ir.records) else set()
        for c in expression_children(n): roots |= self.roots(c)
        return roots
    def fail(self,n,msg,moved=None):
        """E160. For a dead binding, moved names it and the note points to where it gave up its value."""
        site=self.moved.get(moved)
        raise Fault("E160",msg,n.token,notes=() if site is None else ((f"{moved!r} {site[1]} here",site[0]),))
    def borrowed_take(self,n):
        """E754: a field pattern takes its source apart, so the source must be owned here."""
        source=n.children[0] if n.kind=="prefix" and n.value=="move" else n
        if source.kind=="name" and source.value in self.env and self.env[source.value][2] and affine(self.env[source.value][0],self.ir.records):
            raise Fault("E754",f"Destructuring would move fields out of {source.value}, which is only borrowed",n.token,
                        "Match it with match borrow, or read its fields by name.")
    def field_place(self,n):
        # A field path, possibly through elements, of a live local, mut parameter
        # or mut alias. The checker already refused read-only and view roots.
        if n.kind!="member": return False
        while n.kind in {"member","index"}: n=n.children[0]
        return n.kind=="name" and n.value in self.env and self.env[n.value][1]
    def implicit(self,n,names,where):
        """E331: a MustConsume value may only end by being moved, except on a try propagation path."""
        for name in sorted(names-self.discharged):
            ty,live,borrowed=self.env[name]
            if live and not borrowed and self.must_consume(ty):
                shown=f"The ignored field {name.split('@')[1]}" if name.startswith("_@") else repr(name)
                raise Fault("E331",f"{shown} must be consumed, but it is destroyed implicitly at {where}; "
                            "move it into its consuming function, to the caller or into a container",
                            self.declared.get(name,n).token)
    def abandoned(self,n,where):
        """E331 on an error path too, for a host token: no destruction plan would release it."""
        leaks=self.must_consume.leaks_on_try
        for name in sorted(set(self.env)-self.discharged):
            ty,live,borrowed=self.env[name]
            if live and not borrowed and leaks(ty):
                raise Fault("E331",f"{name!r} must be consumed, but {where} leaves it open",n.token,
                            f"Register its release right after it is opened, as in defer fs.discard(move {name}) for a File, or end it before this line.")
        if self.pending:
            raise Fault("E331",f"A value that must be consumed is already an operand here, and {where} leaves it open",n.token,
                        "Evaluate the fallible operand first, on a line of its own.")
    def operand(self,n,consume):
        """One of several operands; a later one that propagates would abandon a host token moved here."""
        self.expr(n,consume)
        if consume and self.must_consume is not None and self.must_consume.leaks_on_try(n.attrs.get("resolved",Ty("void"))):
            self.pending.append(n)
    def unconsumed(self,n,where):
        if self.must_consume is not None and self.must_consume(n.attrs.get("resolved",Ty("void"))):
            raise Fault("E331",f"A value that must be consumed is destroyed implicitly by {where}",n.token)
    def owned(self,n): return affine(n.attrs.get("resolved",Ty("void")),self.ir.records)
    def expr(self,n,consume=False):
        k=n.kind
        if not consume and (k in {"call","record","array","variant"} or k=="prefix" and n.value=="try" or k=="binary" and n.value=="catch"):
            self.unconsumed(n,"the expression that reads it")
        if k=="name":
            if n.value in self.env:
                ty,live,borrowed=self.env[n.value]
                if not live: self.fail(n,f"Use of moved or possibly moved value {n.value!r}",n.value)
                if consume and affine(ty,self.ir.records): self.fail(n,f"Moving {n.value!r} requires 'move {n.value}'")
            return
        if k=="prefix" and n.value=="move":
            target=n.children[0]
            if target.kind!="name" or target.value not in self.env: self.fail(n,"Only complete local bindings may be moved; partial moves are not supported")
            name=target.value; ty,live,borrowed=self.env[name]
            if not affine(ty,self.ir.records):
                # A plain value is copied: the source stays live and unrestricted.
                if not live: self.fail(n,f"Use of moved or possibly moved value {name!r}",name)
                return
            if not consume: self.fail(n,"move is only valid where ownership is transferred")
            if not live: self.fail(n,f"Value {name!r} was already moved",name)
            if borrowed: self.fail(n,f"Cannot move borrowed binding {name!r}")
            if any(name in roots for roots in self.loops): self.fail(n,f"Cannot move outer owner {name!r} inside a loop")
            if name in self.protected: self.fail(n,f"Cannot move {name!r} while an earlier operand or destination still accesses it")
            if name in self.deferred: self.fail(n,f"Cannot move {name!r}; a deferred call still needs it")
            self.env[name]=(ty,False,borrowed); self.moved[name]=(n.token,"moved")
            return
        if k == "deref":
            if consume and self.owned(n): self.fail(n, "Cannot consume a borrowed owner")
            self.expr(n.children[0]); return
        if k=="enum_take" and self.has_drop is not None and self.has_drop.direct(n.children[0].attrs["resolved"]):
            raise Fault("E332","A payload cannot be moved out of an enum whose type has a Cleanup impl; it is destroyed whole, so match borrow it",n.token)
        if k in {"member","index"}:
            if consume and self.owned(n): self.fail(n,"Partial moves of fields/elements are not supported; move the whole owner")
            for c in expression_children(n): self.expr(c)
            return
        if k=="enum_take" and n.attrs["tag"]=="value":
            # A catch handled the failure, so the held result gives up its payload here.
            self.expr(n.children[0]); name=n.children[0].value; ty,live,borrowed=self.env[name]
            if affine(ty,self.ir.records): self.env[name]=(ty,False,borrowed); self.moved[name]=(n.token,"moved")
            return
        if k=="call":
            name,args=self.ir.call_parts(n)
            fn=self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
            previous=set(self.protected); pending=len(self.pending)
            if fn:
                for p,a in zip(fn.attrs["params"],args):
                    if p.attrs.get("readonly"):
                        if self.owned(a) and a.kind not in {"name", "member", "index", "enum_borrow", "deref"}:
                            self.fail(a, "An owning ref argument requires stable storage, not a move or temporary")
                        self.expr(a, False)
                    elif p.attrs["mutable"]: self.expr(a.children[0])
                    else: self.operand(a,affine(p.attrs["type"],self.ir.records))
                    self.protected |= self.roots(a)
            elif name in BUFFER_MUTATION_INTRINSICS | BYTE_BUILDER_MUTATION_INTRINSICS:
                place = args[0].children[0]
                self.expr(place)
                self.protected |= self.roots(place)
                for index, operand in enumerate(args[1:], 1):
                    self.expr(operand, consume=(name, index) in {("buffer.push", 1), ("buffer.replace", 2)})
            elif name == "byte_builder.into_bytes":
                self.expr(args[0], consume=True)
            else:
                for a in expression_children(n):
                    self.expr(a)
                    self.protected |= self.roots(a)
                if name in {"host_file_close", "host_net_close", "host_net_grant_close"}:
                    # Reserved to core.*: closing the descriptor is what ends the token it was read from.
                    for root in self.roots(n):
                        ty,_,borrowed=self.env[root]
                        if borrowed: self.fail(n,f"Cannot close the borrowed handle {root!r}")
                        if root in self.deferred or any(root in roots for roots in self.loops): self.fail(n,f"Cannot close {root!r} here")
                        self.env[root]=(ty,False,borrowed); self.moved[root]=(n.token,"closed")
            self.protected=previous; del self.pending[pending:]
            return
        if k in {"record","array","variant"}:
            pending=len(self.pending)
            for c in expression_children(n): self.operand(c,self.owned(c))
            del self.pending[pending:]
            return
        if k=="prefix" and n.value=="try":
            self.expr(n.children[0],self.owned(n.children[0]))
            if self.must_consume is not None: self.abandoned(n,"a failure of this try")
            return
        if k=="binary" and n.value=="catch":
            self.expr(n.children[0],self.owned(n.children[0]))
            before=dict(self.env)
            self.expr(n.children[1],self.owned(n.children[1]))
            self.join(before,self.env)
            return
        if k=="binary" and n.value in {"and","or"}:
            self.expr(n.children[0]); before=dict(self.env); self.expr(n.children[1]); self.join(before,self.env); return
        previous=set(self.protected)
        for c in expression_children(n):
            self.expr(c)
            self.protected |= self.roots(c)
        self.protected=previous
    def join(self,a,b):
        if self.must_consume is not None:
            for name,(ty,live,borrowed) in a.items():
                if name in b and live!=b[name][1] and not borrowed and self.must_consume(ty):
                    raise Fault("E331",f"{name!r} must be consumed, but only one path moves it; the other destroys it implicitly",
                                self.declared.get(name,next(iter(self.declared.values()))).token)
        if self.has_drop is not None:
            # E332: with no conditional move, each Cleanup value is statically live or moved at every point.
            for name,(ty,live,borrowed) in a.items():
                if name in b and live!=b[name][1] and not borrowed and self.has_drop(ty):
                    raise Fault("E332",f"{name!r} has a Cleanup impl and is moved on only one path; move it on every path or on none",
                                self.declared.get(name,next(iter(self.declared.values()))).token)
        self.env={name:(ty,live and b.get(name,(ty,False,borrowed))[1],borrowed) for name,(ty,live,borrowed) in a.items()}
    def block(self,body):
        initial=dict(self.env); before=set(self.env); old_deferred=set(self.deferred); old_discharged=set(self.discharged)
        shadowed=set()
        for index,n in enumerate(body):
            if n.kind=="bind":
                borrowed = n.attrs.get("borrow_alias", False)
                if self.has_drop is not None and not borrowed and self.has_drop(n.attrs["resolved"]) \
                        and not any(n.value in names_used(later) for later in body[index+1:]):
                    self.warnings.append(Diagnostic("W330",f"{n.value!r} has a Cleanup impl and is never used after its initialiser, "
                        "so it is destroyed at once", n.token,
                        "to keep it until the end of the block, end it with a defer that uses it"))
                if n.attrs.get("field_pattern"): self.borrowed_take(n.children[0])
                self.expr(n.children[0], not borrowed and affine(n.attrs["resolved"],self.ir.records))
                if n.value in self.env and affine(self.env[n.value][0],self.ir.records): self.fail(n,"Shadowing an owning binding is not supported")
                if n.value in self.env: shadowed.add(n.value)
                self.env[n.value]=(n.attrs["resolved"],True,borrowed); self.moved.pop(n.value,None)
                self.declared[n.value]=n
                if self.must_consume is not None and not borrowed and isinstance(n.value,str) and n.value.startswith("@match_"):
                    # A consuming match takes the value apart: what is left to consume is the payload an arm binds.
                    if any(self.must_consume(ty) for ty in n.attrs.get("unbound_payloads",())):
                        raise Fault("E331","This match ends a value that must be consumed, but an arm does not bind its payload",n.token,
                                    "Bind the payload in that arm and consume it, or use match borrow.")
                    self.discharged.add(n.value)
            elif n.kind=="destructure":
                # The whole owner is consumed once; its fields become independent bindings.
                if self.has_drop is not None and self.has_drop.direct(n.children[0].attrs.get("resolved",Ty("void"))):
                    raise Fault("E332","Fields cannot be moved out of a value whose type has a Cleanup impl; it is destroyed whole",n.token)
                # A record that owns only through a Cleanup field is known to own only now.
                if not n.attrs["owning"] and self.has_drop is not None and self.has_drop(n.attrs["resolved"]):
                    n.attrs["owning"] = True
                self.borrowed_take(n.children[0])
                # A host token owns no storage, so it is copied out, but it still ends here.
                self.expr(n.children[0], n.attrs["owning"] or self.owned(n.children[0]))
                for binding in n.attrs["bindings"]:
                    if binding.value in self.env and affine(self.env[binding.value][0],self.ir.records): self.fail(binding,"Shadowing an owning binding is not supported")
                    if binding.value in self.env: shadowed.add(binding.value)
                    self.env[binding.value]=(binding.attrs["resolved"],True,False); self.moved.pop(binding.value,None)
                    self.declared[binding.value]=binding
            elif n.kind=="assign":
                self.expr(n.children[0])
                self.unconsumed(n.children[0],"an assignment over it")
                replaced=self.owned(n.children[0])
                if replaced:
                    if not self.field_place(n.children[0]) or n.value!="=": self.fail(n,"Replacing an owning binding is not supported; introduce a new binding")
                    # A record that owns only through a Cleanup field is known to own only now.
                    n.attrs["replaces_owner"]=True
                previous=set(self.protected)
                self.protected |= self.roots(n.children[0])
                self.expr(n.children[1],replaced)
                self.protected=previous
            elif n.kind=="return":
                for c in n.children: self.expr(c,self.owned(c))
                # fail X is an error path, like a try that propagates: owners are abandoned by their plans.
                failing=bool(n.children) and n.children[0].kind=="call" and self.ir.call_parts(n.children[0])[0]=="fail"
                if self.must_consume is not None:
                    if failing: self.abandoned(n,"this failing return")
                    # The checker places the return that an E!void body omits at its closing brace.
                    else: self.implicit(n,set(self.env),"the end of the function" if n.token.text=="}" else "this return")
            elif n.kind in {"break","continue"}:
                if self.must_consume is not None and self.loops:
                    outer=self.loops[self.labels.index(n.value) if n.value is not None else -1]
                    self.implicit(n,set(self.env)-outer,f"this {n.kind}")
            elif n.kind=="expr":
                self.unconsumed(n.children[0],"an ignored result")
                self.expr(n.children[0],self.owned(n.children[0]))
            elif n.kind=="defer":
                old=dict(self.env); self.expr(n.children[0])
                # A host token has no storage for the exit to free after the defers, so a deferred
                # call may consume it: it stays usable, but not movable, until this block ends.
                taken={name for name in old if old[name]!=self.env[name]}
                if any(owns(old[name][0],self.ir.records) for name in taken): self.fail(n,"Deferred calls may borrow owners but cannot move them")
                self.env=old
                # The token ends with this block, so a later use is told which deferred call took it.
                for name in taken:
                    if name in self.moved: self.moved[name]=(self.moved[name][0],"moved by a deferred call")
                self.discharged |= taken
                self.deferred |= self.roots(n.children[0])
            elif n.kind=="if":
                if n.attrs.get("match_scope"):
                    # A lowered match always enters its scope: nothing to join.
                    self.block(n.attrs["body"]); continue
                self.expr(n.children[0]); branch_initial=dict(self.env)
                held=n.attrs.get("catch_handler")
                if held is not None:
                    # The handler runs only on failure, where the result holds no payload.
                    # One that never falls through keeps its moves from what follows.
                    ty,live,borrowed=self.env[held]
                    self.env[held]=(ty,live,True)
                    self.block(n.attrs["body"]); self.env[held]=(ty,live,borrowed)
                    if not diverges(n.attrs["body"]): self.join(self.env,branch_initial); continue
                    if self.has_drop is not None: self.join(self.env,branch_initial)
                    self.env=branch_initial
                    continue
                self.block(n.attrs["body"]); yes=dict(self.env); first=dict(self.moved)
                self.env=dict(branch_initial); self.block(n.attrs["else"]); no=dict(self.env)
                self.join(yes,no)
                # Both branches may move a binding: report the first move in source order.
                for name,site in first.items():
                    if name in yes and not yes[name][1]: self.moved[name]=site
            elif n.kind in {"for","while"}:
                # A condition/body may run repeatedly; neither may consume an outer owner.
                self.loops.append(set(self.env)); self.labels.append(n.attrs.get("label")); self.expr(n.children[0])
                if n.kind=="for":
                    element = n.children[0].attrs["resolved"].elem
                    borrowed = n.attrs.get("borrow_alias", False)
                    if not borrowed and affine(element,self.ir.records): self.fail(n,"Iteration over owning elements is not supported")
                    previous = self.env.get(n.value)
                    if borrowed and previous is not None and affine(previous[0],self.ir.records):
                        self.fail(n,"Shadowing an owning binding is not supported")
                    self.env[n.value]=(element,True,borrowed or n.attrs["mutable"]); site=self.moved.pop(n.value,None)
                self.block(n.attrs["body"])
                if n.kind=="for":
                    if previous is None: self.env.pop(n.value,None)
                    else: self.env[n.value] = previous
                    if site is not None: self.moved[n.value]=site
                self.loops.pop(); self.labels.pop()
            elif n.kind=="unsafe": self.block(n.attrs["body"])
            elif n.kind=="with": self.expr(n.children[0],self.owned(n.children[0])); self.block(n.attrs["body"])
        if self.must_consume is not None and not diverges(body):
            self.implicit(body[-1] if body else None,set(self.env)-before,"the end of its scope")
        for name in set(self.env)-before: self.env.pop(name)
        for name in shadowed: self.env[name]=initial[name]
        for name in (self.discharged-old_discharged)&before:
            ty,_,borrowed=self.env[name]; self.env[name]=(ty,False,borrowed)
        self.deferred=old_deferred; self.discharged=old_discharged
    def check(self):
        self.warnings=[]
        for fn in self.ir.functions.values():
            if fn.value in self.ir.imported: continue
            if (self.analysis_reuse is not None
                    and self.analysis_reuse.skip_ownership(fn, self.ir)):
                continue
            if self.analysis_reuse is not None:
                self.analysis_reuse.ownership_checks += 1
            self.env={p.value:(p.attrs["type"],True,p.attrs["mutable"] or p.attrs.get("readonly", False)) for p in fn.attrs["params"]}
            self.loops=[]; self.labels=[]; self.deferred=set(); self.discharged=set(); self.pending=[]; self.protected=set()
            self.moved={}
            self.declared={p.value:p for p in fn.attrs["params"]}
            self.block(fn.children)
            if self.must_consume is not None and not (fn.children and fn.children[-1].kind=="return"):
                self.implicit(fn,set(self.env),"the end of the function")

def check_ownership(ir, *, _analysis_reuse=None, must_consume=None, has_drop=None):
    if _analysis_reuse is not None:
        from crank_lang.incremental.incremental_functions import _Transaction
        if type(_analysis_reuse) is not _Transaction:
            raise TypeError("Analysis reuse requires the compiler's private transaction")
    """Check ir; return its warnings (W330) for the caller to report."""
    checker = Ownership(ir, _analysis_reuse, must_consume, has_drop)
    checker.check()
    return checker.warnings
