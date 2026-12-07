"""Typed, monomorphized structured IR shared by execution and code generation.

This deliberately keeps structured control flow. Every call is resolved, generic
arguments disappear, and every value has a concrete type. C emission subsequently
materializes expression temporaries to enforce left-to-right evaluation.
"""
from dataclasses import dataclass, field
import copy
import affine
from collections import deque
from frontend import Node, Ty, VOID, Fault, Checker, NUMBERS, TYPE_OPERAND_POSITIONS, borrowed_type, native_only_feature_token

@dataclass
class ProgramIR:
    functions: dict = field(default_factory=dict)
    foreign_functions: dict = field(default_factory=dict)
    native_providers: dict = field(default_factory=dict)
    records: dict = field(default_factory=dict)
    contexts: dict = field(default_factory=dict)
    tests: list = field(default_factory=list)
    exports: dict = field(default_factory=dict)
    program: Node | None = None
    binding_info: dict = field(default_factory=dict)
    analysis_stats: dict = field(default_factory=dict)
    source_native_only_token: object | None = None

    @staticmethod
    def call_parts(node):
        return node.children[0].value, node.children[1:]

    def dump(self):
        result = {"format": "unified.typed-ir.v2", "exports": self.exports, "analysis": self.analysis_stats,
                "records": [n.dump() for n in self.records.values()],
                "functions": [n.dump() for n in self.functions.values()],
                "tests": [n.value for n in self.tests]}
        if self.foreign_functions:
            result["foreign_functions"] = [n.dump() for n in self.foreign_functions.values()]
        if self.native_providers:
            result["native_providers"] = [n.dump() for n in self.native_providers.values()]
        return result

class Lowerer:
    def __init__(self, checker):
        self.checker = checker
        self.data = checker.data.fork()
        self.ir = ProgramIR(native_providers=copy.deepcopy(checker.native_providers), records=copy.deepcopy(checker.records), contexts=copy.deepcopy(checker.contexts))
        # Generic definitions may disappear during specialization. Preserve their
        # target restrictions before erasing source declarations and bodies.
        self.ir.source_native_only_token = native_only_feature_token(checker.program)
        if hasattr(checker, "source_inputs"):
            self.ir.source_inputs = dict(checker.source_inputs)
        self.pending = deque()
        self.specializations = {}
        self.specialization_sites = {}
        self.active_instantiation = None

    def subst(self, value, mapping):
        if isinstance(value, Ty):
            if value.name in mapping: return mapping[value.name]
            # Concrete atomic types are immutable and have no children, affine
            # length or application to substitute/resolve. Reuse them rather
            # than allocating another identical Ty for every IR annotation.
            if value.elem is None and value.size is None and not value.args:
                return value
            size = value.size
            if isinstance(size, affine.Affine):
                size = affine.concrete(size.substitute(mapping,self.token),self.token,affine.MAX_ARRAY)
            ty = Ty(value.name, self.subst(value.elem, mapping), size,
                    tuple(self.subst(argument, mapping) for argument in value.args))
            return self.data.resolve(ty, Node("type_use", self.token), {}, frozenset()) if ty.args else ty
        if isinstance(value, list): return [self.subst(v, mapping) for v in value]
        if isinstance(value, dict): return {k: self.subst(v, mapping) for k, v in value.items()}
        return value

    def specialize(self, name, mapping, site=None):
        original = self.checker.functions[name]
        identity = (name,tuple((p.value,mapping[p.value]) for p in original.attrs["params"] if p.attrs["comptime"]))
        if identity in self.specializations: return self.specializations[identity]
        if mapping and sum(bool(k[1]) for k in self.specializations) >= affine.MAX_SPECIALIZATIONS:
            raise Fault("E183", "Module exceeds 256 compile-time specializations", original.token)
        key = name
        if mapping:
            key = name + "__ct_" + str(len(self.specializations))
            while key in self.checker.functions or key in self.ir.functions: key += "_"
        self.specializations[identity] = key
        if mapping and site is not None: self.specialization_sites[key] = site
        integer_names = {p.value for p in original.attrs["params"] if p.attrs["comptime"] and p.attrs["type"] == Ty("usize")}
        for condition in affine.constraints(original.attrs.get("constraints", []),integer_names):
            required = condition.substitute(mapping,original.token)
            if required.terms or required.constant < 0: raise Fault("E182", "Unsatisfied compile-time constraint", original.token)
        fn = copy.deepcopy(original)
        fn.value = key
        fn.attrs["params"] = [p for p in fn.attrs["params"] if not p.attrs["comptime"]]
        fn.attrs["constraints"] = []
        self.ir.functions[key] = fn
        self.pending.append((fn, mapping))
        return key

    def node(self, n, mapping):
        self.token = n.token
        if n.kind == "name" and type(mapping.get(n.value)) is int:
            value = mapping[n.value]
            n.kind = "cast"; n.value = None
            n.children = [Node("literal",n.token,value)]
            n.attrs = {"type":Ty("usize")}
            return
        n.attrs = self.subst(n.attrs, mapping)
        if n.kind == "call" and "key_policy_operation" in n.attrs:
            from key_policies import lower_call
            try:
                lower_call(n, self.ir.records)
            except Fault as error:
                if self.active_instantiation is None: raise
                d = error.diagnostic
                raise Fault(d.code, d.message, self.active_instantiation,
                            f"While specializing key policy at {n.token.file}:{n.token.line}") from None
        if n.kind == "destructure":
            for binding in n.attrs["bindings"]: binding.attrs = self.subst(binding.attrs, mapping)
        if n.kind == "record" and "instance_type" in n.attrs:
            n.value = n.attrs.pop("instance_type").name
        if n.kind == "arm" and "enum_type" in n.attrs:
            n.attrs["enum"] = n.attrs.pop("enum_type").name
        if n.kind == "call" and "enum_constructor" in n.attrs:
            n.kind = "variant"
            owner = n.attrs.pop("enum_constructor")
            n.attrs["type"] = owner if isinstance(owner, Ty) else Ty(owner)
            n.children = n.children[1:]
            for child in n.children: self.node(child,mapping)
            return
        if n.kind == "call":
            name, args = self.checker.call_parts(n)
            n.attrs.pop("force_ufcs", None)
            if name in self.checker.functions and not self.checker.functions[name].attrs.get("foreign"):
                params = self.checker.functions[name].attrs["params"]
                bindings = {}
                for p,a in zip(params,args):
                    if not p.attrs["comptime"]: continue
                    if p.attrs["type"] == Ty("Type"):
                        bindings[p.value] = self.subst(a.attrs["comptime_type"], mapping)
                    else: bindings[p.value] = affine.concrete(affine.expression(a).substitute(mapping,a.token),a.token)
                name = self.specialize(name, bindings, self.active_instantiation or n.token)
                injections = n.attrs.get("allocator_injections", {})
                if injections:
                    n.attrs["allocator_injections"] = {new_index: injections[old_index]
                        for new_index, old_index in enumerate(i for i, p in enumerate(params) if not p.attrs["comptime"])
                        if old_index in injections}
                args = [a for p, a in zip(params, args) if not p.attrs["comptime"]]
            n.children = [Node("name", n.token, name), *args]
            n.attrs["callee"] = name
            for i, a in enumerate(args):
                if i == TYPE_OPERAND_POSITIONS.get(name):
                    element = self.subst(a.attrs.pop("comptime_type", Ty(a.value)), mapping)
                    a.value = element.name
                    # Structural elements (Buffer, array, applied data) lose their shape in a name.
                    if element.elem is not None or element.args: a.attrs["comptime_type"] = element
                elif name != "native_allocator": self.node(a, mapping)
            return
        for c in n.children: self.node(c, mapping)
        for key in ("body", "else", "params", "arms"):
            for c in n.attrs.get(key, []): self.node(c, mapping)
        for c in n.attrs.get("fields", {}).values(): self.node(c, mapping)

    def lower(self):
        from compiler_profile import phase
        symbols = {node.attrs["c_symbol"]: ("provider", node) for node in self.ir.native_providers.values()}
        with phase("specialization"):
            for name, fn in self.checker.functions.items():
                if fn.attrs.get("foreign"):
                    symbol = fn.attrs["c_symbol"]
                    signature = (tuple(p.attrs["type"] for p in fn.attrs["params"]), fn.attrs["return"])
                    if symbol in symbols and symbols[symbol][0] != signature:
                        old = symbols[symbol][1]
                        raise Fault("E210", f"Conflicting declarations for C symbol {symbol}", fn.token,
                                    f"Previous declaration at {old.token.file}:{old.token.line}")
                    symbols[symbol] = (signature, fn)
                    self.ir.foreign_functions[name] = copy.deepcopy(fn)
                    continue
                if not any(p.attrs["comptime"] for p in fn.attrs["params"]):
                    self.specialize(name, {})
                    if fn.attrs.get("export"):
                        if any(p.attrs.get("readonly") or borrowed_type(p.attrs["type"]) for p in fn.attrs["params"]) or borrowed_type(fn.attrs["return"]):
                            raise Fault("E172", "Public borrowed parameters/results require a scalar adapter", fn.token)
                        self.ir.exports[fn.attrs.get("public_name", name)] = name
            for i, test in enumerate(n for n in self.checker.program.children if n.kind == "test"):
                fn = copy.deepcopy(test)
                fn.kind = "fn"
                fn.attrs.update({"params": [], "return": VOID, "using": None, "test_name": test.value})
                fn.value = f"__test_{i}"
                self.ir.functions[fn.value] = fn
                self.ir.tests.append(fn)
                self.pending.append((fn, {}))
            while self.pending:
                fn, mapping = self.pending.popleft()
                self.active_instantiation = self.specialization_sites.get(fn.value)
                self.node(fn, mapping)
        # Recheck the concrete specializations, including operators whose legality
        # depends on T (e.g. modulo is invalid for a floating-point instantiation).
        self.ir.records.update(self.data.concrete)
        program = Node("program", self.checker.program.token,
                       children=[*self.ir.records.values(), *self.ir.native_providers.values(), *self.ir.foreign_functions.values(), *self.ir.functions.values()])
        if self.data.concrete:
            self.data.check_storage_depth(program)
        checked = Checker(program)
        with phase("specialization checking"):
            errors = checked.check()
        if errors:
            d = errors[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        for ty, node in self.data.checked_arguments:
            checked.valid_type(ty, node)
        from enum_lowering import lower_matches
        lower_matches(self.ir)
        from ownership import check_ownership, owns
        for context in self.ir.contexts.values():
            if owns(Ty(context.value),self.ir.records):
                raise Fault("E122", "Contexts cannot own heap buffers in v0.1; pass buffers explicitly",context.token)
        with phase("ownership"):
            check_ownership(self.ir)
        import math
        def validate_literal(node,negative=False):
            if node.kind=="prefix" and node.value=="-" and node.children[0].kind=="literal":
                child=node.children[0]
                signed=copy.copy(child); signed.value=-child.value; signed.attrs=dict(child.attrs); signed.attrs["resolved"]=node.attrs["resolved"]
                validate_literal(signed)
                return
            if node.kind=="literal" and type(node.value) in {int,float}:
                ty=node.attrs["resolved"]
                if ty.name in NUMBERS and not ty.name.startswith("f"):
                    bits=64 if ty.name=="usize" else int(ty.name[1:])
                    low=-(1<<(bits-1)) if ty.name.startswith("i") else 0
                    high=(1<<(bits-(1 if ty.name.startswith("i") else 0)))-1
                    if not low<=node.value<=high: raise Fault("E103",f"Literal is outside {ty} range",node.token)
                elif not math.isfinite(float(node.value)): raise Fault("E103","Non-finite numeric literals are not supported",node.token)
            for c in node.children: validate_literal(c)
            for key in ("body","else"):
                for c in node.attrs.get(key,[]): validate_literal(c)
            for c in node.attrs.get("fields",{}).values(): validate_literal(c)
        for fn in self.ir.functions.values(): validate_literal(fn)
        from liveness import analyze_liveness, insert_last_use_drops
        from origins import analyze_origins
        with phase("liveness"):
            analyze_liveness(self.ir)
        with phase("origins"):
            analyze_origins(self.ir)
        from arena_provenance import analyze_arena_provenance, verify_arena_cleanup
        with phase("arena provenance"):
            analyze_arena_provenance(self.ir)
        with phase("drop insertion"):
            insert_last_use_drops(self.ir)
        with phase("cleanup verification"):
            verify_arena_cleanup(self.ir)
        if self.ir.native_providers:
            from native_callback_effects import analyze_native_callback_effects
            analyze_native_callback_effects(self.ir)
        self.ir.program = program
        from key_policies import validate_effects
        validate_effects(self.ir)
        from ir_verify import verify_ir
        with phase("IR verification"):
            verify_ir(self.ir)
        return self.ir

def lower(checker):
    from compiler_profile import phase
    with phase("lower"):
        return Lowerer(checker).lower()
