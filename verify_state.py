"""Verify typestate for sticky allocation (docs/STICKY-ALLOC-DESIGN.md, slice 1).

Each container place (a local, a parameter, or a record field path) is
verified, may be unverified, or poisoned. A sticky write leaves it possibly
unverified; a read requires it verified. Summaries per mut container parameter
(needs verified at entry, state at normal return) are solved over the call
graph from the optimistic end, so recursion alone never makes a place unverified. The analysis runs only under Checker.sticky_verify and changes no
lowering: a program that uses a sticky form is checked and then stopped (E289).
"""
from frontend import Checker, Fault, TYPE_OPERAND_POSITIONS
from liveness import expression_children

V, ENTRY, U, P = 0, 1, 2, 3
STICKY_WRITES = {"buffer_push", "slab_push"}
RESETS = {"slab_clear"}
HEADER_READS = {"buffer_capacity"}
VERIFIES = {"buffer_verify", "slab_verify"}


class VerifyStates:
    def __init__(self, ir):
        self.ir = ir
        self.info = ir.binding_info
        self.needs = {name: set() for name in ir.functions}
        self.exits = {name: {} for name in ir.functions}
        self.errors = {name: {} for name in ir.functions}
        self.enforce = False
        self.sticky_seen = None
        self._has = {}

    def fail(self, code, message, node, hint=""):
        raise Fault(code, message, node.token, hint)

    def has_container(self, ty):
        if ty is None or ty.size == "id": return False
        if ty.name == "buffer": return True
        if ty.elem is not None: return self.has_container(ty.elem)
        if ty.name not in self.ir.records: return False
        if ty.name not in self._has:
            self._has[ty.name] = False
            self._has[ty.name] = any(self.has_container(f.attrs.get("type")) for f in self.ir.records[ty.name].children)
        return self._has[ty.name]

    def paths(self, ty, seen=()):
        """Field paths of the containers a value of this type holds directly."""
        if ty is None: return []
        if ty.name == "buffer": return [()]
        if ty.name in self.ir.records and ty.name not in seen:
            return [(f.value,) + path for f in self.ir.records[ty.name].children
                    for path in self.paths(f.attrs.get("type"), seen + (ty.name,))]
        return []

    def place(self, node):
        while node.kind == "deref" or (node.kind == "prefix" and node.value in {"mut", "ref"}):
            node = node.children[0]
        if node.kind == "name":
            identity = node.attrs.get("binding")
            if identity is None or identity in self.opaque: return None
            return self.alias.get(identity, (identity, ()))
        if node.kind == "member":
            base = self.place(node.children[0])
            return None if base is None else (base[0], base[1] + (node.value,))
        return None

    @staticmethod
    def overlaps(left, right):
        if left[0] != right[0]: return False
        size = min(len(left[1]), len(right[1]))
        return left[1][:size] == right[1][:size]

    def entries(self, place):
        return [entry for entry in self.state if self.overlaps(entry, place)]

    def get(self, place):
        return max((self.state[entry] for entry in self.entries(place)), default=V)

    def label(self, place):
        return ".".join((self.info[place[0]]["name"],) + place[1])

    def verify_call(self, place):
        ty = self.info[place[0]]["type"]
        for name in place[1]:
            ty = next((f.attrs["type"] for f in self.ir.records[ty.name].children if f.value == name), None) if ty is not None and ty.name in self.ir.records else None
        return f"{'slab_verify' if ty is not None and ty.size == 'slab' else 'buffer_verify'}({self.label(place)})"

    def error_exit(self):
        """A try may leave here: defers run, and mut parameters keep this state."""
        self.run_defers(self.defers, restore=True)
        for identity, index, path in self.parameters:
            level = min(self.get((identity, path)), U)
            if level > self.error.get((index, path), V): self.error[(index, path)] = level

    def poisoned(self, place, node):
        if self.enforce:
            self.fail("E284", f"'{self.label(place)}' is poisoned: its verify failed, so only a drop or a reset is allowed", node)

    def require(self, place, node, code="E280"):
        """A read: every container under the place must be verified."""
        if place is None: return
        for entry in self.entries(place):
            level = self.state[entry]
            if level == ENTRY:
                need = (self.info[entry[0]]["parameter"], entry[1])
                if need not in self.needs[self.name]:
                    self.needs[self.name].add(need)
                    self.changed = True
            elif level == P:
                self.poisoned(entry, node)
            elif level == U and self.enforce:
                cause = self.cause.get(entry)
                where = f" (written at line {cause.token.line})" if cause is not None else ""
                text = {"E280": "may be unverified here: its writes may have been dropped",
                        "E281": "may be unverified, but the callee reads it before verifying",
                        "E282": "may be unverified and cannot be returned, stored or moved into storage"}[code]
                self.fail(code, f"'{self.label(entry)}' {text}{where}", node,
                          f"Insert 'try {self.verify_call(entry)}' before this line.")

    def untracked(self, node):
        if self.enforce:
            self.fail("E282", "A sticky write or verify needs a container named by a parameter, an owning local or a field path of one", node)

    def write(self, place, node):
        if place is None: return self.untracked(node)
        for entry in self.entries(place) or [place]:
            if self.state.get(entry, V) == P: return self.poisoned(entry, node)
            self.state[entry] = U
            self.cause[entry] = node

    def carry(self, target, ty, value):
        """Bind or assign a container value: a move carries the state."""
        source = self.place(value.children[0]) if value.kind == "prefix" and value.value == "move" else None
        if source is None:
            self.expr(value)
            for path in self.paths(ty):
                self.state.pop((target[0], target[1] + path), None)
            return
        for path in self.paths(ty):
            origin = (source[0], source[1] + path)
            level = self.get(origin)
            if level == ENTRY:
                self.require(origin, value)
                level = V
            if level == P: self.poisoned(origin, value)
            destination = (target[0], target[1] + path)
            self.state[destination] = level
            if origin in self.cause: self.cause[destination] = self.cause[origin]
            for entry in self.entries(origin): del self.state[entry]

    def expr(self, node):
        kind = node.kind
        ty = node.attrs.get("resolved")
        if kind in {"name", "member"}:
            place = self.place(node)
            if place is not None:
                if self.has_container(ty): self.require(place, node)
                elif self.get(place) == P: self.poisoned(place, node)
            elif kind == "member": self.expr(node.children[0])
            return
        if kind in {"index", "slice"}:
            base = node.children[0]
            place = self.place(base) if self.has_container(base.attrs.get("resolved")) else None
            if place is not None: self.require(place, node)
            else: self.expr(base)
            for child in node.children[1:]: self.expr(child)
            return
        if kind == "prefix" and node.value == "move":
            place = self.place(node.children[0])
            if place is None or not self.has_container(ty or node.children[0].attrs.get("resolved")):
                return self.expr(node.children[0])
            self.require(place, node, "E282")
            for entry in self.entries(place): del self.state[entry]
            return
        if kind == "prefix" and node.value == "try":
            child = node.children[0]
            if child.kind == "call": self.call(child, "try")
            else:
                self.expr(child)
                self.error_exit()
            return
        if kind == "binary" and node.value == "catch" and node.children[0].kind == "call":
            return self.call(node.children[0], "catch", node.children[1])
        if kind == "call":
            return self.call(node, None)
        for child in expression_children(node):
            self.expr(child)

    def call(self, node, mode, fallback=None):
        name, arguments = self.ir.call_parts(node)
        function = self.ir.functions.get(name)
        sticky = node.attrs.get("sticky")
        if sticky and name.startswith("slab_") and self.sticky_seen is None: self.sticky_seen = node
        if function is None and name in STICKY_WRITES:
            for argument in arguments[1:]: self.expr(argument)
            place = self.place(arguments[0])
            if sticky: self.write(place, node)
            elif place is not None and self.get(place) == P: self.poisoned(place, node)
        elif function is None and name in VERIFIES and sticky:
            place = self.place(arguments[0])
            if place is None: self.untracked(node)
            else:
                targets = self.entries(place) or [place]
                if any(self.state.get(entry, V) == P for entry in targets): self.poisoned(place, node)
                if mode is not None:
                    for entry in targets: self.state[entry] = P
                if mode == "try":
                    self.error_exit()
                    for entry in targets: del self.state[entry]
        elif function is None and name in RESETS:
            place = self.place(arguments[0])
            if place is not None:
                for entry in self.entries(place): del self.state[entry]
        elif function is None:
            type_index = 0 if name == "native_allocator" else TYPE_OPERAND_POSITIONS.get(name)
            for index, argument in enumerate(arguments):
                if index == type_index: continue
                place = self.place(argument) if name in HEADER_READS or (argument.kind == "prefix" and argument.value == "mut") else None
                if place is None: self.expr(argument)
                elif name in HEADER_READS:
                    if self.get(place) == P: self.poisoned(place, argument)
                else: self.require(place, argument)
        else:
            effects = []
            for index, argument in enumerate(arguments):
                if not (argument.kind == "prefix" and argument.value == "mut"):
                    self.expr(argument)
                    continue
                inner = argument.children[0]
                ty = inner.attrs.get("resolved")
                place = self.place(inner)
                if not self.has_container(ty): self.expr(inner)
                elif place is None:
                    self.expr(inner)
                    if any(max(self.exits[name].get((index, path), V), self.errors[name].get((index, path), V)) >= U for path in self.paths(ty)): self.untracked(argument)
                else:
                    for path in self.paths(ty):
                        actual = (place[0], place[1] + path)
                        if self.get(actual) == P: self.poisoned(actual, argument)
                        if (index, path) in self.needs[name]: self.require(actual, argument, "E281")
                        effects.append((actual, (index, path)))
            def apply(failed):
                for actual, entry in effects:
                    level = self.errors[name].get(entry, V) if failed else self.exits[name].get(entry, V)
                    if mode == "catch": level = max(level, self.errors[name].get(entry, V))
                    if level == V and not failed and mode != "catch": self.state.pop(actual, None)
                    elif level >= U and self.state.get(actual, V) != P:
                        self.state[actual] = U
                        self.cause[actual] = node
            if mode == "try":
                saved = dict(self.state)
                apply(True)
                self.error_exit()
                self.state = saved
            apply(False)
            return self.expr(fallback) if mode == "catch" else None
        if mode == "try" and not (name in VERIFIES and sticky): self.error_exit()
        if mode == "catch": self.expr(fallback)

    def store_target(self, node):
        while node.kind in {"member", "index", "enum_borrow", "deref"}:
            base = node.children[0]
            if node.kind == "index":
                for child in node.children[1:]: self.expr(child)
                place = self.place(base) if self.has_container(base.attrs.get("resolved")) else None
                if place is not None:
                    # An indexed store cannot record a failure, so it keeps the state.
                    if self.get(place) == P: self.poisoned(place, node)
                    return
            node = base
        place = self.place(node)
        if place is not None and self.get(place) == P: self.poisoned(place, node)

    @staticmethod
    def join(left, right):
        return {entry: max(left.get(entry, V), right.get(entry, V)) for entry in left.keys() | right.keys()
                if max(left.get(entry, V), right.get(entry, V)) != V}

    def run_defers(self, defers, restore=False):
        saved = dict(self.state)
        for node in reversed(defers):
            for child in node.children: self.expr(child)
        if restore: self.state = saved

    def record_exit(self, node):
        for identity, index, path in self.parameters:
            level = self.get((identity, path))
            if self.exported and level != V and self.enforce:
                self.fail("E283", f"Exported function leaves '{self.label((identity, path))}' unverified: a foreign caller is unchecked", node,
                          f"Insert 'try {self.verify_call((identity, path))}' before returning.")
            self.exit[(index, path)] = max(self.exit.get((index, path), V), min(level, U))

    def loop(self, node):
        self.jumps.append({})
        self.expr(node.children[0])
        if node.kind == "for" and self.has_container(self.info[node.attrs["binding"]]["type"]):
            self.opaque.add(node.attrs["binding"])
        self.block(node.attrs["body"])
        self.state = self.join(self.state, self.jumps.pop())

    def statement(self, node):
        """Check one statement; true when control never continues past it."""
        kind = node.kind
        if kind == "bind":
            identity, ty, value = node.attrs["binding"], node.attrs["resolved"], node.children[0]
            source = self.place(value)
            if (node.attrs.get("alias_mutable") or node.attrs.get("borrow_alias")) and self.has_container(ty):
                # An alias shares its target's state; one into untracked storage has no place.
                if source is not None: self.alias[identity] = source
                else:
                    self.expr(value)
                    self.opaque.add(identity)
            else: self.carry((identity, ()), ty, value)
        elif kind == "assign":
            left, right = node.children
            target = self.place(left)
            if node.value not in (None, "="):
                self.expr(left); self.expr(right)
            elif target is not None and self.has_container(left.attrs.get("resolved")):
                self.carry(target, left.attrs.get("resolved"), right)
            else:
                self.expr(right)
                self.store_target(left)
        elif kind == "return":
            if node.children:
                value = node.children[0]
                place = self.place(value)
                if place is not None and self.has_container(value.attrs.get("resolved")): self.require(place, value, "E282")
                else: self.expr(value)
            self.run_defers(self.defers)
            self.record_exit(node)
            return True
        elif kind in {"break", "continue"}:
            self.run_defers(self.defers, restore=True)
            if self.jumps: self.jumps[-1] = self.join(self.jumps[-1], self.state)
            return True
        elif kind == "if":
            self.expr(node.children[0])
            start = dict(self.state)
            first = self.block(node.attrs["body"])
            taken, self.state = self.state, start
            second = self.block(node.attrs.get("else") or [])
            if first and second: return True
            if second: self.state = taken
            elif not first: self.state = self.join(taken, self.state)
        elif kind in {"for", "while"}:
            enforce, self.enforce = self.enforce, False
            head = dict(self.state)
            while True:
                self.state = dict(head)
                self.loop(node)
                merged = self.join(head, self.state)
                if merged == head: break
                head = merged
            self.enforce = enforce
            self.state = dict(head)
            self.loop(node)
            self.state = self.join(head, self.state)
        elif kind == "defer":
            self.defers.append(node)
        else:
            for child in node.children: self.expr(child)
            bodies = [node.attrs[key] for key in ("body", "else") if node.attrs.get(key) is not None]
            if len(bodies) == 1: return self.block(bodies[0])
            if bodies:
                start, merged, diverged = dict(self.state), None, True
                for body in bodies:
                    self.state = dict(start)
                    if not self.block(body):
                        merged = self.state if merged is None else self.join(merged, self.state)
                        diverged = False
                if diverged: return True
                self.state = merged
        return False

    def block(self, body):
        mark = len(self.defers)
        diverged = False
        for node in body:
            if self.statement(node):
                diverged = True
                break
        if not diverged: self.run_defers(self.defers[mark:])
        del self.defers[mark:]
        return diverged

    def analyze(self, name, function):
        self.name = name
        self.opaque = set()
        self.state, self.cause, self.alias, self.defers, self.jumps, self.exit, self.error = {}, {}, {}, [], [], {}, {}
        exports = getattr(self.ir, "exports", None) or {}
        self.exported = bool(function.attrs.get("export") or name in exports or name in exports.values())
        self.parameters = []
        for index, parameter in enumerate(function.attrs["params"]):
            identity = parameter.attrs["binding"]
            if not self.info[identity]["mutable"]: continue
            for path in self.paths(parameter.attrs["type"]):
                self.parameters.append((identity, index, path))
                if not self.exported: self.state[(identity, path)] = ENTRY
        if not self.block(function.children): self.record_exit(function)
        if self.exit != self.exits[name] or self.error != self.errors[name]:
            self.exits[name], self.errors[name] = self.exit, self.error
            self.changed = True

    def run(self):
        while True:
            self.changed = False
            for name, function in self.ir.functions.items():
                self.analyze(name, function)
            if not self.changed: break
        self.enforce = True
        for name, function in self.ir.functions.items():
            self.analyze(name, function)
        if self.changed:
            raise AssertionError("verify summaries changed while enforcing")


def analyze_verify(ir):
    """Check the verify typestate; a no-op unless the sticky forms are enabled."""
    if not Checker.sticky_verify: return
    states = VerifyStates(ir)
    states.run()
    if states.sticky_seen is not None:
        raise Fault("E289", "Sticky slab operations are checked but not lowered yet", states.sticky_seen.token,
                    "The verify typestate accepted this program; slab_push needs the scratch element of slice 7.")
