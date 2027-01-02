"""Typed, monomorphized structured IR shared by execution and code generation.

This deliberately keeps structured control flow. Every call is resolved, generic
arguments disappear, and every value has a concrete type. C emission subsequently
materializes expression temporaries to enforce left-to-right evaluation.
"""
from dataclasses import dataclass, field
from contextlib import contextmanager
import copy
import math
from crank_lang.semantics import affine
from collections import deque
from weakref import proxy
from crank_lang.frontend.frontend import Node, Token, Ty, VOID, Fault, Checker, clone_ast, TYPE_OPERAND_POSITIONS, native_only_feature_token, may_spell_native_only, RAW_POINTER_TYPES
from crank_lang.frontend.instance_chains import InstanceChains, release_owner
from crank_lang.frontend.generic_data import CONTENT_NAMES, _instance_number
from crank_lang.integer_types import INTEGER_RANGES
ADDRESS_WORD = Ty("usize")
_TYPE_PARAMETER = Ty("Type")


def _atomic_float_comparison(fn, element):
    """Match native and shared Wasm CAS in the sequential reference body."""
    from crank_lang.ir.pass_verify import nodes

    comparisons = [n for n in nodes(fn.children) if n.kind == "binary" and n.value == "=="]
    if len(comparisons) != 1:
        raise ValueError("base:atomic compare_exchange requires a single representation comparison")
    comparison, = comparisons
    intrinsic = element.name + "_to_bits"
    comparison.children = [
        Node("call", arg.token, children=[Node("name", arg.token, intrinsic), arg],
             attrs={"callee": intrinsic}) for arg in comparison.children
    ]


def _mentions_raw_pointer(ty):
    return ty is not None and (ty.name in RAW_POINTER_TYPES or _mentions_raw_pointer(ty.elem))

_OWNED_LOWERING_CONSUMED = "_ir_owned_lowering_consumed"
# Exact types Lowerer.subst returns unchanged: none is a Ty, list or dict.
_SUBST_UNCHANGED = frozenset((str, int, bool, float, type(None), Node))
# Attributes whose nodes Lowerer.node and _validate_literals descend into.
_LOWERED_NESTED_KEYS = frozenset(("body", "else", "params", "arms", "fields"))
# The only kinds Lowerer.node rewrites after substituting their attributes.
_LOWERED_REWRITTEN_KINDS = frozenset(("simd", "call", "static_table", "destructure", "arm", "record"))
_LITERAL_NESTED_KEYS = frozenset(("fields", "else", "body"))
# Values no pass changes in place: a copied template refers to the same ones.
_TEMPLATE_SHARED = frozenset((str, int, bool, float, type(None), Ty, affine.Affine))


class _NotATree(Exception):
    """A template that clone_ast has to copy: it repeats a container or holds an unknown value."""


def _copy_template(original, known_tree=False):
    """The tree clone_ast(original) returns for a generic function, or None.

    Every node, list, dict and token is new, and a token that several nodes
    hold stays one token. clone_ast also keeps a memo of every container, so
    that one reached twice stays one. Here a template that repeats a container
    or holds a value of another type is refused, before anything was changed.
    known_tree says that an earlier copy of the same template was not refused.
    """
    tokens = {}
    containers = []
    reached = containers.append

    def copy_value(value):
        kind = type(value)
        if kind in _TEMPLATE_SHARED: return value
        if kind is Node: return copy_node(value)
        if kind is Token: return copy_token(value)
        if kind is list:
            reached(id(value))
            return [copy_node(item) if type(item) is Node else copy_value(item) for item in value]
        if kind is dict:
            reached(id(value))
            for name in value:
                if type(name) not in _TEMPLATE_SHARED: raise _NotATree
            return {name: copy_value(item) for name, item in value.items()}
        if kind is tuple:
            for item in value:
                # A tuple is shared only when nothing in it can change.
                if copy_value(item) is not item: raise _NotATree
            return value
        raise _NotATree

    def copy_token(token):
        copied = tokens.get(id(token))
        if copied is None:
            if len(token.__dict__) != 7: raise _NotATree
            copied = tokens[id(token)] = Token(token.kind, token.text, token.start, token.end,
                                               token.line, token.col, token.file)
        return copied

    def copy_node(node):
        children, attrs, token = node.children, node.attrs, node.token
        if not known_tree:
            if (type(children) is not list or type(attrs) is not dict or len(node.__dict__) != 5
                    or type(node.value) not in _TEMPLATE_SHARED or type(token) is not Token):
                raise _NotATree
            reached(id(node)); reached(id(children)); reached(id(attrs))
        copied = attrs.copy()
        for name, value in attrs.items():
            if type(value) not in _TEMPLATE_SHARED: copied[name] = copy_value(value)
        return Node(node.kind, tokens.get(id(token)) or copy_token(token), node.value,
                    [copy_node(child) if type(child) is Node else copy_value(child) for child in children]
                    if children else [], copied)

    try: result = copy_node(original)
    except _NotATree: return None
    # These two reach themselves through their cells, and every token copied so far with them.
    finally: copy_node = copy_value = None
    return result if len(set(containers)) == len(containers) else None


def _validate_number(value, ty, token):
    bounds = INTEGER_RANGES.get(ty.name)
    if bounds is not None:
        if not bounds[0] <= value <= bounds[1]:
            raise Fault("E103", f"Literal is outside {ty} range", token)
    elif not math.isfinite(float(value)):
        raise Fault("E103", "Non-finite numeric literals are not supported", token)


def _validate_literals(function):
    # Preorder over children, body, else and fields, as the first failure reports.
    pending = [function]
    pop, extend = pending.pop, pending.extend
    while pending:
        node = pop()
        kind = node.kind
        if kind == "name" and not node.children:
            continue
        attrs = node.attrs
        if kind == "literal":
            value = node.value
            if type(value) is int or type(value) is float:
                _validate_number(value, attrs["resolved"], node.token)
        elif kind == "prefix" and node.value == "-" and node.children[0].kind == "literal":
            # The signed range belongs to the prefix. Check the value once,
            # at the operand token, without copying or modifying its syntax.
            child = node.children[0]
            value = -child.value
            if type(value) is int or type(value) is float:
                _validate_number(value, attrs["resolved"], child.token)
            continue
        # Most nodes carry only "resolved": one test replaces three lookups.
        if not _LITERAL_NESTED_KEYS.isdisjoint(attrs):
            if "fields" in attrs: extend(reversed(attrs["fields"].values()))
            if "else" in attrs: extend(reversed(attrs["else"]))
            if "body" in attrs: extend(reversed(attrs["body"]))
        children = node.children
        # Unary expressions and binary operators need no reverse iterator.
        if children:
            if len(children) == 1:
                pending.append(children[0])
            elif len(children) == 2:
                pending.append(children[1])
                pending.append(children[0])
            else:
                extend(reversed(children))


@dataclass(frozen=True)
class BorrowedDispatch:
    """Select a trait and plain record names for indirect borrowed calls."""
    trait: str
    records: tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.trait, str):
            raise TypeError("expected a trait name")
        if not self.trait:
            raise ValueError("expected a trait name")
        if not isinstance(self.records, tuple) or not all(isinstance(n, str) and n for n in self.records):
            raise TypeError("expected a tuple of record names")
        if not self.records or len(set(self.records)) != len(self.records):
            raise ValueError("expected distinct concrete record names")


@dataclass
class ProgramIR:
    functions: dict = field(default_factory=dict)
    foreign_functions: dict = field(default_factory=dict)
    native_providers: dict = field(default_factory=dict)
    records: dict = field(default_factory=dict)
    contexts: dict = field(default_factory=dict)
    tests: list = field(default_factory=list)
    program: Node | None = None
    binding_info: dict = field(default_factory=dict)
    analysis_stats: dict = field(default_factory=dict)
    moving_views: set = field(default_factory=set)  # functions with a mut rest: []T local, found by liveness.py
    task_functions: set = field(default_factory=set)  # functions with a pooled spawn, found by origins.py
    tokens_apart: dict = field(default_factory=dict)  # a function -> pairs of parameters that must show different host tokens (task_loans.py)
    arena_parameters: set = field(default_factory=set)  # functions whose callers decide which arenas a task holds
    source_native_only_token: object | None = None
    closure_environments: dict = field(default_factory=dict)  # closure signature -> its environment records
    c_library: str = "module"  # the prefix of the C names that module.h generates
    module_names: tuple = ()  # by module number, for names in emitted C (stable_names.py)
    module_files: dict = field(default_factory=dict)  # source file -> the name of its module
    made_names: dict = field(default_factory=dict)  # generated name -> what it was made from
    made_records: frozenset | None = None  # the records and enums that literals make, once a step left functions out (HostUses.made)
    imported: dict = field(default_factory=dict)  # function checked in its own module -> ImportedFunction (interface_facts.py)
    target_restricted_imports: dict = field(default_factory=dict)  # module -> import token for E209

    # Concrete marker evidence survives removal of trait declarations. Host
    # tokens need consumption on typed-error exits as well as normal exits.
    must_consume: frozenset = frozenset()
    must_close: frozenset = frozenset()

    @property
    def exports(self):
        """Symbol -> function of each export extern "C" fn, the functions that C and a Wasm host can call."""
        return {fn.attrs["c_export"]: name for name, fn in self.functions.items() if fn.attrs.get("c_export")}

    @staticmethod
    def call_parts(node):
        """(callee, arguments). A call through a fn value names a local, not a function, and a
        local of one module may be spelled like a function of another: no function has this name."""
        name = node.children[0].value
        return (f"fn value {name}" if "indirect" in node.attrs else name), node.children[1:]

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


@dataclass(frozen=True)
class _FunctionParameter:
    value: str
    type: Ty
    comptime: bool


@dataclass(frozen=True)
class _FunctionSignature:
    params: tuple[_FunctionParameter, ...]
    foreign: bool
    return_type: Ty
    # Whether a parameter is compile-time. Without one every call has the same
    # identity, binds nothing and keeps its arguments, so no call reads params.
    generic: bool = False
    comptime_names: tuple[str, ...] = field(init=False)

    def __post_init__(self):
        # Identity follows declaration order even when a replay supplies
        # bindings in another order. Scan the detached signature just once.
        names = tuple(p.value for p in self.params if p.comptime)
        object.__setattr__(self, "comptime_names", names)
        if names: object.__setattr__(self, "generic", True)


def _is_parameter(ty, mapping):
    """Whether ty is a type parameter, or storage of one: its Cleanup body is then chosen by the caller."""
    while isinstance(ty, Ty) and ty.name in {"buffer", "array", "error"} and not ty.args: ty = ty.elem
    return isinstance(ty, Ty) and ty.name in mapping and ty.elem is None and not ty.args


class Lowerer:
    # Whether node() is in a copied template, whose attribute dicts only this instance holds.
    _active_attrs_private = False
    _active_calls = None  # direct callees of one already checked body

    def __init__(self, checker, *, stable_bindings=False, _function_reuse=None,
                 _owned_entry=False, _observe=None):
        if type(stable_bindings) is not bool:
            raise TypeError("stable_bindings must be a boolean")
        if _function_reuse is not None:
            from crank_lang.incremental.incremental_functions import _Transaction
            if type(_function_reuse) is not _Transaction:
                raise TypeError("_function_reuse must be a compiler reuse transaction")
        consumed = getattr(checker, "__dict__", {}).get(_OWNED_LOWERING_CONSUMED, False)
        if consumed and not _owned_entry:
            raise RuntimeError("Checker was already consumed by owned lowering")
        if _owned_entry and not consumed:
            raise RuntimeError("Owned lowering entry requires a consumed checker")
        self.checker = checker
        self.stable_bindings = stable_bindings
        self._function_reuse = _function_reuse
        self._observe = _observe
        self.source_function_names = frozenset(checker.functions)
        self.function_signatures = {
            name: _FunctionSignature(
                tuple(_FunctionParameter(param.value, param.attrs["type"],
                                         param.attrs["comptime"])
                      for param in fn.attrs["params"]),
                bool(fn.attrs.get("foreign")),
                fn.attrs["return"],
            )
            for name, fn in checker.functions.items()
        }
        self._transfer_owned_functions = _owned_entry
        self.data = checker.data.fork()
        self.ir = ProgramIR(native_providers=clone_ast(checker.native_providers), records=clone_ast(checker.records), contexts=clone_ast(checker.contexts), c_library=checker.c_library, imported=checker.imported)
        if checker.target_restricted_imports:
            self.ir.target_restricted_imports = clone_ast(checker.target_restricted_imports)
        # Generic definitions may disappear during specialization. Preserve their
        # target restrictions before erasing source declarations and bodies.
        from crank_lang.support.compiler_profile import phase
        with phase("native evidence"):
            # A loader's checker holds the text of every module, bodies of imported ones aside.
            sources = getattr(checker, "source_inputs", None)
            # The check of one module knows the texts of the others, and says so itself.
            found = getattr(checker, "may_be_native_only", None)
            if found is None: found = not sources or checker.imported or may_spell_native_only(sources.values())
            if found:
                self.ir.source_native_only_token = native_only_feature_token(checker.program)
        if self._function_reuse is not None:
            # Reuse the producer's target-restriction evidence before any body
            # lookup or capture. Do not memoize a negative fact on mutable IR.
            self._function_reuse.disabled |= self.ir.source_native_only_token is not None
        if hasattr(checker, "source_inputs"):
            self.ir.source_inputs = dict(checker.source_inputs)
            self.ir.source_byte_digests = dict(getattr(checker, "source_byte_digests", {}))
            self.ir.lock_sha256 = getattr(checker, "lock_sha256", None)
            if getattr(checker, "c_inputs", ()): self.ir.c_inputs = checker.c_inputs
        # The roots that name a source file without its folder (module.ir.json, build.json).
        # Plain strings: the IR holds no Path (canonical IR fingerprints).
        folder = getattr(checker, "source_folder", None)
        self.ir.source_folder = None if folder is None else str(folder)
        self.ir.source_collections = tuple((name, str(root)) for name, root in getattr(checker, "source_collections", ()))
        if checker.module_names:
            for node in checker.program.children:
                if node.token.file not in self.ir.module_files and "module_id" in node.attrs:
                    self.ir.module_files[node.token.file] = checker.module_names[node.attrs["module_id"]]
        self.pending = deque()
        self.specializations = {}
        self._direct_arities = {}  # concrete calls registered before the module's bodies
        self.specialization_sites = {}
        self.chains = InstanceChains(self.data, self._spelled_function)
        self.active_instantiation = None
        self._faulty_copy = None  # the function in which the recheck of the copies found its first error
        self._active_source_function = None
        # Functions that call themselves, the only ones E712 examines.
        self._self_recursive = set()
        self._reuse_target_is_leaf = {}
        self._copied_templates = set()  # keys of instances made by _copy_template
        self._known_trees = set()  # id() of the templates it copied; the checker holds them
        self._active_function_keyed = None

    @property
    def erase_raw_pointers(self):
        """base:ptr erases Ptr/MutPtr to an address word; base:c keeps C pointers.

        A program with extern "C" functions passes pointers to C, so they keep
        their pointer type and the C backend spells them as C pointers. Mixing
        base:ptr storage with extern "C" in one program is not lowered yet.
        """
        cached = getattr(self, "_erase_raw_pointers", None)
        if cached is None:
            functions = getattr(self.checker, "functions", {})
            cached = not any(fn.attrs.get("foreign") for fn in functions.values())
            self._erase_raw_pointers = cached
        return cached
    def subst(self, value, mapping):
        if isinstance(value, Ty):
            if value.name in mapping: return mapping[value.name]
            if value.name in RAW_POINTER_TYPES and self.erase_raw_pointers:
                # Lowered storage: a raw pointer is a 64-bit address word.
                return ADDRESS_WORD
            # Concrete atomic types are immutable and have no children, affine
            # length or application to substitute/resolve. Reuse them rather
            # than allocating another identical Ty for every IR annotation.
            if value.elem is None and value.size is None and not value.args:
                return value
            size = value.size
            if isinstance(size, affine.Affine):
                size = size.substitute(mapping, self.token)
                if value.name != "@simd.Vector":
                    size = affine.concrete(size, self.token, affine.MAX_ARRAY)
            elem = self.subst(value.elem, mapping) if value.elem is not None else None
            # Preserve immutable wrappers around unchanged elements. Applied
            # types and vectors still need resolution at this use site.
            if type(value.args) is tuple and not value.args and value.name != "@simd.Vector":
                if type(value) is Ty and elem is value.elem and size is value.size:
                    return value
                return Ty(value.name, elem, size)
            ty = Ty(value.name, elem, size, tuple(self.subst(arg, mapping) for arg in value.args))
            return self.data.resolve(ty, Node("type_use", self.token), {}, frozenset()) if ty.args or ty.name == "@simd.Vector" else ty
        # A fresh container either way; only its Ty, list and dict members
        # can change, so the other members are kept without a call each.
        if isinstance(value, list):
            return [v if type(v) in _SUBST_UNCHANGED else self.subst(v, mapping) for v in value]
        if isinstance(value, dict):
            return {k: v if type(v) in _SUBST_UNCHANGED else self.subst(v, mapping) for k, v in value.items()}
        return value

    def _spelled_function(self, name):
        from crank_lang.frontend.closures import display
        lowered, source = self.ir.functions.get(name), self.checker.functions.get(name)
        if lowered is not None and "test_name" in lowered.attrs: return f'the test "{lowered.attrs["test_name"]}"'
        method = source is not None and (source.attrs.get("trait_impl") or source.attrs.get("trait_dispatch"))
        return f"{method[0]}.{method[1]}" if method else display(self.checker, name.split("__for_mut_")[0])

    def specialize(self, name, mapping, site=None):
        original = self.checker.functions[name]
        if name in self.checker.unreached: raise RuntimeError(f"{name} was left out of the check, but the program calls it")
        signature = self.function_signatures[name]
        names = signature.comptime_names
        if not names:
            arguments = ()
        elif len(names) == 1:
            parameter = names[0]
            arguments = ((parameter, mapping[parameter]),)
        else:
            arguments = tuple((parameter, mapping[parameter]) for parameter in names)
        identity = (name, arguments)
        key = self.specializations.get(identity)
        if key is not None:
            if CONTENT_NAMES[0] and mapping: self._note_request(key, False)
            if self._function_reuse is not None:
                self._record_reuse_recipe(original, mapping, site, key)
            return key
        key = name
        if mapping:
            key = name + "__ct_" + str(_instance_number(identity) if CONTENT_NAMES[0] else len(self.specializations))
            while key in self.source_function_names or key in self.ir.functions: key += "_"
        self.specializations[identity] = key
        if mapping and site is not None: self.specialization_sites[key] = site
        asking = self._active_source_function
        grows = bool(mapping) and self.chains.record(
            key, name, tuple(value for _, value in identity[1]),
            asking.value if asking is not None else None, site if self.active_instantiation is None else self.token)
        if CONTENT_NAMES[0] and mapping: self._note_request(key, grows)
        constraints = original.attrs.get("constraints")
        if constraints:
            integer_names = {param.value for param in signature.params
                             if param.comptime and param.type == Ty("usize")}
            for condition in affine.constraints(constraints, integer_names):
                required = condition.substitute(mapping, original.token)
                if required.terms or required.constant < 0:
                    raise Fault("E182", "Unsatisfied compile-time constraint", original.token)
        # A committed source replay is already the owned pre-concrete root.
        # Consume it before transfer eligibility can cause a discarded deep copy.
        replayed = (self._function_reuse.take_source_body(original)
                    if self._function_reuse is not None and self._transfer_owned_functions
                    and not mapping else None)
        if replayed is None or replayed is original:
            if replayed is original:
                fn = original
                if fn.token is self.checker.program.token:
                    # Preserve the normal detached function token without
                    # copying any part of the already validated body.
                    fn.token = copy.copy(fn.token)
            else:
                fn = (original if self._can_transfer_owned_function(original, signature, mapping)
                      else self._copy_function(original, mapping, key))
            self._attach_function_instance_id(fn, original, signature, mapping)
            fn.value = key
            if mapping:
                # The key numbers specializations in creation order; this
                # text names the instance by its function and compile-time
                # arguments, so C symbols derived from it survive unrelated
                # edits that add or remove other specializations.
                fn.attrs["specialization_identity"] = repr(identity)
            fn.attrs["params"] = [p for p, param in zip(fn.attrs["params"], signature.params)
                                   if not param.comptime]
            fn.attrs["constraints"] = []
        else:
            fn = replayed
        self.ir.functions[key] = fn
        if (self._function_reuse is None and not mapping
                and not signature.generic and not signature.foreign and not original.attrs.get("trait_dispatch")):
            # One concrete instance under the original name. No dispatch,
            # forwarding or incremental replay recipe is possible here.
            self._direct_arities[name] = len(signature.params)
        (self.pending.appendleft if grows else self.pending.append)(
            (fn, self._with_associated_types(original, mapping, site), replayed is not None))
        if self._function_reuse is not None:
            self._record_reuse_recipe(original, mapping, site, key)
        return key

    def _note_request(self, key, grows):
        """For incremental/program_join.py: which function asks for which copies, in the order of its body."""
        asking = self._active_source_function
        requests = self.ir.__dict__.setdefault("requests", {})
        requests.setdefault(None if asking is None else asking.value, []).append(key)
        if grows: self.ir.__dict__.setdefault("growing", set()).add(key)

    def _copy_function(self, original, mapping, key):
        if mapping and type(original) is Node:
            # Lowering an instance never writes to its template, so one check holds.
            copied = _copy_template(original, id(original) in self._known_trees)
            if copied is not None:
                self._known_trees.add(id(original))
                self._copied_templates.add(key)
                return copied
        return clone_ast(original)

    def _with_associated_types(self, original, mapping, site):
        """Bind T.Item of each bounded parameter to the type its impl fixes for this instance."""
        if not mapping or not original.attrs.get("bounds"): return mapping
        from crank_lang.frontend.traits import associated_binding, associated_types
        found = associated_types(self.checker, original, concrete_self=original.attrs.get("trait_default"))
        if not found: return mapping
        mapping = dict(mapping)
        for name, (param, trait, method, index, path) in found.items():
            actual, bindings = associated_binding(self.checker, mapping[param], trait, method, index, path,
                                                  site or original.token)
            mapping[name] = self.subst(actual, bindings)
        return mapping

    def _record_reuse_recipe(self, original, mapping, site, generated_name):
        if self._function_reuse is None or self._active_source_function is None:
            return
        attrs = original.attrs
        if not mapping:
            self._active_recipe_invalid = True
            return
        target_leaf = self._reuse_target_is_leaf.get(id(original))
        if target_leaf is None:
            target_leaf = not any(node.kind == "call" for node in self._source_nodes(original))
            self._reuse_target_is_leaf[id(original)] = target_leaf
        if not target_leaf:
            self._active_recipe_invalid = True
            return
        source_id = attrs.get("source_declaration_id")
        revisions = tuple(attrs.get(field) for field in (
            "source_signature_sha256", "source_body_sha256", "source_location_sha256"))
        if (source_id is None or any(type(value) is not str or len(value) != 64
                                     for value in revisions)):
            self._active_recipe_invalid = True
            return
        from crank_lang.incremental.semantic_identity import canonical_substitution
        ordered_mapping = tuple((key, copy.deepcopy(value)) for key, value in mapping.items())
        canonical = tuple((key, canonical_substitution(value, self.data))
                          for key, value in ordered_mapping)
        if any(value is None for _, value in canonical):
            self._active_recipe_invalid = True
            return
        recipe_key = (source_id, canonical)
        if recipe_key in self._active_recipe_keys:
            return
        self._active_recipe_keys.add(recipe_key)
        token = copy.deepcopy(site or self.token)
        self._active_recipe_list.append((source_id, revisions,
                                         ordered_mapping, canonical, token,
                                         generated_name))

    @staticmethod
    def _source_nodes(function):
        pending = [function]
        seen = set()
        while pending:
            node = pending.pop()
            if type(node) is not Node or id(node) in seen:
                continue
            seen.add(id(node))
            yield node
            pending.extend(node.children)
            for value in node.attrs.values():
                if type(value) is Node:
                    pending.append(value)
                elif type(value) in (list, tuple):
                    pending.extend(item for item in value if type(item) is Node)
                elif type(value) is dict:
                    pending.extend(item for item in value.values() if type(item) is Node)

    def _can_transfer_owned_function(self, fn, signature, mapping):
        # The same boundary GenericData applies when it hands the declaration
        # over: a concrete, non-foreign function without a capability whose
        # token is not the program root's. Parser declarations share no other
        # mutable state, so the signature's types do not affect ownership.
        return (self._transfer_owned_functions and not mapping
                and self.ir.source_native_only_token is None
                and type(fn) is Node and fn.kind in {"fn", "test"}
                and fn.token is not self.checker.program.token
                and not signature.foreign
                and not signature.comptime_names
                and not fn.attrs.get("constraints") and fn.attrs.get("using") is None)

    def _attach_function_instance_id(self, target, source, signature, mapping):
        source_id = source.attrs.get("source_declaration_id")
        if source_id is None:
            target.attrs.pop("function_instance_id", None)
            return
        from crank_lang.incremental.semantic_identity import function_instance_id
        identity = function_instance_id(
            source_id,
            tuple((param.value, param.comptime) for param in signature.params),
            mapping,
            data=self.data,
        )
        if identity is None:
            target.attrs.pop("function_instance_id", None)
        else:
            target.attrs["function_instance_id"] = identity

    def node(self, n, mapping):
        self.token = n.token
        kind, attrs = n.kind, n.attrs
        # Plain expressions often have exactly one annotation. A concrete
        # result does not imply concrete operands, but rules out nested
        # attribute lists. Dereferences still need the reuse check below.
        if (type(attrs) is dict and len(attrs) == 1 and kind != "deref"
                and kind not in _LOWERED_REWRITTEN_KINDS):
            ty = attrs.get("resolved")
            if (type(ty) is Ty and ty.elem is None and ty.size is None and not ty.args
                    and ty.name not in RAW_POINTER_TYPES
                    and (not mapping or ty.name not in mapping and (kind != "name" or n.value not in mapping))):
                if not self._active_attrs_private: n.attrs = attrs.copy()
                if n.children:
                    for child in n.children: self.node(child, mapping)
                return
        # A borrowed projection can consume a newly lowered call. Its
        # operand needs the concrete checker to restore the result type.
        if (kind == "deref" and self._function_reuse is not None
                and self._active_source_function is not None and n.children
                and (n.children[0].kind == "call" or n.children[0].attrs.get("resolved") is None)):
            self._function_reuse.needs_operand_types.add(self._active_source_function.value)
        if mapping and kind == "name" and type(mapping.get(n.value)) is int:
            value = mapping[n.value]
            n.kind = "cast"; n.value = None
            n.children = [Node("literal",n.token,value)]
            n.attrs = {"type":Ty("usize")}
            return
        # Only the code that chose T answers for its Cleanup body (semantics/host_uses.py).
        # Record that choice even when this module sees no Cleanup implementations.
        # An unrelated importer may bring one into the whole program.
        supplied = mapping and _is_parameter(
            attrs.get("type") if kind == "param" else attrs.get("resolved"), mapping)
        if type(attrs) is dict and kind != "simd":
            # Only the members that change are replaced, in a fresh dict: another
            # node may hold this one. A copied template needs no second dict.
            fresh = attrs if self._active_attrs_private else attrs.copy()
            for key, value in attrs.items():
                member = type(value)
                if member is Ty:
                    if (value.elem is None and value.size is None and not value.args
                            and value.name not in mapping and value.name not in RAW_POINTER_TYPES):
                        continue
                elif member in _SUBST_UNCHANGED:
                    continue
                changed = self.subst(value, mapping)
                if changed is not value: fresh[key] = changed
            if supplied: fresh["supplied_type"] = True
            n.attrs = attrs = fresh
            if kind not in _LOWERED_REWRITTEN_KINDS:
                for c in n.children: self.node(c, mapping)
                if _LOWERED_NESTED_KEYS.isdisjoint(attrs): return
                for key in ("body", "else", "params", "arms"):
                    for c in attrs.get(key, ()): self.node(c, mapping)
                for c in attrs.get("fields", {}).values(): self.node(c, mapping)
                return
        elif n.kind == "simd":
            # Shape metadata describes the lanes of the operation.
            shape = n.attrs.pop("simd_shape")
            size = affine.as_affine(shape.size).substitute(mapping, n.token)
            if size.terms:
                raise Fault("E385", "Vector lane count was not fully specialized", n.token)
            n.attrs = self.subst(n.attrs, mapping)
            n.attrs["simd_shape"] = Ty(shape.name, self.subst(shape.elem, mapping), size.constant)
            if isinstance(n.attrs.get("lane"), affine.Affine):
                lane = n.attrs["lane"].substitute(mapping, n.token)
                if lane.terms:
                    raise Fault("E386", "Vector lane index was not fully specialized", n.token)
                n.attrs["lane"] = lane.constant
            if supplied: n.attrs["supplied_type"] = True
        else:
            n.attrs = self.subst(n.attrs, mapping)
            if supplied: n.attrs["supplied_type"] = True
        if n.kind == "call" and "key_policy_operation" in n.attrs:
            from crank_lang.frontend.key_policies import lower_call
            try:
                lower_call(n, self.ir.records)
            except Fault as error:
                if self.active_instantiation is None: raise
                d = error.diagnostic
                raise Fault(d.code, d.message, self.active_instantiation,
                            f"While specializing key policy at {n.token.file}:{n.token.line}") from None
        if n.kind == "static_table" and n.attrs["static_table"].key is not None:
            n.attrs["static_table"].ty = n.attrs["resolved"]  # with the instance names of generic types
        if "bindings" in n.attrs and n.kind in {"destructure", "arm"}:
            for binding in n.attrs["bindings"]: binding.attrs = self.subst(binding.attrs, mapping)
        for named in n.attrs.get("alternatives", ()) if n.kind == "arm" else ():
            named.attrs = self.subst(named.attrs, mapping)
            for binding in named.attrs.get("bindings", ()): binding.attrs = self.subst(binding.attrs, mapping)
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
            if self._function_reuse is not None and self._active_source_function is not None:
                if self._active_function_keyed is None:
                    # The key reads only the signature and revisions, which no
                    # call changes. A function without one has no entry to refuse.
                    from crank_lang.incremental.incremental_functions import _key
                    self._active_function_keyed = _key(self._active_source_function) is not None
                if self._active_function_keyed:
                    self._function_reuse.prepare_generic_call(self._active_source_function, n, self)
            callee = n.children[0]
            indirect = "indirect" in n.attrs
            # Concrete calls retain every operand. Detach the list just once
            # to replace its head, without splitting and rejoining the tail.
            direct = (not indirect and callee.kind == "name"
                      and self._direct_arities.get(callee.value) == len(n.children) - 1
                      and not n.attrs.get("allocator_injections"))
            if direct:
                name = callee.value
                signature = None
            else:
                name, args = self.checker.call_parts(n)
                signature = None if indirect else self.function_signatures.get(name)
            if signature is not None and not signature.foreign:
                params = signature.params
                generic = signature.generic
                bindings = {}
                forwards = False
                if generic:
                    # Split arguments once, in source order. Forwarding depends
                    # on the supplied type names before substitution.
                    runtime = []
                    saw_type = False
                    all_forwarded = bool(mapping)
                    for param, a in zip(params, args):
                        if not param.comptime:
                            runtime.append(a)
                        elif param.type == _TYPE_PARAMETER:
                            ty = a.attrs["comptime_type"]
                            saw_type = True
                            if all_forwarded and (ty.name not in mapping or ty.elem is not None or ty.args):
                                all_forwarded = False
                            bindings[param.value] = self.subst(ty, mapping)
                        else:
                            size = affine.expression(a).substitute(mapping, a.token)
                            bindings[param.value] = affine.concrete(size, a.token)
                    args = runtime
                    forwards = saw_type and all_forwarded
                elif len(args) > len(params):
                    # As with zip above, discard arguments past the parameters.
                    del args[len(params):]
                dispatch = self.checker.functions[name].attrs.get("trait_dispatch") if name in self.checker.functions else None
                if dispatch:
                    # Static trait dispatch: the bounded call becomes a direct call to the impl.
                    from crank_lang.frontend.traits import dispatch_call
                    name, bindings = dispatch_call(self.checker, dispatch, bindings, self.active_instantiation or n.token)
                    if forwards: n.attrs["supplied"] = "type"
                elif forwards: n.attrs["forwards_types"] = True
                name = self.specialize(name, bindings, self.active_instantiation or n.token)
                injections = n.attrs.get("allocator_injections", {})
                if injections:
                    n.attrs["allocator_injections"] = {new_index: injections[old_index]
                        for new_index, old_index in enumerate(i for i, p in enumerate(params) if not p.comptime)
                        if old_index in injections}
            head = callee.attrs
            kept = {"names_top_level": True} if "names_top_level" in head else {}
            if indirect: kept["resolved"] = self.subst(head["resolved"], mapping)
            lowered = Node("name", n.token, name, attrs=kept)
            if direct:
                n.children = list(n.children)
                n.children[0] = lowered
                args = iter(n.children)
                next(args)
            else:
                n.children = [lowered, *args]
            # Only indirect calls need the special IR spelling. Avoid slicing
            # every direct call's arguments again just to recover the name.
            n.attrs["callee"] = self.ir.call_parts(n)[0] if indirect else name
            if not indirect and self._active_source_function is not None:
                if name == self._active_source_function.value: self._self_recursive.add(name)
                elif self._active_calls is not None and name in self.ir.functions: self._active_calls.add(name)
            if name == "native_allocator": return
            type_operand = TYPE_OPERAND_POSITIONS.get(name)
            if type_operand is None:
                for a in args: self.node(a, mapping)
                return
            for i, a in enumerate(args):
                if i == type_operand:
                    ty = a.attrs.pop("comptime_type") if "comptime_type" in a.attrs else Ty(a.value)
                    element = self.subst(ty, mapping)
                    a.value = element.name
                    # Structural elements (Buffer, array, applied data) lose their shape in a name.
                    if element.elem is not None or element.args: a.attrs["comptime_type"] = element
                else: self.node(a, mapping)
            return
        for c in n.children: self.node(c, mapping)
        # Most nodes carry only "resolved": one test replaces five lookups.
        if _LOWERED_NESTED_KEYS.isdisjoint(n.attrs): return
        for key in ("body", "else", "params", "arms"):
            for c in n.attrs.get(key, []): self.node(c, mapping)
        for c in n.attrs.get("fields", {}).values(): self.node(c, mapping)

    def lower(self):
        try: return self._lower()
        except Fault as error:
            self._name_calls(error.diagnostic, self._faulty_copy)
            raise

    def _name_calls(self, diagnostic, copy=None):
        """Name the calls that made the copy of a generic function in which an error lies.

        copy is that function where it is known. Otherwise it is found by its place, and
        several copies of one function are all named, as the place is the same in each."""
        token = diagnostic.token
        if copy is None:
            place = lambda fn: (fn.token.line, fn.token.col)
            before = [fn for fn in self.ir.functions.values()
                      if fn.token.file == token.file and place(fn) <= (token.line, token.col)]
            nearest = max(map(place, before), default=None)
            copies = [fn.value for fn in before if place(fn) == nearest]
            # The errors found after the types are about owners: a copy for plain values has none.
            from crank_lang.semantics.ownership import owns
            holds = [name for name in copies if name in self.chains.links and any(
                isinstance(value, Ty) and owns(value, self.ir.records) for value in self.chains.links[name].arguments)]
            copies = holds or copies
        else: copies = [copy]
        notes = {}
        for name in copies:
            site, link = self.specialization_sites.get(name), self.chains.links.get(name)
            if site is None or link is None: continue
            types = ", ".join(str(value) for value in link.arguments)
            text = self.data.readable(f"This call needs a copy of {self._spelled_function(link.template)} for {types}")
            notes.setdefault((site.file, site.line, site.col), (text, site))
        diagnostic.notes = (*diagnostic.notes, *[*notes.values()][:3])

    def _lower(self):
        consumed = getattr(self.checker, "__dict__", {}).get(_OWNED_LOWERING_CONSUMED, False)
        if consumed != self._transfer_owned_functions:
            raise RuntimeError("Checker lowering mode does not match its ownership state")
        from crank_lang.support.compiler_profile import phase
        from crank_lang.semantics.task_loans import mark_shareable, refuse_extern, refuse_pointers
        spawns = "spawns" in self.checker.program.attrs
        if spawns: refuse_pointers(self.checker)
        self.ir.closure_environments = self.checker.program.attrs.get("closure_environments", {})
        symbols = {node.attrs["c_symbol"]: ("provider", node) for node in self.ir.native_providers.values()}
        # Record edges while visiting each resolved call. The concrete
        # checker can rewrite a body, so only settled bodies may use these
        # facts. They belong to this lowering alone, never to the IR.
        from crank_lang.ir import pass_verify
        audit = pass_verify.enabled()
        settled_calls = {}
        with phase("specialization"):
            include_tests = getattr(self.checker, "include_tests", True)
            for name, fn in self.checker.functions.items():
                if fn.attrs.get("test_only") and not include_tests or name in self.checker.unreached: continue
                if fn.attrs.get("foreign"):
                    symbol = fn.attrs["c_symbol"]
                    signature = (tuple(p.attrs["type"] for p in fn.attrs["params"]), fn.attrs["return"])
                    if symbol in symbols and symbols[symbol][0] != signature:
                        old = symbols[symbol][1]
                        raise Fault("E210", f"Conflicting declarations for C symbol {symbol}", fn.token,
                                    f"Previous declaration at {old.token.file}:{old.token.line}")
                    symbols[symbol] = (signature, fn)
                    self.ir.foreign_functions[name] = copy.deepcopy(fn)
                    # A callback body is also a guest function; the backend wraps it
                    # in the C symbol (c_interop.callback_wrapper).
                    if fn.attrs.get("callback"): self.specialize(name, {})
                    continue
                if not self.function_signatures[name].comptime_names:
                    self.specialize(name, {})
            for i, test in enumerate(n for n in self.checker.program.children
                                     if n.kind == "test" and include_tests):
                signature = _FunctionSignature((), False, VOID)
                fn = test if self._can_transfer_owned_function(test, signature, {}) else copy.deepcopy(test)
                self._attach_function_instance_id(fn, test, signature, {})
                fn.kind = "fn"
                fn.attrs.update({"params": [], "return": VOID, "using": None, "test_name": test.value})
                fn.value = f"__test_{i}"
                entry = fn
                if "test_try" in fn.attrs:
                    from crank_lang.frontend.error_handlers import split_test
                    entry = split_test(fn, f"__test_{i}_body")
                    self.ir.functions[entry.value] = entry
                self.ir.functions[fn.value] = fn
                self.ir.tests.append(entry)
                self.pending.append((fn, {}, False))
            # A single body needs no mutual recursion graph. If specializing
            # it adds another function, the ordinary walk handles both.
            capture_calls = not audit and self._function_reuse is None and len(self.ir.functions) > 1
            while self.pending:
                fn, mapping, source_replayed = self.pending.popleft()
                if source_replayed:
                    self._self_recursive.add(fn.value)  # its calls were not visited
                    continue
                self.active_instantiation = self.specialization_sites.get(fn.value)
                self._active_source_function = fn
                self._active_function_keyed = None
                self._active_attrs_private = fn.value in self._copied_templates
                self._active_recipe_list = []
                self._active_recipe_keys = set()
                self._active_recipe_invalid = False
                cacheable = (self._function_reuse is not None and not mapping
                             and fn.kind == "fn" and "test_name" not in fn.attrs
                             and "function_instance_id" in fn.attrs)
                if cacheable and not self._active_recipe_invalid:
                    reused = self._function_reuse.replay(fn, self)
                    if reused is not None:
                        self.ir.functions[fn.value] = reused
                        self._self_recursive.add(fn.value)
                        continue
                self._active_calls = None
                if (capture_calls and not mapping and fn.value in self.checker.checked_bodies
                        and "test_name" not in fn.attrs):
                    self._active_calls = settled_calls[fn.value] = set()
                try: self.node(fn, mapping)
                except Fault as error:
                    link = self.chains.links.get(fn.value)
                    if link is None or not link.grows or not getattr(error, "long_name", False): raise
                    # The frame that made this fault holds it, so its traceback would keep this lowering.
                    error.__traceback__ = None
                    raise self.chains.fault(fn.value, error.diagnostic.token, "whose type names exceed 4096 characters") from None
                if (fn.attrs.get("base_atomic") and "__compare_exchange__ct_" in fn.value
                        and mapping["T"].name in {"f32", "f64"}):
                    _atomic_float_comparison(fn, mapping["T"])
                if cacheable:
                    self._function_reuse.capture(fn, tuple(self._active_recipe_list),
                                                 recipes_valid=not self._active_recipe_invalid)
        # Recheck the concrete specializations, including operators whose legality
        # depends on T (e.g. modulo is invalid for a floating-point instantiation).
        self.ir.records.update(self.data.concrete)
        for record in self.ir.records.values():
            if not self.erase_raw_pointers: break
            for member in record.children:
                if isinstance(member.attrs.get("type"), Ty) and _mentions_raw_pointer(member.attrs["type"]):
                    if record.attrs.get("c_layout"): member.attrs["c_type"] = member.attrs["type"]
                    member.attrs["type"] = self.subst(member.attrs["type"], {})
        program = Node("program", self.checker.program.token,
                       children=[*self.ir.records.values(), *self.ir.native_providers.values(), *(fn for fn in self.ir.foreign_functions.values() if not fn.attrs.get('callback')), *self.ir.functions.values()],
                       attrs={"c_library": self.ir.c_library})
        if self.data.concrete:
            self.data.check_storage_depth(program)
        checked = Checker(program, _analysis_reuse=self._function_reuse, _lowered=True)
        checked.imported = self.ir.imported
        checked.source_allocating = self.checker.allocating
        # A function that is no copy of a template comes out of lowering with the types and marks of
        # its check. Where erased types make instances one, only a full recheck finds the clash.
        # A body with an error in it has parts without a type.
        if not audit and self._function_reuse is None and not self.data.may_unify and not self.checker.diagnostics:
            checked.settled_bodies = {name for name in self.checker.checked_bodies
                                      if name in self.ir.functions and "test_name" not in self.ir.functions[name].attrs}
        with phase("specialization checking"):
            try: errors = list(self.data.invalid_cells.values()) if self.data.invalid_cells else checked.check()
            finally: release_owner(checked)
        if errors:
            d = errors[0]
            from crank_lang.frontend.distinct_types import clash
            owner = getattr(checked, "first_fault", (None, None))
            if owner[0] is d: self._faulty_copy = owner[1]
            raise clash(self.data, errors) or Fault(d.code, d.message, d.token, d.hint, notes=d.notes)
        if self.data.bounded: self.data.check_bounds(self.checker)
        for ty, node in self.data.checked_arguments:
            checked.valid_type(ty, node, allow_slice=True)
        endless = None
        if self._self_recursive:
            # Read from the matches as written; reported after the ownership and origin errors.
            from crank_lang.semantics.self_recursion import endless_recursion
            endless = endless_recursion(fn for name, fn in self.ir.functions.items() if name in self._self_recursive)
        if endless is None and len(self.ir.functions) > 1:
            from crank_lang.semantics.self_recursion import mutual_recursion
            endless = mutual_recursion(self.ir.functions, settled_calls={
                name: calls for name, calls in settled_calls.items() if name in checked.settled_bodies})
        self._active_calls = None
        del settled_calls
        if audit:
            pass_verify.concrete_calls(self.ir, "concrete specialization", self.source_function_names)
        from crank_lang.ir.allocator_lowering import lower_allocators
        if audit:
            from crank_lang.ir.allocator_verify import AllocatorEvidence
            allocations = AllocatorEvidence(self.ir)
        lower_allocators(self.ir, checked.allocating)
        if audit:
            allocations.verify(self.ir)
            del allocations
        from crank_lang.ir.enum_lowering import lower_matches
        if audit:
            from crank_lang.ir.match_verify import MatchEvidence
            matches = MatchEvidence(self.ir)
        # The recursive helpers of some passes keep what they are given until a full collection.
        # They reach it only through its attributes, so they get this program and its checker weakly.
        weak_ir, weak_checker = proxy(self.ir), proxy(self.checker)
        lower_matches(weak_ir, weak_checker)
        if audit:
            matches.verify(self.ir)
        from crank_lang.frontend.frontend import in_source_order
        from crank_lang.semantics.ownership import check_ownership, owns
        for context in self.ir.contexts.values():
            if owns(Ty(context.value),self.ir.records):
                raise Fault("E122", "A context cannot own a heap buffer; pass buffers explicitly",context.token)
        with phase("ownership"):
            from crank_lang.semantics.ownership import must_consume_predicate, drop_predicate
            has_drop = drop_predicate(self.checker, self.ir.records)
            required = must_consume_predicate(weak_checker, self.ir.records)
            if required is not None:
                self.ir.must_consume = frozenset(name for name in self.ir.records if required(Ty(name)))
                self.ir.must_close = frozenset(name for name in self.ir.must_consume if required.leaks_on_try(Ty(name)))
            self.checker.warnings = in_source_order([*self.checker.warnings, *check_ownership(
                self.ir, _analysis_reuse=self._function_reuse,
                must_consume=required, has_drop=has_drop)])
            if has_drop is not None:
                from crank_lang.semantics.ownership import bind_drop_functions
                bind_drop_functions(self.checker, self.ir)
            from crank_lang.semantics.drop_calls import keep_effects_on_caller
            spawned = keep_effects_on_caller(self.ir) if spawns else ()
            if spawned: self.checker.warnings = in_source_order([*self.checker.warnings, *spawned])
        with phase("literal validation"):
            for fn in self.ir.functions.values():
                if self._function_reuse is None or not self._function_reuse.skip_literal_validation(fn):
                    _validate_literals(fn)
        from crank_lang.semantics.liveness import analyze_liveness, insert_last_use_drops
        from crank_lang.semantics.origins import analyze_origins
        from crank_lang.semantics.arena_provenance import analyze_arena_provenance, verify_arena_cleanup
        # The module observer needs runtime call edges after match and
        # allocator lowering. Record them in the binding walk, recomputing
        # them independently during verification. Neither these edges nor
        # the allocation gate's finding survive drop insertion.
        if self._observe is not None:
            self.ir._summary_default_allocation = None
            if not audit: self.ir._summary_callees = {}
        try:
            with phase("liveness"):
                # A kept module numbers its bindings from a base of its own (incremental/program_join.py).
                first = getattr(self.checker, "first_binding", 0)
                indexes = analyze_liveness(self.ir, stable=self.stable_bindings, **({"first": first} if first else {}))
            if audit:
                from crank_lang.ir.ownership_verify import verify_moves
                verify_moves(self.ir, "bound ownership replay")
                pass_verify.task_handles(self.ir, "task binding", table=False)
            # Task properties come from marker impls in this program. The parser
            # latch can also be set by an unrelated, earlier compilation.
            if getattr(self.checker, "trait_methods", {}).get(""):
                mark_shareable(self.checker, self.ir.records)
            with phase("origins"):
                analyze_origins(weak_ir, _analysis_reuse=self._function_reuse)
            with phase("brands"):
                from crank_lang.semantics.origins import analyze_brands
                brands = analyze_brands(self.ir)
            if audit:
                pass_verify.slab_proofs(self.ir)
            with phase("arena provenance"):
                # The editor's module observer needs checked summaries and
                # cleanup roots, but never exports this IR. Native callbacks
                # and verification still require the complete annotations.
                opening = None
                if (self._observe is not None and not audit and not self.ir.native_providers
                        and getattr(self.checker, "_discard_editor_ir", False)):
                    opening = provenance = analyze_arena_provenance(self.ir, export_effects=False)
                else:
                    provenance = analyze_arena_provenance(self.ir)
            if self.ir.task_functions: refuse_extern(self.ir)
            if self._observe is not None: self._observe(self.ir, provenance, brands)
        finally:
            if self._observe is not None:
                del self.ir._summary_default_allocation
                if not audit: del self.ir._summary_callees
        with phase("drop insertion"):
            if audit:
                evidence = pass_verify.CleanupEvidence(self.ir)
                insert_last_use_drops(weak_ir, record=evidence.record)
                evidence.verify(self.ir)
                verify_moves(self.ir, "drop insertion ownership replay")
                pass_verify.task_handles(self.ir, "drop insertion")
            else:
                insert_last_use_drops(weak_ir)
        from crank_lang.ir.captured_bases import capture_bases
        capture_bases(self.ir, indexes)
        with phase("cleanup verification"):
            if opening is None: verify_arena_cleanup(self.ir)
            else: verify_arena_cleanup(self.ir, opening=opening)
        if endless is not None:
            try: raise endless
            finally: del endless  # else this frame and the traceback of the fault hold each other
        if self.ir.native_providers:
            from crank_lang.semantics.native_callback_effects import analyze_native_callback_effects
            analyze_native_callback_effects(self.ir)
        self.ir.program = program
        self.ir.module_names = self.checker.module_names
        self.ir.made_names = self.checker.made_names | {
            instance.name: repr(Ty(name, args=arguments)) for (name, arguments), instance in self.data.instances.items()}
        from crank_lang.frontend.key_policies import validate_effects
        validate_effects(self.ir)
        with phase("IR verification"):
            pass_verify.structural(self.ir, "lowered IR structure")
        permissions = self.ir.permissions = getattr(self.checker, "permissions", None)
        if permissions is not None:
            from crank_lang.frontend.permissions import enforce
            from crank_lang.frontend.modules import source_libraries
            with phase("permissions"):
                enforce(self.ir, permissions, source_libraries(self.checker), testing=getattr(self.checker, "testing", False))
        return self.ir

def _lower_owned_fresh(checker, *, stable_bindings=False, _function_reuse=None, _observe=None):
    """Lower a fresh compiler-owned checker once, consuming its function ASTs.

    This is an internal entry for trusted producers. Callers must discard
    the checker/program after the call, including when lowering raises.
    """
    if type(checker) is not Checker:
        raise TypeError("Owned lowering requires a compiler Checker")
    if checker.__dict__.get(_OWNED_LOWERING_CONSUMED):
        raise RuntimeError("Checker was already consumed by owned lowering")
    from crank_lang.support.compiler_profile import phase
    if checker.data.may_unify:
        # Lowering may have to start again, so it copies instead.
        try:
            with phase("lower"), _readable_faults(checker):
                return _lower_unified(checker, stable_bindings=stable_bindings, _function_reuse=_function_reuse, _observe=_observe)[1]
        finally: checker.__dict__[_OWNED_LOWERING_CONSUMED] = True
    checker.__dict__[_OWNED_LOWERING_CONSUMED] = True
    with phase("lower"), _readable_faults(checker):
        return Lowerer(checker, stable_bindings=stable_bindings,
                       _function_reuse=_function_reuse, _owned_entry=True, _observe=_observe).lower()


def _lower_unified(checker, **options):
    """The lowerer and its program, once instances that erasure made one type are one.

    A program that lowers with the instances it was written with keeps them. Otherwise
    those that a copy of a generic function confused become one, and lowering starts
    again; every round leaves fewer instances.
    """
    from crank_lang.frontend.distinct_types import InstanceClash, unify_instances
    while True:
        lowerer = Lowerer(checker, **options)
        try: return lowerer, lowerer.lower()
        except InstanceClash as found:
            reuse = options.get("_function_reuse")
            if reuse is not None and not reuse.disabled: raise  # its producer starts again without reuse
            identities = found.identities
        del lowerer
        unify_instances(checker, identities)


@contextmanager
def _readable_faults(checker):
    """Spell generated type names in an error of lowering as the source does."""
    try: yield
    except Fault as fault:
        for diagnostic in fault.diagnostics: checker.data.spell(diagnostic)
        fault.args = (fault.diagnostic.message,)
        raise


def lower(checker, *, stable_bindings=False, borrowed_dispatch=None, _function_reuse=None, _observe=None):
    """Lower a checked program for the interpreter and compiled backends.

    borrowed_dispatch takes a BorrowedDispatch or a nonempty tuple of them,
    one per trait. The default keeps ordinary static calls. An invalid selection
    raises ValueError after the normal program checks.

    _observe is called once the bodies are analysed, before drops are inserted: with the program, its
    ArenaProvenance, or None without allocators, and its Brands."""
    from crank_lang.support.compiler_profile import phase
    if getattr(checker, "__dict__", {}).get(_OWNED_LOWERING_CONSUMED):
        raise RuntimeError("Checker was already consumed by owned lowering")
    if borrowed_dispatch is not None:
        if isinstance(borrowed_dispatch, BorrowedDispatch):
            borrowed_dispatch = (borrowed_dispatch,)
        if not isinstance(borrowed_dispatch, tuple) or not all(isinstance(s, BorrowedDispatch) for s in borrowed_dispatch):
            raise TypeError("expected a BorrowedDispatch selection or tuple of selections")
        if not borrowed_dispatch or len({s.trait for s in borrowed_dispatch}) != len(borrowed_dispatch):
            raise ValueError("expected one selection per distinct trait")
        if _function_reuse is not None:
            raise ValueError("borrowed dispatch cannot rewrite cached function bodies")
    with phase("lower"), _readable_faults(checker):
        lowerer, ir = _lower_unified(checker, stable_bindings=stable_bindings,
                                     _function_reuse=_function_reuse, _observe=_observe)
        if borrowed_dispatch is not None:
            from crank_lang.ir.borrowed_dispatch import apply_borrowed_dispatch
            apply_borrowed_dispatch(lowerer, borrowed_dispatch)
            from crank_lang.ir import pass_verify
            if pass_verify.enabled():
                pass_verify.concrete_calls(ir, "borrowed dispatch specialization")
        return ir


class LoweredNativeEvidence:
    """The lowering scan's negative native-only fact, passed explicitly.

    Lowering copies or specializes checked source nodes. Unsafe scopes and
    foreign declarations are copied, and the checker rejects allocator
    authorities as compile-time type arguments (E172), so NativeAllocator can
    reach the IR only through a spelled source type or a provider declaration.
    The source scan sees all of these, so its negative answer also holds for
    the IR it produced. This is not stored on the mutable IR: it certifies only
    the exact ProgramIR and function nodes it was created with, and a caller
    must not mutate function bodies before handing both to a consumer.
    """
    __slots__ = ("_ir", "_functions")

    def __init__(self, ir, *, _token):
        if _token is not _LOWERED_EVIDENCE_TOKEN:
            raise TypeError("LoweredNativeEvidence comes from lower_with_native_evidence")
        self._ir = ir
        self._functions = tuple(ir.functions.values())

    def certifies(self, program):
        if program is not self._ir:
            return False
        functions = program.functions
        return (len(functions) == len(self._functions)
                and all(a is b for a, b in zip(functions.values(), self._functions)))


_LOWERED_EVIDENCE_TOKEN = object()


def lower_with_native_evidence(checker, *, borrowed_dispatch=None):
    """Lower once and return the source scan's negative evidence, if any.

    The evidence is None when the source has native-only features; the IR then
    carries the positive token, which every consumer reports unchanged.
    """
    return _with_native_evidence(lower(checker, borrowed_dispatch=borrowed_dispatch))


def _lower_owned_with_native_evidence(checker):
    """The same for a checker of _compile_path_owned, which it consumes (see _lower_owned_fresh)."""
    return _with_native_evidence(_lower_owned_fresh(checker))


def _with_native_evidence(ir):
    if ir.source_native_only_token is not None:
        return ir, None
    return ir, LoweredNativeEvidence(ir, _token=_LOWERED_EVIDENCE_TOKEN)
