"""Deterministic local modules with selective imports and private declarations.

`import math.{sum}` loads math.uni relative to the importing file. Only `export`
declarations are importable; private helpers receive a module-qualified identity.
"""
from pathlib import Path
from collections import OrderedDict
import copy
import hashlib
import re
from frontend import Parser, Checker, Node, Ty, Fault, Diagnostic, TYPES, RESERVED_DECLARATIONS, TYPE_OPERAND_POSITIONS, type_operand, FIXED_SYMBOL_COUNT

_RESERVED_NAME = re.compile(r"m\d+__")

class ParseCache:
    """Bounded, process-local cache of unmodified parse trees.

    Each loader still reads every reachable source and resolves/checks the whole
    program. Module IDs, imports, generic instances and checker state are never
    cached. Callers own the session; no disk deserialization or global state.
    """
    def __init__(self, max_entries=128, *, collect_identities=False):
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        if type(collect_identities) is not bool:
            raise ValueError("collect_identities must be a boolean")
        self.max_entries = max_entries
        self._collect_identities = collect_identities
        self._entries = OrderedDict()
        self._identities = {}
        self.hits = 0
        self.misses = 0

    def parse(self, path, source):
        return self._parse(path, source)[0]

    @property
    def collect_identities(self):
        return self._collect_identities

    def parse_with_identity(self, path, source):
        if not self._collect_identities:
            raise ValueError("Syntax identity collection requires collect_identities=True")
        return self._parse(path, source)

    def _parse(self, path, source):
        key = (str(path), hashlib.sha256(source.encode("utf-8")).digest())
        if key in self._entries:
            try:
                result = copy.deepcopy(self._entries[key])
            except RecursionError:
                # Cache reuse must not lower the parser/checker's nesting limit.
                del self._entries[key]
                self._identities.pop(key, None)
            else:
                self.hits += 1
                self._entries.move_to_end(key)
                return result, self._identities.get(key)
        self.misses += 1
        identity = None
        if self._collect_identities:
            import semantic_identity
            identities = []
            def capture_identity(program, tokens):
                identities.append(semantic_identity.build_module_identity(
                    path, source, program, source_sha256=key[1].hex(), _tokens=tokens))
            result = _parse_module(path, source, _identity_sink=capture_identity)
            identity, = identities
        else:
            result = _parse_module(path, source)
        # Never hand the private cached tree to module rewriting or checking.
        try:
            snapshot = copy.deepcopy(result)
        except RecursionError:
            return result, identity  # Valid deep trees remain usable without caching.
        # Keep only the current revision of a path within this session.
        for old in tuple(self._entries):
            if old[0] == key[0]:
                del self._entries[old]
                self._identities.pop(old, None)
        self._entries[key] = snapshot
        if identity is not None:
            self._identities[key] = identity
        while len(self._entries) > self.max_entries:
            evicted, _ = self._entries.popitem(last=False)
            self._identities.pop(evicted, None)
        return result, identity


def _parse_module(path, source, *, _identity_sink=None):
    parser = Parser(source, file=str(path))
    try:
        program = parser.program()
    except RecursionError:
        raise Fault("E003", "Source nesting exceeds the frontend limit", parser.t)
    if parser.diagnostics:
        d = parser.diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    # One test per distinct spelling; tokens are scanned only to place the error.
    if any(_RESERVED_NAME.match(text) for text in parser.symbols.texts[FIXED_SYMBOL_COUNT:]):
        for token in parser.lossless:
            if token.kind == "id" and _RESERVED_NAME.match(token.text):
                raise Fault("E207", f"Identifier {token.text} is reserved for compiler-generated names", token)
    if _identity_sink is not None:
        _identity_sink(program, parser.lossless)
    return program


BUNDLED_CORE = Path(__file__).resolve().parent / "core"


def bundled_core(path):
    """Whether a resolved module path is one of the bundled core.* modules."""
    return Path(path).parent == BUNDLED_CORE


# Collection roots (docs/COLLECTIONS.md). Both bundled collections are served
# from core/ until the files move; base: admits only the freestanding modules.
COLLECTION_ROOTS = {"base": BUNDLED_CORE, "core": BUNDLED_CORE}
BASE_MODULES = frozenset({"fixed_buffers", "pool", "views"})

_SELECTIVE_IMPORT = re.compile(r"([A-Za-z_][\w.]*)\.\{([A-Za-z_][\w,]*)\};?")
_COLLECTION_IMPORT = re.compile(
    r'"([A-Za-z_]\w*):([A-Za-z_]\w*(?:/[A-Za-z_]\w*)*)"'
    r"(?:as([A-Za-z_]\w*))?;?")


def parse_import(node):
    """Split an import declaration into (module_name, names, namespace).

    `import math.{sum}` selects names and binds no namespace. Collection imports
    are qualified only: `import "core:text"` binds the namespace `text` (the last path
    segment, or the name after `as`) and selects nothing. A collection
    module_name keeps its `collection:path` spelling for resolve_import.
    """
    match = _SELECTIVE_IMPORT.fullmatch(node.value)
    if match:
        module_name, names = match.groups()
        return module_name, tuple(names.split(',')), None
    if not node.value.startswith('"'):
        raise Fault("E203", "Use selective imports: import math.{sum,average}", node.token)
    match = _COLLECTION_IMPORT.fullmatch(node.value)
    if not match:
        raise Fault("E290", "Malformed collection import", node.token,
                    'Write import "core:text" or import "core:text" as t; collection imports are qualified only')
    collection, module_path, alias = match.groups()
    if collection not in COLLECTION_ROOTS:
        raise Fault("E291", f"Unknown collection {collection}", node.token,
                    "Known collections: " + ", ".join(sorted(COLLECTION_ROOTS)))
    if collection == "base" and module_path not in BASE_MODULES:
        raise Fault("E292", f"Module {module_path} is not part of base:", node.token,
                    f'base: holds only freestanding modules; import "core:{module_path}"')
    module_name = f"{collection}:{module_path}"
    return module_name, (), alias or module_path.rsplit('/', 1)[-1]


def resolve_import(importer, module_name, *, observe=None):
    """Choose an import with the loader's local/core fallback precedence.

    Observe only the local search predicate actually evaluated here. The
    selected target's regular-file check belongs to visit, not to this choice.
    A collection import never searches beside the importer, so it has no
    predicate to observe.
    """
    if ':' in module_name:
        collection, module_path = module_name.split(':', 1)
        return COLLECTION_ROOTS[collection].joinpath(*module_path.split('/')).with_suffix('.uni')
    target = Path(importer).parent.joinpath(*module_name.split('.')).with_suffix('.uni')
    local_is_file = target.is_file()
    if observe is not None:
        observe(target, local_is_file)
    if not local_is_file and module_name.startswith("core."):
        target = Path(__file__).parent.joinpath(*module_name.split('.')).with_suffix('.uni')
    return target


class ModuleLoader:
    def __init__(self, parse_cache=None, *, stable_identities=False,
                 _certify_source_node=None, _certify_source_call=None):
        if type(stable_identities) is not bool:
            raise TypeError("stable_identities must be a boolean")
        self.parse_cache = parse_cache
        self.stable_identities = stable_identities
        self.modules = {}
        self.core_only = {}
        self.active = []
        self.units = []
        self.sources = {}
        self.module_identities = {}
        self.type_spellings = {}
        self.type_operands = {}
        self.enums = set()
        self._certify_source_node = _certify_source_node
        self._closed_source_bodies = set()
        self._certify_source_call = _certify_source_call
        self._scalar_call_bodies = set()
    def resolve_import(self, importer, module_name):
        return resolve_import(importer, module_name)
    def error(self, code, message, token, hint=""):
        raise Fault(code, message, token, hint)

    def _stamp_declaration_identities(self, program, identity):
        from semantic_identity import _DECLARATIONS
        declarations = iter(identity.declarations)
        for node in program.children:
            if node.kind not in _DECLARATIONS:
                continue
            declaration = next(declarations)
            source_id = declaration.declaration_id
            node.attrs["source_declaration_id"] = (
                None if declaration.ambiguous else
                (source_id.module_path, source_id.namespace,
                 source_id.kind, source_id.name))
            node.attrs["source_signature_sha256"] = declaration.signature_sha256
            node.attrs["source_body_sha256"] = declaration.body_sha256
            node.attrs["source_location_sha256"] = declaration.source_location_sha256
            node.attrs["source_spelling_sha256"] = declaration.spelling_sha256
        try:
            next(declarations)
        except StopIteration:
            return
        raise ValueError("Syntax identity has declarations absent from the parsed program")

    def visit(self, path, entry=False, import_token=None):
        path = Path(path).resolve()
        if len(self.active)>128: self.error("E201","Import nesting exceeds 128 modules",import_token)
        if path in self.active: self.error("E201", "Import cycle: " + " -> ".join(p.name for p in [*self.active, path]), import_token)
        if path in self.modules: return self.modules[path]
        if not path.is_file(): self.error("E202", f"Module file not found: {path}", import_token)
        source = path.read_text()
        self.sources[str(path)] = source
        from compiler_profile import phase
        with phase("parse"):
            identity = None
            if self.stable_identities and (
                    self.parse_cache is None or not self.parse_cache.collect_identities):
                # Identity capture shares this parse's lossless token stream.
                # A non-identity ParseCache is bypassed rather than re-lexed.
                from hashlib import sha256
                from semantic_identity import build_module_identity
                identities = []
                def capture_identity(parsed, tokens):
                    identities.append(build_module_identity(
                        path, source, parsed,
                        source_sha256=sha256(source.encode("utf-8")).hexdigest(),
                        _tokens=tokens))
                program = _parse_module(path, source, _identity_sink=capture_identity)
                identity, = identities
                self.module_identities[str(path)] = identity
            elif self.parse_cache is None:
                program = _parse_module(path, source)
            elif self.parse_cache.collect_identities:
                program, identity = self.parse_cache.parse_with_identity(path, source)
                self.module_identities[str(path)] = identity
            else:
                program = self.parse_cache.parse(path, source)
            if self.stable_identities:
                if identity is None:
                    raise ValueError("Stable declaration IDs require parser-token identities")
                self._stamp_declaration_identities(program, identity)
        index = len(self.modules)
        for node in program.children: node.attrs["module_id"] = index
        decls = {n.value:n for n in program.children if n.kind in {"fn","foreign_allocator","type","context","enum"}}
        renamed = {
            name: f"@template_{index}_{name}" if node.attrs.get("type_params") else (
                name if entry else f"m{index}__{name}")
            for name, node in decls.items()
        }
        public = {name:renamed[name] for name,n in decls.items() if n.attrs.get("export")}
        in_core = bundled_core(path)
        for n in decls.values():
            if n.attrs.get("export_core") and not in_core:
                self.error("E002", "export(core) is only allowed in bundled core.* modules", n.token)
        self.core_only[path] = {name for name, n in decls.items() if n.attrs.get("export_core")}
        for name, node in decls.items():
            if node.kind == "fn":
                self.type_operands[renamed[name]] = [i for i, p in enumerate(node.attrs["params"])
                                                     if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")]
            elif node.kind == "enum":
                self.enums.add(renamed[name])
        self.modules[path] = public
        self.active.append(path)
        imported = {}
        # Namespace name -> (module spelling, exported symbols, core-only names).
        namespaces = {}
        for n in program.children:
            if n.kind != "import": continue
            module_name, names, namespace = parse_import(n)
            target = self.resolve_import(path, module_name)
            symbols = self.visit(target, import_token=n.token)
            if namespace is not None:
                if namespace in namespaces or namespace in imported or namespace in renamed:
                    self.error("E293", f"Namespace {namespace} conflicts with another module symbol", n.token,
                               f'Rename it: import "{module_name}" as other_name')
                namespaces[namespace] = (
                    module_name, symbols,
                    frozenset() if in_core else self.core_only[Path(target).resolve()])
            for name in names:
                if name not in symbols: self.error("E204", f"{name} is not exported by {module_name}", n.token)
                if not in_core and name in self.core_only[Path(target).resolve()]:
                    self.error("E204", f"{name} is exported by {module_name} only to core.* modules", n.token)
                if name in imported or name in renamed: self.error("E104", f"Import conflicts with declaration {name}", n.token)
                if name in namespaces:
                    self.error("E293", f"Namespace {name} conflicts with another module symbol", n.token)
                imported[name] = symbols[name]
        mapping = {**imported, **renamed}
        def qualified(namespace, member, token):
            if namespace not in namespaces:
                self.error("E294", f"Unknown namespace {namespace}", token,
                           f'Bind it with a collection import such as import "core:{namespace}"')
            module_name, symbols, core_only = namespaces[namespace]
            if member not in symbols:
                self.error("E204", f"{member} is not exported by {module_name}", token)
            if member in core_only:
                self.error("E204", f"{member} is exported by {module_name} only to core.* modules", token)
            return symbols[member]
        def ty(t, context, parameters, strict=False, argument=False):
            if not isinstance(t,Ty): return t
            if "." in t.name:
                namespace, member = t.name.split(".", 1)
                name = qualified(namespace, member, context.token)
                known = True
            else:
                name = t.name if t.name in parameters else mapping.get(t.name, t.name)
                known = (t.name in parameters or t.name in mapping or t.name in TYPES | {"IO"}
                         or t.elem is not None)
            if not known and (strict or argument or t.args):
                code = "E130" if argument or t.args else "E102"
                self.error(code, f"Unknown type {t.name} in this module", context.token)
            element = ty(t.elem, context, parameters, strict, argument)
            args = tuple(ty(arg, context, parameters, strict, argument=True) for arg in t.args)
            return Ty(name, element, t.size, args)
        def check_applied_operand(operand, parameters):
            if operand.kind == "call":
                head = operand.children[0]
                if head.kind == "name" and mapping.get(head.value, "").startswith("@template_"):
                    ty(type_operand(operand), operand, parameters)
        def check_function_operands(callee, arguments, parameters, strict, name=None):
            if name is None: name = mapping.get(callee.value)
            if strict and name is None and callee.value not in RESERVED_DECLARATIONS:
                self.error("E101", f"Unknown function {callee.value} in this module", callee.token)
            for index in self.type_operands.get(name, ()):
                if index < len(arguments):
                    operand = arguments[index]
                    ty(type_operand(operand), operand, parameters, argument=True)
        certify_node = self._certify_source_node
        certify_call = self._certify_source_call
        certifying = has_calls = False
        def rewrite(n, parameters=frozenset(), strict=not entry, *, _call_head=False):
            nonlocal certifying, has_calls
            if n.attrs.get("type_params"):
                parameters = {param.value for param in n.attrs["type_params"]}
                strict = True
            elif n.kind == "fn":
                parameters = {param.value for param in n.attrs["params"] if param.attrs["comptime"]}
                strict = not entry or any(param.attrs["comptime"] and param.attrs["type"] == Ty("Type")
                                          for param in n.attrs["params"])
            if strict and n.kind == "record" and "instance_type" not in n.attrs and (
                    n.value not in mapping and n.value != "IO"):
                self.error("E102", f"Unknown record {n.value} in this module", n.token)
            if n.kind in {"fn","foreign_allocator","type","context","enum","record"}: n.value=mapping.get(n.value,n.value)
            if n.kind == "name":
                if n.value in namespaces:
                    self.error("E294", f"Namespace {n.value} is not a value", n.token,
                               f"Call one of its exported functions: {n.value}.name(...)")
                n.value=mapping.get(n.value,n.value)
            if strict and not entry and n.kind == "arm" and n.attrs["enum"] not in mapping and n.attrs["enum"] not in parameters:
                self.error("E102", f"Unknown enum {n.attrs['enum']} in this module", n.token)
            if strict and not entry and n.kind == "with" and n.value not in mapping and n.value != "IO":
                self.error("E102", f"Unknown context {n.value} in this module", n.token)
            if n.kind == "arm": n.attrs["enum"] = mapping.get(n.attrs["enum"],n.attrs["enum"])
            if n.kind == "call":
                callee, *arguments = n.children
                if (callee.kind == "member" and callee.children[0].kind == "name"
                        and callee.children[0].value in namespaces):
                    # namespace.function(...) is a direct call of the export.
                    symbol = qualified(callee.children[0].value, callee.value, callee.token)
                    callee.kind, callee.value, callee.children = "name", symbol, []
                    check_function_operands(callee, arguments, parameters, strict, symbol)
                elif callee.kind == "member":
                    owner = callee.children[0]
                    head = owner.children[0] if owner.kind == "call" else owner
                    if head.kind == "name" and mapping.get(head.value) in self.enums:
                        check_applied_operand(owner, parameters)
                    else:
                        check_function_operands(callee, [owner, *arguments], parameters, strict)
                        if strict:
                            n.attrs["force_ufcs"] = True
                elif callee.kind == "name":
                    check_function_operands(callee, arguments, parameters, strict)
                    if callee.value in {"key_hash", "key_equal", "key_policy_check"}:
                        for operand in arguments[:2 if callee.value == "key_policy_check" else 1]:
                            ty(type_operand(operand), operand, parameters, argument=True)
                    type_index = TYPE_OPERAND_POSITIONS.get(callee.value)
                    if type_index is not None and type_index < len(arguments):
                        operand = arguments[type_index]
                        check_applied_operand(operand, parameters)
                        if not entry and operand.kind == "name":
                            ty(Ty(operand.value), operand, parameters, argument=True)
            if n.kind == "call" and n.children[0].kind == "member" and not (n.children[0].children[0].kind == "name" and n.children[0].children[0].value in mapping):
                n.children[0].value=mapping.get(n.children[0].value,n.children[0].value)
            if n.kind == "with": n.value=mapping.get(n.value,n.value)
            for key in ("type", "resolved", "return", "enum_type", "instance_type", "key_policy_type"):
                if key in n.attrs: n.attrs[key]=ty(n.attrs[key], n, parameters, strict)
            for policy_member in ("key_policy_hash", "key_policy_equal"):
                if policy_member in n.attrs:
                    policy_name = n.attrs[policy_member]
                    if policy_name not in mapping:
                        self.error("E101", f"Unknown policy function {policy_name} in this module", n.token)
                    n.attrs[policy_member] = mapping[policy_name]
            if n.attrs.get("using") and not entry and n.attrs["using"] not in mapping and n.attrs["using"] != "IO":
                self.error("E102", f"Unknown context {n.attrs['using']} in this module", n.token)
            if n.attrs.get("using"): n.attrs["using"]=mapping.get(n.attrs["using"],n.attrs["using"])
            if (certifying and certify_call is not None
                    and n.kind == "call" and certify_call(n)):
                has_calls = True
                # A direct callee is resolved as a function name, not a local
                # expression. Rewrite it normally without the lexical test.
                rewrite(n.children[0], parameters, strict, _call_head=True)
                for c in n.children[1:]: rewrite(c, parameters, strict)
            else:
                if certifying and not _call_head and not certify_node(n):
                    certifying = False
                for c in n.children: rewrite(c, parameters, strict)
            for key in ("params", "type_params", "body", "else", "arms"):
                for c in n.attrs.get(key,[]): rewrite(c, parameters, strict)
            for c in n.attrs.get("fields",{}).values(): rewrite(c, parameters, strict)
        # Import names are not runtime namespace objects. A local binding may not
        # shadow a module declaration/import; this keeps resolution unambiguous.
        for n in program.children:
            def verify_local(node):
                if node.kind in {"bind","param","for"} and node.value in mapping:
                    self.error("E205", f"Local name {node.value} shadows a module symbol", node.token)
                if node.kind in {"bind","param","for"} and node.value in namespaces:
                    self.error("E293", f"Local name {node.value} shadows an imported namespace", node.token)
                if node.kind == "destructure":
                    for binding in node.attrs["pattern"].values():
                        if binding.value in mapping: self.error("E205", f"Local name {binding.value} shadows a module symbol", binding.token)
                if node.kind == "arm" and node.attrs["payload_name"] in mapping:
                    self.error("E205", "Pattern binding shadows a module symbol",node.token)
                for c in node.children: verify_local(c)
                for key in ("params","body","else","arms"):
                    for c in node.attrs.get(key,[]): verify_local(c)
            if n.kind in {"fn","test"}: verify_local(n)
            for parameter in n.attrs.get("type_params", ()): verify_local(parameter)
            original = n.value
            certifying = certify_node is not None and n.kind == "fn"
            has_calls = False
            rewrite(n)
            if certifying:
                candidates = self._scalar_call_bodies if has_calls else self._closed_source_bodies
                candidates.add(id(n))
            if n.kind in {"fn","foreign_allocator","type","context","enum"}:
                if n.kind in {"type", "enum"} and n.value != original:
                    self.type_spellings[n.value] = original
                if entry and n.attrs.get("export"): n.attrs["public_name"]=original
                if not entry: n.attrs["export"]=False
            if n.kind not in {"module","import"}: self.units.append(n)
        self.active.pop()
        return public
    def discover(self, path):
        """Resolve and rewrite fresh module trees without running the checker."""
        from compiler_profile import phase
        with phase("resolution"):
            self.visit(path,entry=True)
        token = self.units[0].token if self.units else Parser("").t
        program=Node("program",token,children=self.units)
        if any(node.attrs.get("type_params") for node in self.units):
            program.attrs["type_spellings"] = self.type_spellings
        return program
    def check(self, program, *, _source_body_reuse=None, _owned_generic_data=False):
        from compiler_profile import phase
        checker=Checker(program, _source_body_reuse=_source_body_reuse,
                        _owned_generic_data=_owned_generic_data)
        checker.source_inputs = dict(self.sources)
        with phase("checking"):
            diagnostics=checker.check()
        return checker, diagnostics
    def load(self, path):
        program = self.discover(path)
        checker, diagnostics = self.check(program)
        return program,checker,diagnostics,self.sources

def compile_path(path, *, parse_cache=None):
    return ModuleLoader(parse_cache=parse_cache).load(path)


def _compile_path_owned(path):
    """Check a fresh no-cache parse whose AST the caller never sees.

    Generic data expansion may consume the parser's declaration graphs, as
    on the unexposed session path. The caller must lower the checker once
    with owned lowering and then discard it.
    """
    loader = ModuleLoader()
    program = loader.discover(path)
    checker, diagnostics = loader.check(program, _owned_generic_data=True)
    return checker, diagnostics, loader.sources
