"""Conservative affine ownership analysis for process-allocator-owned buffers.

No partial moves: a move consumes a complete local/parameter binding. A loop may
transfer an owner declared outside it only on a path that leaves the loop, so no
later iteration finds it gone. Branches join with 'possibly moved'; later use
requires a definitely live binding. A branch whose end is never reached takes no
part in the join: what it moved is gone only on the path that left.
"""
from crank_lang.frontend.error_handlers import diverges, endless
from crank_lang.frontend.frontend import Diagnostic, Node, Ty, Fault, VOID, BUFFER_MUTATION_INTRINSICS, BYTE_BUILDER_MUTATION_INTRINSICS, expression_children, is_host

def owns(ty, records):
    return _holds(ty, records, False)


def affine(ty, records):
    """Owners, host tokens and inline atomic cells. Copying a cell would bypass its atomic operations."""
    return _holds(ty, records, True)


def owner_predicate(records):
    """Reuse completed owns() searches for one pass with fixed declarations and drop marks."""
    known = {}
    return lambda ty: _holds(ty, records, False, known)


def _holds(ty, records, include_tokens, known=None):
    # Test ownership and tokens in the same walk. Asking owns() again at
    # every field used to revisit a shared declaration along every path.
    while True:
        if ty.name in {"ref", "slice"} or ty.size == "id": return False
        if ty.name in {"buffer", "ByteBuilder", "Arena", "NativeAllocator"}: return True
        if not ty.elem: break
        ty = ty.elem
    if ty.name not in records: return False
    if known is None: return _record_holds(ty.name, records, include_tokens)
    if ty.name not in known:
        known[ty.name] = _record_holds(ty.name, records, include_tokens, known)
    return known[ty.name]


def _record_holds(name, records, include_tokens, known=None):
    seen, pending = {name}, [name]
    while pending:
        record = records[pending.pop()]
        if record.attrs.get("drop"): return True
        if include_tokens:
            if (record.attrs.get("capability") or record.attrs.get("base_atomic")) and any(
                    f.attrs.get("private") for f in record.children): return True
            if record.attrs.get("intrinsic"):
                if record.children: return True  # IO holds two streams
                continue
            if record.kind not in {"type", "enum"}:
                # Only ownership propagates through other declarations.
                if any(owns(f.attrs["type"], records) for f in record.children): return True
                continue
        for field in record.children:
            held = field.attrs["type"]
            while held.elem and held.name not in {"ref", "slice", "buffer"} and held.size != "id": held = held.elem
            if held.name in {"ref", "slice"} or held.size == "id": continue
            if held.name in {"buffer", "ByteBuilder", "Arena", "NativeAllocator"}: return True
            if held.name in records and held.name not in seen:
                if known is not None and held.name in known:
                    if known[held.name]: return True
                    continue
                seen.add(held.name)
                pending.append(held.name)
    # Exhaustion proves every visited record free of owners, even in a cycle.
    # An early success proves only the root, never its other branches.
    if known is not None: known.update(dict.fromkeys(seen, False))
    return False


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
    """Names a statement reads or writes, including in nested blocks and deferred calls."""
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

def reads_binding(body, name):
    """Whether a lowered block reads the binding of `name` visible at its start."""
    for node in body:
        kind = node.kind
        operands = expression_children(node)
        if kind == "assign" and node.value == "=" and operands[0].kind == "name":
            operands = operands[1:]
        if any(name in names_used(operand) for operand in operands):
            return True
        # Initializers read the old binding. After a declaration, the rest of
        # this block sees the new one. A for only hides the name in its body.
        if kind == "bind" and node.value == name:
            return False
        if kind == "destructure" and any(binding.value == name for binding in node.attrs["bindings"]):
            return False
        if kind == "for" and node.value == name:
            continue
        for key in ("body", "else"):
            if key in node.attrs and reads_binding(node.attrs[key], name):
                return True
    return False

class Loop:
    """An open loop: the state at its head, how many bindings had ended there, and what was moved before each break."""
    __slots__=("outer","mark","exits")
    def __init__(self,outer,mark): self.outer,self.mark,self.exits=outer,mark,[]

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
        # Set in a loop condition, which runs before every iteration, and in a deferred call, which
        # runs after the jump: a move there is never the last thing a loop does with an outer owner.
        self.repeats=False
        self.hidden={}  # Owners whose name a loop variable has for now: name -> (entry, place of the move).
        self.deferred=set()
        self.discharged=set()
        self.pending=[]
        # Earlier operands and destinations. Save the node directly until a move needs its
        # roots, then keep the set in its place. No expression introduces a new binding.
        self.protecting=[]
        # (name, entry it replaced) for each binding an expression ended, so a short-circuit
        # or catch copies the state before its right side only when that side ended one.
        self.ended=[]
        self.known_affine={}
        self.renewed=set()  # Names that got a new owner after a move.
        # Where each dead binding gave up its value: name -> (token, verb). Read only for a binding
        # that is not live, and dropped when the name is bound again.
        self.moved={}
    def affine(self,ty):
        """affine() for this check: its records do not change while the functions are walked."""
        known=self.known_affine.get(ty)
        if known is None: known=self.known_affine[ty]=affine(ty,self.ir.records)
        return known
    def end(self,name,entry):
        self.ended.append((name,self.env[name])); self.env[name]=entry
    def protects(self,name):
        for index,entry in enumerate(self.protecting):
            if isinstance(entry,Node):
                entry=self.protecting[index]=self.roots(entry)
            if name in entry: return True
        return False
    def rejoin(self,mark):
        """Join the state before a conditionally evaluated operand with the state after it."""
        if len(self.ended)==mark: return  # Nothing ended: the join would rebuild the same state.
        before=dict(self.env)
        for name,entry in reversed(self.ended[mark:]): before[name]=entry
        self.join(before,self.env)
    def roots(self,n):
        roots={n.value} if n.kind=="name" and n.value in self.env and self.affine(self.env[n.value][0]) else set()
        for c in expression_children(n): roots |= self.roots(c)
        return roots
    def move_notes(self,name,sites=None):
        site=(self.moved if sites is None else sites).get(name)
        return () if site is None else ((f"{name!r} {site[1]} here",site[0]),)
    def fail(self,n,msg,moved=None,hint=""):
        """E160. For a dead binding, moved names it and the note points to where it gave up its value."""
        raise Fault("E160",msg,n.token,hint,notes=self.move_notes(moved))
    def borrowed_transfer(self,n,name):
        self.fail(n,f"Cannot move borrowed binding {name!r}",
                  hint="Use a ref or mut parameter if the next call only needs access. "
                       "To forward ownership, take the owner by value and move it at both calls.")
    def borrowed_take(self,n):
        """E754: a field pattern takes its source apart, so the source must be owned here."""
        source=n.children[0] if n.kind=="prefix" and n.value=="move" else n
        if source.kind=="name" and source.value in self.env and self.env[source.value][2] and self.affine(self.env[source.value][0]):
            raise Fault("E754",f"Destructuring would move fields out of {source.value}, which is only borrowed",n.token,
                        "Match it with match borrow, or read its fields by name.")
    def field_place(self,n):
        # A field path, possibly through elements, of a live local, mut parameter
        # or mut alias. The checker already refused read-only and view roots.
        if n.kind!="member": return False
        while n.kind in {"member","index"}: n=n.children[0]
        return n.kind=="name" and n.value in self.env and self.env[n.value][1]
    def local_place(self,n):
        """Whether an assignment to n gives a mut local, not what it borrows, another value."""
        return n.kind=="name" and n.value in self.env and not self.env[n.value][2] and self.affine(self.env[n.value][0])
    def replace_local(self,n):
        """name = value: the right side runs first and may move the old value; what is left of it ends at the store."""
        target,value=n.children; name=target.value
        if self.env[name][0].name in {"Arena","NativeAllocator"}:
            self.fail(n,"An allocator cannot be replaced: other owners may take their storage from it; introduce a new binding")
        self.expr(value,True)
        ty,live,borrowed=self.env[name]
        if live: self.unconsumed(target,"an assignment over it")
        if name in self.discharged:
            self.fail(n,f"Cannot replace {name!r}; a deferred call takes it when its block ends",hint="Give the new value a name of its own, or register the call after the last assignment.")
        if not live: self.end(name,(ty,True,borrowed)); self.renewed.add(name)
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
                raise Fault("E331",f"{name!r} must be consumed, but {where} leaves it open",n.token,self.release_help(name,ty))
        if self.pending:
            raise Fault("E331",f"A value that must be consumed is already an operand here, and {where} leaves it open",n.token,
                        "Evaluate the fallible operand first, on a line of its own.")
    def release_help(self,name,ty):
        """How to release what holds a host token on every path."""
        if not owns(ty,self.ir.records):
            return f"Register its release right after it is opened, as in defer fs.discard(move {name}) for a File, or end it before this line."
        return (f"Register its release right after it is opened, as in defer release(move {name}), where release is a function that takes "
                f"{ty.name.split('.')[-1] if ty.name in self.ir.records else 'it'} apart and ends the open handle, or end it before this line.")
    def operand(self,n,consume):
        """One of several operands; a later one that propagates would abandon a host token moved here."""
        self.expr(n,consume)
        if consume and self.must_consume is not None and self.must_consume.leaks_on_try(n.attrs.get("resolved",VOID)):
            self.pending.append(n)
    def unconsumed(self,n,where):
        if self.must_consume is not None and self.must_consume(n.attrs.get("resolved",VOID)):
            raise Fault("E331",f"A value that must be consumed is destroyed implicitly by {where}",n.token)
    def owned(self,n): return self.affine(n.attrs.get("resolved",VOID))
    def expr(self,n,consume=False):
        k=n.kind
        if not consume and (k in {"call","record","array","variant"} or k=="prefix" and n.value=="try" or k=="binary" and n.value=="catch"):
            self.unconsumed(n,"the expression that reads it")
        if k=="name":
            if n.value in self.env:
                ty,live,borrowed=self.env[n.value]
                if not live: self.fail(n,f"Use of moved or possibly moved value {n.value!r}",n.value)
                if consume and self.affine(ty):
                    if borrowed: self.borrowed_transfer(n,n.value)
                    self.fail(n,f"Moving {n.value!r} requires 'move {n.value}'")
            return
        if k=="prefix" and n.value=="move":
            target=n.children[0]
            if target.kind!="name" or target.value not in self.env: self.fail(n,"Only a complete local may be moved, or a field of one as the whole value of return, let or mut")
            name=target.value; ty,live,borrowed=self.env[name]
            if not self.affine(ty):
                # A plain value is copied: the source stays live and unrestricted.
                if not live: self.fail(n,f"Use of moved or possibly moved value {name!r}",name)
                return
            if not consume: self.fail(n,"move is only valid where ownership is transferred")
            if not live: self.fail(n,f"Value {name!r} was already moved",name)
            if borrowed: self.borrowed_transfer(n,name)
            if self.repeats and any(name in loop.outer for loop in self.loops): self.fail(n,f"Cannot move outer owner {name!r} inside a loop",
                hint="The deferred call would take it in every iteration. Register the call in the block that declares it." if self.repeats=="defer" else "")
            if self.protecting and self.protects(name): self.fail(n,f"Cannot move {name!r} while an earlier operand or destination still accesses it")
            if name in self.deferred: self.fail(n,f"Cannot move {name!r}; a deferred call still needs it",
                hint="Deferred calls run in reverse order: register the call that takes it before the calls that use it." if self.repeats=="defer" else "")
            self.end(name,(ty,False,borrowed)); self.moved[name]=(n.token,"moved")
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
            if self.affine(ty): self.end(name,(ty,False,borrowed)); self.moved[name]=(n.token,"moved")
            return
        if k=="call":
            name,args=self.ir.call_parts(n)
            fn=self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
            previous=len(self.protecting); pending=len(self.pending)
            if fn:
                # Protect each argument only when another one follows it.
                preceding=None
                for p,a in zip(fn.attrs["params"],args):
                    if preceding is not None: self.protecting.append(preceding)
                    preceding=a
                    if p.attrs.get("readonly"):
                        if self.owned(a) and a.kind not in {"name", "member", "index", "enum_borrow", "deref"}:
                            self.fail(a, "An owning ref argument requires stable storage, not a move or temporary")
                        self.expr(a, False)
                    elif p.attrs["mutable"]: self.expr(a.children[0])
                    else: self.operand(a,self.affine(p.attrs["type"]))
            elif name in BUFFER_MUTATION_INTRINSICS or name in BYTE_BUILDER_MUTATION_INTRINSICS:  # No union per call.
                place = args[0].children[0]
                self.expr(place)
                self.protecting.append(place)
                for index, operand in enumerate(args[1:], 1):
                    self.expr(operand, consume=(name, index) in {("buffer.push", 1), ("buffer.replace", 2)})
            elif name == "byte_builder.into_bytes":
                self.expr(args[0], consume=True)
            else:
                preceding=None
                for a in expression_children(n):
                    if preceding is not None: self.protecting.append(preceding)
                    self.expr(a)
                    preceding=a
                if name in {"host_file_close", "host_net_close", "host_net_grant_close"}:
                    # Reserved to core.*: closing the descriptor is what ends the token it was read from.
                    for root in self.roots(n):
                        ty,_,borrowed=self.env[root]
                        if borrowed: self.fail(n,f"Cannot close the borrowed handle {root!r}")
                        if root in self.deferred or any(root in loop.outer for loop in self.loops): self.fail(n,f"Cannot close {root!r} here")
                        self.end(root,(ty,False,borrowed)); self.moved[root]=(n.token,"closed")
            del self.protecting[previous:]; del self.pending[pending:]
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
            mark=len(self.ended)
            self.expr(n.children[1],self.owned(n.children[1]))
            self.rejoin(mark)
            return
        if k=="binary" and n.value in {"and","or"}:
            self.expr(n.children[0]); mark=len(self.ended); self.expr(n.children[1]); self.rejoin(mark); return
        children=expression_children(n) if "fields" in n.attrs else n.children
        if not children: return
        if len(children)==1:
            self.expr(children[0]); return
        if len(children)==2:
            self.expr(children[0])
            self.protecting.append(children[0])
            self.expr(children[1])
            self.protecting.pop()
            return
        previous=len(self.protecting)
        preceding=None
        for c in children:
            if preceding is not None: self.protecting.append(preceding)
            self.expr(c)
            preceding=c
        del self.protecting[previous:]
    def branch_conflict(self,name,live,first_moves,code,message,renewed_message,hint=""):
        token=self.declared.get(name,next(iter(self.declared.values()))).token
        # A replacement can make only one path live again. Its earlier move need not be the conflict.
        if name in self.renewed: raise Fault(code,renewed_message,token)
        # A later arm can contain a move followed by return. Take the move from the arm
        # whose binding is dead at the join, even if the other arm was checked last.
        raise Fault(code,message,token,hint,notes=self.move_notes(name,None if live else first_moves))
    def join(self,a,b,first_moves=None):
        if self.must_consume is not None:
            for name,(ty,live,borrowed) in a.items():
                if name in b and live!=b[name][1] and not borrowed and self.must_consume(ty):
                    self.branch_conflict(name,live,first_moves,"E331",
                        f"{name!r} must be consumed, but only one path moves it; the other destroys it implicitly",
                        f"{name!r} must be consumed, but it holds a value on only one path",
                        "Consume it on the other path too, or transfer it once after the paths rejoin.")
        if self.has_drop is not None:
            # E332: with no conditional move, each Cleanup value is statically live or moved at every point.
            for name,(ty,live,borrowed) in a.items():
                if name in b and live!=b[name][1] and not borrowed and self.has_drop(ty):
                    self.branch_conflict(name,live,first_moves,"E332",
                        f"{name!r} has a Cleanup impl and is moved on only one path; move it on every path or on none",
                        f"{name!r} has a Cleanup impl and holds a value on only one path; it needs one on every path or on none")
        self.env={name:(ty,live and b.get(name,(ty,False,borrowed))[1],borrowed) for name,(ty,live,borrowed) in a.items()}
    def after_branches(self,yes,no,body,other,first_moves=None):
        """The state after an if: that of the branches whose end is reached."""
        if yes==no: self.env=yes; return  # The usual case: neither branch ended an outer binding.
        leaves=diverges(body)
        if leaves!=diverges(other): self.env=no if leaves else yes
        elif leaves: self.env={name:(ty,live and no[name][1],borrowed) for name,(ty,live,borrowed) in yes.items()}
        else: self.join(yes,no,first_moves)
    def spent(self,loop):
        """The owners from outside a loop that its body has moved by now, each with the place of the move."""
        if len(self.ended)==loop.mark: return {}
        found={}
        for name,(ty,live,_) in loop.outer.items():
            if live and self.affine(ty):
                now,site=self.hidden[name] if name in self.hidden else (self.env[name],self.moved.get(name))
                if not now[1]: found[name]=site
        return found
    def filled(self,loop,where):
        """E331/E332: an owner that was gone at the head of the loop holds a value where the loop goes on or is left.

        Buffers may do so: an empty one is destroyed without effect. Whether a Cleanup runs is known statically only."""
        if len(self.ended)==loop.mark: return
        for name in sorted(self.renewed&loop.outer.keys()):
            ty,live,_=loop.outer[name]
            now=self.hidden[name][0] if name in self.hidden else self.env[name]
            if live or not now[1]: continue
            if self.must_consume is not None and self.must_consume(ty):
                raise Fault("E331",f"{name!r} must be consumed, but it was given a value in a loop and still holds it {where}",self.declared[name].token)
            if self.has_drop is not None and self.has_drop(ty):
                raise Fault("E332",f"{name!r} has a Cleanup impl and was moved before a loop that gives it a value it still holds {where}; "
                            "give it one before the loop",self.declared[name].token)
    def next_iteration(self,loop):
        self.filled(loop,"in the next iteration")
        for name,site in self.spent(loop).items():
            raise Fault("E160",f"Cannot move outer owner {name!r} inside a loop",site[0],
                        "The next iteration would find it gone. Leave the loop on the path that moves it, with return or break.")
    def leave_loop(self,loop):
        self.filled(loop,"at a break")
        spent=self.spent(loop)
        for name,site in spent.items():
            if self.has_drop is not None and self.has_drop(loop.outer[name][0]):
                raise Fault("E332",f"{name!r} has a Cleanup impl and is moved before a break; move it after the loop or before a return",
                            site[0])
        loop.exits.append(spent)
    def after_loop(self,loop,node):
        """The state after a loop: at its head, unless only a break ends it, joined with that at each break."""
        if len(self.ended)==loop.mark: return
        self.env=loop.outer
        if not endless(node): loop.exits.append({})
        sites={name:site for spent in reversed(loop.exits) for name,site in spent.items()}
        for name in sorted(sites):
            ty,_,borrowed=self.env[name]
            if self.must_consume is not None and self.must_consume(ty) and not all(name in spent for spent in loop.exits):
                raise Fault("E331",f"{name!r} must be consumed, but only one path moves it; the other destroys it implicitly",
                            self.declared[name].token)
            self.env[name]=(ty,False,borrowed); self.moved[name]=sites[name]
    def block(self,body):
        # deferred and discharged are replaced, never changed in place, so the entry sets are kept as they are.
        before=set(self.env); old_deferred=self.deferred; old_discharged=self.discharged
        # Only a name bound by this block's own statements is restored, so the entry state is
        # copied when one of them is already bound here.
        initial={}
        for n in body:
            if n.kind=="bind" and n.value in before or n.kind=="destructure" and any(b.value in before for b in n.attrs["bindings"]):
                initial=dict(self.env); break
        shadowed=set()
        for index,n in enumerate(body):
            if n.kind=="bind":
                borrowed = n.attrs.get("borrow_alias", False)
                if n.attrs["resolved"].name=="error" and n.value!="_" and not n.value.startswith("@") \
                        and not reads_binding(body[index+1:],n.value):
                    raise Fault("E151",f"{n.value!r} holds an error that nothing looks at",n.token,
                                "Handle the error with catch, or use try if the function can propagate it. "
                                "Omit the binding if you do not need the success value.")
                if self.has_drop is not None and not borrowed and self.has_drop(n.attrs["resolved"]) \
                        and not any(n.value in names_used(later) for later in body[index+1:]):
                    if n.value.startswith("@"):  # the compiler named it: the value of a match of which every arm is _
                        said, advice = "This value has a Cleanup impl and is never used, ", "give it a name with let and use that name"
                    else:
                        said = f"{n.value!r} has a Cleanup impl and is never used after its initialiser, "
                        advice = "to keep it until the end of the block, end it with a defer that uses it"
                    self.warnings.append(Diagnostic("W330", said + "so it is destroyed at once", n.token, advice))
                if n.attrs.get("field_pattern"): self.borrowed_take(n.children[0])
                self.expr(n.children[0], not borrowed and self.affine(n.attrs["resolved"]))
                if n.value in self.env and self.affine(self.env[n.value][0]): self.fail(n,"Shadowing an owning binding is not supported")
                if n.value in self.env: shadowed.add(n.value)
                self.env[n.value]=(n.attrs["resolved"],True,borrowed); self.moved.pop(n.value,None)
                self.declared[n.value]=n
                if self.must_consume is not None and not borrowed and isinstance(n.value,str) and n.value.startswith("@match_"):
                    # A consuming match takes the value apart: what is left to consume is the payload an arm binds.
                    if any(self.must_consume(ty) for ty in n.attrs.get("unbound_payloads",())):
                        raise Fault("E331","This match ends a value that must be consumed, but an arm does not bind its payload",n.token,
                                    "Bind the payload in that arm and consume it, or use match borrow.")
                    self.discharged=self.discharged|{n.value}
            elif n.kind=="destructure":
                # The whole owner is consumed once; its fields become independent bindings.
                if self.has_drop is not None and self.has_drop.direct(n.children[0].attrs.get("resolved",VOID)):
                    raise Fault("E332","Fields cannot be moved out of a value whose type has a Cleanup impl; it is destroyed whole",n.token)
                # A record that owns only through a Cleanup field is known to own only now.
                if not n.attrs["owning"] and self.has_drop is not None and self.has_drop(n.attrs["resolved"]):
                    n.attrs["owning"] = True
                source=n.children[0].children[0] if "field_taken" in n.attrs else None
                if source is not None and self.env[source.value][2]:
                    self.fail(n,f"Cannot move {n.attrs['field_taken']} out of the borrowed binding {source.value!r}")
                for _,payload,_,dropped in n.children[0].attrs.get("layouts",()):
                    # An arm of several variants: the enum gives up its payload whichever variant is there.
                    if self.has_drop is not None and self.has_drop(payload): n.attrs["owning"] = True
                    if self.must_consume is None: continue
                    for field,ty,at in dropped:
                        if self.must_consume(ty):
                            raise Fault("E331",f"The ignored field {field} must be consumed, but it is destroyed implicitly at this pattern; "
                                        "move it into its consuming function, to the caller or into a container",at,
                                        "Give the field a name in every pattern of the arm, or write a separate arm.")
                self.borrowed_take(n.children[0])
                # A host token owns no storage, so it is copied out, but it still ends here.
                self.expr(n.children[0], n.attrs["owning"] or self.owned(n.children[0]))
                for binding in n.attrs["bindings"]:
                    if binding.value in self.env and self.affine(self.env[binding.value][0]): self.fail(binding,"Shadowing an owning binding is not supported")
                    if binding.value in self.env: shadowed.add(binding.value)
                    self.env[binding.value]=(binding.attrs["resolved"],True,False); self.moved.pop(binding.value,None)
                    self.declared[binding.value]=binding
            elif n.kind=="assign" and n.value=="=" and self.local_place(n.children[0]):
                n.attrs["replaces_owner"]=True
                self.replace_local(n)
            elif n.kind=="assign":
                self.expr(n.children[0])
                self.unconsumed(n.children[0],"an assignment over it")
                replaced=self.owned(n.children[0])
                if replaced:
                    if not self.field_place(n.children[0]) or n.value!="=": self.fail(n,"Only a mut local or a field can get another owner; a borrowed owner keeps its own")
                    # A record that owns only through a Cleanup field is known to own only now.
                    n.attrs["replaces_owner"]=True
                previous=len(self.protecting)
                self.protecting.append(n.children[0])
                self.expr(n.children[1],replaced)
                del self.protecting[previous:]
            elif n.kind=="return":
                for c in n.children: self.expr(c,self.owned(c))
                # fail X is an error path, like a try that propagates: owners are abandoned by their plans.
                # Only the MustConsume test asks, and the walk above has already taken this call apart.
                if self.must_consume is not None:
                    failing=bool(n.children) and n.children[0].kind=="call" and self.ir.call_parts(n.children[0])[0]=="fail"
                    if failing: self.abandoned(n,"this failing return")
                    # The checker places the return that an E!void body omits at its closing brace.
                    else: self.implicit(n,set(self.env),"the end of the function" if n.token.text=="}" else "this return")
            elif n.kind in {"break","continue"}:
                if self.loops:
                    loop=self.loops[self.labels.index(n.value) if n.value is not None else -1]
                    if self.must_consume is not None: self.implicit(n,set(self.env)-loop.outer.keys(),f"this {n.kind}")
                    if n.kind=="break": self.leave_loop(loop)
                    else: self.next_iteration(loop)
            elif n.kind=="expr":
                self.unconsumed(n.children[0],"an ignored result")
                self.expr(n.children[0],self.owned(n.children[0]))
            elif n.kind=="defer":
                old=dict(self.env); repeats,self.repeats=self.repeats,"defer"
                self.expr(n.children[0]); self.repeats=repeats
                # What a deferred call takes stays usable, but not movable, until this block ends. The
                # exit forgets or clears it like any moved owner, so it is not destroyed a second time.
                taken={name for name in old if old[name]!=self.env[name]}
                self.env=old
                # It ends with this block, so a later use is told which deferred call took it.
                for name in taken:
                    if name in self.moved: self.moved[name]=(self.moved[name][0],"moved by a deferred call")
                if taken: self.discharged=self.discharged|taken
                needed=self.roots(n.children[0])
                if needed: self.deferred=self.deferred|needed
            elif n.kind=="if":
                if n.attrs.get("match_scope"):
                    # A lowered match always enters its scope: nothing to join.
                    self.block(n.attrs["body"]); continue
                self.expr(n.children[0]); branch_initial=dict(self.env)
                held=n.attrs.get("catch_handler")
                if held is not None:
                    # The handler runs only on failure, where the result holds no payload.
                    ty,live,borrowed=self.env[held]
                    self.env[held]=(ty,live,True)
                    self.block(n.attrs["body"]); self.env[held]=(ty,live,borrowed)
                    self.after_branches(self.env,branch_initial,n.attrs["body"],())
                    continue
                # Neither saved state is written again: the else branch takes the copy made above.
                self.block(n.attrs["body"]); yes=self.env; first=dict(self.moved)
                self.env=branch_initial; self.block(n.attrs["else"])
                no=self.env; self.after_branches(yes,no,n.attrs["body"],n.attrs["else"],first)
                # Both branches may move a binding: report the first move in source order.
                if self.env is not no:
                    for name,site in first.items():
                        if name in yes and not yes[name][1]: self.moved[name]=site
            elif n.kind in {"for","while"}:
                # The body may run again after its end or a continue, so an outer owner must be live there.
                loop=Loop(dict(self.env),len(self.ended)); repeats,self.repeats=self.repeats,True
                self.loops.append(loop); self.labels.append(n.attrs.get("label")); self.expr(n.children[0]); self.repeats=repeats
                if n.kind=="for":
                    element = n.children[0].attrs["resolved"].elem
                    borrowed = n.attrs.get("borrow_alias", False)
                    if not borrowed and self.affine(element): self.fail(n,"Iteration over owning elements is not supported")
                    previous = self.env.get(n.value)
                    if borrowed and previous is not None and self.affine(previous[0]):
                        self.fail(n,"Shadowing an owning binding is not supported")
                    self.env[n.value]=(element,True,borrowed or n.attrs["mutable"]); site=self.moved.pop(n.value,None)
                    hides=previous is not None and self.affine(previous[0])
                    if hides: self.hidden[n.value]=(previous,site)
                self.block(n.attrs["body"])
                if n.kind=="for":
                    if previous is None: self.env.pop(n.value,None)
                    else: self.env[n.value] = previous
                    if hides: del self.hidden[n.value]
                    if site is not None: self.moved[n.value]=site
                if len(self.ended)!=loop.mark and not diverges(n.attrs["body"]): self.next_iteration(loop)
                self.loops.pop(); self.labels.pop(); self.after_loop(loop,n)
            elif n.kind=="unsafe": self.block(n.attrs["body"])
            elif n.kind=="with": self.expr(n.children[0],self.owned(n.children[0])); self.block(n.attrs["body"])
        if len(self.env)!=len(before):  # Names are only added inside a block, so equal sizes mean none is new.
            new=set(self.env)-before
            if self.must_consume is not None and not diverges(body):
                self.implicit(body[-1] if body else None,new,"the end of its scope")
            for name in new: self.env.pop(name)
        for name in shadowed: self.env[name]=initial[name]
        for name in (self.discharged-old_discharged)&before:
            ty,_,borrowed=self.env[name]; self.env[name]=(ty,False,borrowed)
        self.deferred=old_deferred; self.discharged=old_discharged
    def check(self):
        self.warnings=[]; self.known_affine={}
        for fn in self.ir.functions.values():
            if fn.value in self.ir.imported: continue
            if (self.analysis_reuse is not None
                    and self.analysis_reuse.skip_ownership(fn, self.ir)):
                continue
            if self.analysis_reuse is not None:
                self.analysis_reuse.ownership_checks += 1
            self.env={p.value:(p.attrs["type"],True,p.attrs["mutable"] or p.attrs.get("readonly", False)) for p in fn.attrs["params"]}
            self.loops=[]; self.labels=[]; self.deferred=set(); self.discharged=set(); self.pending=[]; self.protecting=[]; self.ended=[]; self.repeats=False; self.hidden={}
            self.moved={}; self.renewed=set()
            self.declared={p.value:p for p in fn.attrs["params"]}
            self.block(fn.children)
            if self.must_consume is not None and not diverges(fn.children):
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
