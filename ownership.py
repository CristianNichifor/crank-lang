"""Conservative affine ownership analysis for process-allocator-owned buffers.

No partial moves: a move consumes a complete local/parameter binding. Loops may
borrow owners but may not transfer an owner declared outside the loop. Branches
join with 'possibly moved'; later use requires a definitely live binding.
"""
from frontend import Ty, Fault, BUFFER_MUTATION_INTRINSICS, BYTEBUF_MUTATION_INTRINSICS, expression_children

def owns(ty, records):
    if ty.name in {"ref", "slice"} or ty.size == "id": return False  # An Id names its element type without holding one.
    if ty.name in {"buffer", "ByteBuf", "Arena", "NativeAllocator"}: return True
    if ty.elem: return owns(ty.elem,records)
    if ty.name in records: return any(owns(f.attrs["type"],records) for f in records[ty.name].children)
    return False

def affine(ty, records):
    """owns, plus host capability tokens: move-only values with no storage to free."""
    if ty.name in {"ref", "slice"}: return False
    if owns(ty, records): return True
    if ty.elem: return affine(ty.elem, records)
    declaration = records.get(ty.name)
    if declaration is None: return False
    if declaration.attrs.get("capability") and any(f.attrs.get("private") for f in declaration.children): return True
    return declaration.kind == "type" and any(affine(f.attrs["type"], records) for f in declaration.children)

class Ownership:
    def __init__(self, ir, analysis_reuse=None):
        self.ir=ir
        self.analysis_reuse=analysis_reuse
        self.env={}
        self.loops=[]
        self.deferred=set()
        self.protected=set()
    def roots(self,n):
        roots={n.value} if n.kind=="name" and n.value in self.env and affine(self.env[n.value][0],self.ir.records) else set()
        for c in expression_children(n): roots |= self.roots(c)
        return roots
    def fail(self,n,msg): raise Fault("E160",msg,n.token)
    def field_place(self,n):
        # A field path of a live local record; elements and borrowed views keep their owners.
        if n.kind!="member": return False
        while n.kind=="member": n=n.children[0]
        return n.kind=="name" and n.value in self.env and self.env[n.value][1] and not self.env[n.value][2]
    def owned(self,n): return affine(n.attrs.get("resolved",Ty("void")),self.ir.records)
    def expr(self,n,consume=False):
        k=n.kind
        if k=="name":
            if n.value in self.env:
                ty,live,borrowed=self.env[n.value]
                if not live: self.fail(n,f"Use of moved or possibly moved value {n.value!r}")
                if consume and affine(ty,self.ir.records): self.fail(n,f"Moving {n.value!r} requires 'move {n.value}'")
            return
        if k=="prefix" and n.value=="move":
            target=n.children[0]
            if target.kind!="name" or target.value not in self.env: self.fail(n,"Only complete local bindings may be moved; partial moves are not supported")
            name=target.value; ty,live,borrowed=self.env[name]
            if not affine(ty,self.ir.records):
                # A plain value is copied: the source stays live and unrestricted.
                if not live: self.fail(n,f"Use of moved or possibly moved value {name!r}")
                return
            if not consume: self.fail(n,"move is only valid where ownership is transferred")
            if not live: self.fail(n,f"Value {name!r} was already moved")
            if borrowed: self.fail(n,f"Cannot move borrowed binding {name!r}")
            if any(name in roots for roots in self.loops): self.fail(n,f"Cannot move outer owner {name!r} inside a loop")
            if name in self.protected: self.fail(n,f"Cannot move {name!r} while an earlier operand or destination still accesses it")
            if name in self.deferred: self.fail(n,f"Cannot move {name!r}; a deferred call still needs it")
            self.env[name]=(ty,False,borrowed)
            return
        if k == "deref":
            if consume and self.owned(n): self.fail(n, "Cannot consume a borrowed owner")
            self.expr(n.children[0]); return
        if k in {"member","index"}:
            if consume and self.owned(n): self.fail(n,"Partial moves of fields/elements are not supported; move the whole owner")
            for c in expression_children(n): self.expr(c)
            return
        if k=="call":
            name,args=self.ir.call_parts(n)
            fn=self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
            previous=set(self.protected)
            if fn:
                for p,a in zip(fn.attrs["params"],args):
                    if p.attrs.get("readonly"):
                        if self.owned(a) and a.kind not in {"name", "member", "index", "enum_borrow", "deref"}:
                            self.fail(a, "An owning ref argument requires stable storage, not a move or temporary")
                        self.expr(a, False)
                    elif p.attrs["mutable"]: self.expr(a.children[0])
                    else: self.expr(a,affine(p.attrs["type"],self.ir.records))
                    self.protected |= self.roots(a)
            elif name in BUFFER_MUTATION_INTRINSICS | BYTEBUF_MUTATION_INTRINSICS:
                place = args[0].children[0]
                self.expr(place)
                self.protected |= self.roots(place)
                for index, operand in enumerate(args[1:], 1):
                    self.expr(operand, consume=(name, index) in {("buffer_push", 1), ("buffer_replace", 2)})
            elif name == "bytebuf_into_bytes":
                self.expr(args[0], consume=True)
            else:
                for a in expression_children(n):
                    self.expr(a)
                    self.protected |= self.roots(a)
            self.protected=previous
            return
        if k in {"record","array","variant"}:
            for c in expression_children(n): self.expr(c,self.owned(c))
            return
        if k=="prefix" and n.value=="try":
            self.expr(n.children[0],self.owned(n.children[0])); return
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
        self.env={name:(ty,live and b.get(name,(ty,False,borrowed))[1],borrowed) for name,(ty,live,borrowed) in a.items()}
    def block(self,body):
        initial=dict(self.env); before=set(self.env); old_deferred=set(self.deferred)
        shadowed=set()
        for n in body:
            if n.kind=="bind":
                borrowed = n.attrs.get("borrow_alias", False)
                self.expr(n.children[0], not borrowed and affine(n.attrs["resolved"],self.ir.records))
                if n.value in self.env and affine(self.env[n.value][0],self.ir.records): self.fail(n,"Shadowing an owning binding is not supported")
                if n.value in self.env: shadowed.add(n.value)
                self.env[n.value]=(n.attrs["resolved"],True,borrowed)
            elif n.kind=="destructure":
                # The whole owner is consumed once; its fields become independent bindings.
                self.expr(n.children[0], n.attrs["owning"])
                for binding in n.attrs["bindings"]:
                    if binding.value in self.env and affine(self.env[binding.value][0],self.ir.records): self.fail(binding,"Shadowing an owning binding is not supported")
                    if binding.value in self.env: shadowed.add(binding.value)
                    self.env[binding.value]=(binding.attrs["resolved"],True,False)
            elif n.kind=="assign":
                self.expr(n.children[0])
                replaced=self.owned(n.children[0])
                if replaced:
                    if not self.field_place(n.children[0]) or n.value!="=": self.fail(n,"Replacing an owning binding is not supported; introduce a new binding")
                    # The new owner is evaluated first; the old one is destroyed once, then overwritten.
                    n.attrs["replaces_owner"]=True
                previous=set(self.protected)
                self.protected |= self.roots(n.children[0])
                self.expr(n.children[1],replaced)
                self.protected=previous
            elif n.kind=="return":
                for c in n.children: self.expr(c,self.owned(c))
            elif n.kind=="expr": self.expr(n.children[0],self.owned(n.children[0]))
            elif n.kind=="defer":
                old=dict(self.env); self.expr(n.children[0])
                if old!=self.env: self.fail(n,"Deferred calls may borrow owners but cannot move them")
                self.deferred |= self.roots(n.children[0])
            elif n.kind=="if":
                self.expr(n.children[0]); branch_initial=dict(self.env)
                self.block(n.attrs["body"]); yes=dict(self.env)
                self.env=dict(branch_initial); self.block(n.attrs["else"]); no=dict(self.env)
                self.join(yes,no)
            elif n.kind in {"for","while"}:
                # A condition/body may run repeatedly; neither may consume an outer owner.
                self.loops.append(set(self.env)); self.expr(n.children[0])
                if n.kind=="for":
                    element = n.children[0].attrs["resolved"].elem
                    borrowed = n.attrs.get("borrow_alias", False)
                    if not borrowed and affine(element,self.ir.records): self.fail(n,"Iteration over owning elements is not supported")
                    previous = self.env.get(n.value)
                    if borrowed and previous is not None and affine(previous[0],self.ir.records):
                        self.fail(n,"Shadowing an owning binding is not supported")
                    self.env[n.value]=(element,True,borrowed or n.attrs["mutable"])
                self.block(n.attrs["body"])
                if n.kind=="for":
                    if previous is None: self.env.pop(n.value,None)
                    else: self.env[n.value] = previous
                self.loops.pop()
            elif n.kind=="unsafe": self.block(n.attrs["body"])
            elif n.kind=="with": self.expr(n.children[0],self.owned(n.children[0])); self.block(n.attrs["body"])
        for name in set(self.env)-before: self.env.pop(name)
        for name in shadowed: self.env[name]=initial[name]
        self.deferred=old_deferred
    def check(self):
        for fn in self.ir.functions.values():
            if (self.analysis_reuse is not None
                    and self.analysis_reuse.skip_ownership(fn, self.ir)):
                continue
            if self.analysis_reuse is not None:
                self.analysis_reuse.ownership_checks += 1
            self.env={p.value:(p.attrs["type"],True,p.attrs["mutable"] or p.attrs.get("readonly", False)) for p in fn.attrs["params"]}
            self.loops=[]; self.deferred=set(); self.protected=set(); self.block(fn.children)

def check_ownership(ir, *, _analysis_reuse=None):
    if _analysis_reuse is not None:
        from incremental_functions import _Transaction
        if type(_analysis_reuse) is not _Transaction:
            raise TypeError("Analysis reuse requires the compiler's private transaction")
    Ownership(ir, _analysis_reuse).check()
