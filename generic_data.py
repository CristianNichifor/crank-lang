"""Elaborate explicit generic records and enums to ordinary nominal types."""
import copy

import affine
from frontend import Fault, Node, Ty, clone_ast, TYPES, VOID, type_operand, TYPE_OPERAND_POSITIONS, mentions_ref


_DATA_SCALARS = TYPES - {"void", "Type", "ByteBuf"}
_DATA_DECLARATIONS = {"type", "enum"}
_MAX_STORAGE_DEPTH = 64
_MAX_DISPLAY_LENGTH = 4096
_USIZE = Ty("usize")


def _is_integer(parameter):
    return parameter.attrs["type"] == _USIZE


class GenericData:
    def __init__(self, program):
        self.program = program
        self.declarations = {}
        self.templates = {}
        self.instances = {}
        self.concrete = {}
        self.sites = {}
        self.checked_arguments = []
        # The enclosing function's integer parameters and where assumptions,
        # against which symbolic applications are proven.
        self.integers = frozenset()
        self.assumptions = []
        self._template_integers = frozenset()
        for node in program.children:
            if node.kind not in _DATA_DECLARATIONS | {"context", "fn"}:
                continue
            previous = self.declarations.get(node.value)
            if previous is not None and (previous.attrs.get("type_params") or node.attrs.get("type_params")):
                self.fail("E104", f"Duplicate declaration {node.value}", node)
            self.declarations.setdefault(node.value, node)
            if node.attrs.get("type_params"):
                self.templates[node.value] = node

    def fail(self, code, message, node):
        raise Fault(code, message, node.token)

    def parameters(self, declaration):
        return declaration.attrs["type_params"]

    def application(self, ty, node):
        declaration = self.templates.get(ty.name)
        if declaration is None:
            self.fail("E130", f"{ty.name} is not a generic record or enum", node)
        count = len(self.parameters(declaration))
        if count != len(ty.args):
            self.fail("E130", f"{self.source_name(declaration)} expects {count} type arguments, found {len(ty.args)}", node)
        return declaration

    def type_arguments(self, declaration, ty):
        return [argument for parameter, argument in zip(self.parameters(declaration), ty.args)
                if not _is_integer(parameter)]

    def integer_mapping(self, mapping):
        return {name: value.size for name, value in mapping.items() if value.name == "@usize"}

    def integer_argument(self, argument, node, mapping):
        """Canonical form of one `comptime N: usize` argument: a concrete integer or an affine expression."""
        if not isinstance(argument, Ty):
            size = affine.as_affine(argument)
        elif argument.name == "@usize":
            size = affine.as_affine(argument.size)
        elif argument.elem is None and not argument.args and argument.size is None and (
                argument.name in mapping or argument.name in self.integers):
            size = affine.Affine(0, ((argument.name, 1),))
        else:
            self.fail("E130", f"Expected an integer argument, found type {argument}", node)
        if size.terms:
            size = size.substitute(self.integer_mapping(mapping), node.token)
        if size.terms:
            if not {name for name, _ in size.terms} <= self.integers:
                self.fail("E180", "Integer arguments may only reference integer comptime parameters", node)
            return Ty("@usize", size=size)
        return Ty("@usize", size=affine.concrete(size, node.token))

    def prove_requirements(self, declaration, arguments, node):
        """G2.4: a template's where clause is proven at every application."""
        constraints = declaration.attrs.get("constraints")
        if not constraints:
            return
        parameters = self.parameters(declaration)
        names = {parameter.value for parameter in parameters if _is_integer(parameter)}
        values = {parameter.value: argument.size for parameter, argument in zip(parameters, arguments)
                  if _is_integer(parameter)}
        for condition in affine.constraints(constraints, names):
            if not affine.proves(condition.substitute(values, node.token), self.assumptions, self.integers):
                shown = ", ".join(f"{name} = {value}" for name, value in values.items())
                required = ", ".join(affine.describe(constraint) for constraint in constraints)
                self.fail("E182", f"Cannot prove compile-time requirements for {self.source_name(declaration)} "
                                  f"with {shown}; required: {required}", node)

    def check_argument(self, ty, parameters, node):
        if not isinstance(ty, Ty) or ty.name == "@usize":
            self.fail("E130", f"Expected a type argument, found integer {ty}", node)
        if mentions_ref(ty): self.fail("E172", "Borrowed results cannot be generic storage arguments", node)
        if ty.name in {"Arena", "NativeAllocator", "Allocator", "SystemAllocator"}:
            self.fail("E172", "Allocation authorities cannot be generic storage arguments", node)
        if ty.args:
            for argument in self.type_arguments(self.application(ty, node), ty):
                self.check_argument(argument, parameters, node)
        elif ty.name == "buffer" and ty.elem is not None:
            self.check_argument(ty.elem, parameters, node)
        elif ty.name not in _DATA_SCALARS and ty.name not in parameters and ty.name not in self.concrete:
            declaration = self.declarations.get(ty.name)
            if declaration is None or declaration.kind not in _DATA_DECLARATIONS or ty.name in self.templates:
                self.fail("E130", f"{ty} is not an admitted generic data argument", node)

    def check_field_type(self, ty, parameters, node):
        if mentions_ref(ty): self.fail("E172", "Borrowed results cannot be stored in fields or variant payloads", node)
        if ty.name in {"Arena", "NativeAllocator", "Allocator", "SystemAllocator"}:
            self.fail("E172", f"{ty.name} cannot be stored in generic records or enums", node)
        if ty.name in self._template_integers and ty.elem is None and not ty.args:
            self.fail("E130", f"Integer parameter {ty.name} is not a type", node)
        if ty.args:
            declaration = self.application(ty, node)
            for parameter, argument in zip(self.parameters(declaration), ty.args):
                if not _is_integer(parameter):
                    self.check_argument(argument, parameters, node)
                elif argument.name == "@usize":
                    self.check_length_symbols(argument.size, node)
                elif argument.name not in self._template_integers:
                    self.fail("E130", f"Expected an integer argument, found type {argument}", node)
        elif ty.name in self.templates:
            self.application(ty, node)
        elif ty.name == "slice":
            self.fail("E120", "Views cannot be embedded in generic records or enums", node)
        elif ty.name in {"array", "error", "buffer"}:
            if ty.elem is None:
                self.fail("E102", f"Unknown type {ty.name}", node)
            if ty.name == "array":
                self.check_length_symbols(ty.size, node, affine.MAX_ARRAY)
            if ty.name == "error" and ty.elem == VOID:
                return
            self.check_field_type(ty.elem, parameters, node)
        else:
            declaration = self.declarations.get(ty.name)
            if ty.name not in _DATA_SCALARS | parameters | {"IO", "ByteBuf"} and (
                    declaration is None or declaration.kind == "fn"):
                self.fail("E102", f"Unknown or non-storable field type {ty}", node)

    def check_length_symbols(self, size, node, maximum=affine.MAX_VALUE):
        size = affine.as_affine(size)
        if not size.terms:
            affine.concrete(size, node.token, maximum)
        elif not {name for name, _ in size.terms} <= self._template_integers:
            self.fail("E180", "Array lengths and integer arguments may only reference integer comptime parameters", node)

    def check_templates(self, reserved_names):
        for declaration in self.templates.values():
            source_name = self.source_name(declaration)
            if source_name in reserved_names:
                self.fail("E104", f"Reserved declaration name {source_name}", declaration)
            parameters = set()
            for parameter in self.parameters(declaration):
                if parameter.attrs["type"] not in (Ty("Type"), _USIZE):
                    self.fail("E130", "Generic data parameters must be comptime Type or comptime usize", parameter)
                # The loader already checks shadowing against the declaring
                # module's names before it combines declarations across modules.
                shadows = not parameter.token.file and parameter.value in self.declarations
                if parameter.value in parameters or parameter.value in reserved_names or shadows:
                    self.fail("E104", f"Duplicate or reserved type parameter {parameter.value}", parameter)
                parameters.add(parameter.value)
            integers = {parameter.value for parameter in self.parameters(declaration) if _is_integer(parameter)}
            self._template_integers = integers
            parameters = parameters - integers
            for condition in affine.constraints(declaration.attrs.get("constraints", []), integers):
                if not condition.terms and condition.constant < 0:
                    self.fail("E182", "Unsatisfied compile-time constraint", declaration)
            if declaration.kind == "enum" and not declaration.children:
                self.fail("E190", "An enum must declare at least one variant", declaration)
            names = set()
            for field in declaration.children:
                if field.value in names:
                    self.fail("E104", f"Duplicate field or variant {field.value}", field)
                names.add(field.value)
                ty = field.attrs["type"]
                if declaration.kind != "enum" or ty != VOID:
                    self.check_field_type(ty, parameters, field)

    def dependencies(self, node):
        parameters = {param.value for param in node.attrs.get("type_params", ())}
        pending = [field.attrs["type"] for field in reversed(node.children)]
        while pending:
            ty = pending.pop()
            if ty.name not in parameters and ty.name in self.declarations:
                found = self.declarations[ty.name]
                if found.kind != "fn":
                    yield found
            pending.extend(reversed(ty.args))
            if ty.elem is not None:
                pending.append(ty.elem)

    def declaration_order(self, declarations, dependencies):
        visited = set()
        for node in declarations.values():
            if node.kind == "fn" or node.value in visited:
                continue
            active = {node.value}
            stack = [(node, dependencies(node))]
            while stack:
                current, edges = stack[-1]
                other = next(edges, None)
                if other is None:
                    stack.pop()
                    active.remove(current.value)
                    visited.add(current.value)
                    yield current
                elif other.value in active:
                    name = self.source_name(other)
                    self.fail("E121", f"Recursive value type {name} has no finite specialization", other)
                elif other.value not in visited:
                    active.add(other.value)
                    stack.append((other, dependencies(other)))

    def check_storage_depth(self, program):
        declarations = {node.value: node for node in program.children
                        if node.kind in _DATA_DECLARATIONS | {"context"}}
        depths = {}

        def leaf(ty):
            wrappers = 0
            while ty.elem is not None:
                wrappers += 1
                ty = ty.elem
            return ty.name, wrappers

        def edges(node):
            for field in node.children:
                name, _ = leaf(field.attrs["type"])
                if name in declarations:
                    yield declarations[name]

        def depth(ty):
            name, wrappers = leaf(ty)
            levels, generic = depths.get(name, (0, False))
            return levels + wrappers, generic

        def require_fit(levels, generic, site):
            if generic and levels > _MAX_STORAGE_DEPTH:
                self.fail("E183", f"Generic data storage exceeds {_MAX_STORAGE_DEPTH} nested levels", site)

        for node in self.declaration_order(declarations, edges):
            levels, generic = 1, node.value in self.concrete
            for field in node.children:
                child_depth, child_generic = depth(field.attrs["type"])
                levels = max(levels, child_depth + 1)
                generic |= child_generic
            require_fit(levels, generic, self.sites.get(node.value, node))
            depths[node.value] = levels, generic

        pending = list(program.children)
        while pending:
            node = pending.pop()
            attrs = node.attrs
            if not attrs:  # most expression nodes carry no attributes
                pending.extend(node.children)
                continue
            for key in ("type", "return", "key_policy_type"):
                ty = attrs.get(key)
                if ty is not None:
                    require_fit(*depth(ty), node)
            pending.extend(node.children)
            for key in ("params", "body", "else", "arms"):
                pending.extend(attrs.get(key, ()))
            pending.extend(attrs.get("fields", {}).values())

    def source_name(self, declaration):
        return self.program.attrs.get("type_spellings", {}).get(declaration.value, declaration.value)

    def display_application(self, name, arguments, site):
        length = len(name) + 2 + sum(map(len, arguments)) + 2 * max(0, len(arguments) - 1)
        if length > _MAX_DISPLAY_LENGTH:
            self.fail("E183", f"Generic data display name exceeds {_MAX_DISPLAY_LENGTH} characters", site)
        return f"{name}({', '.join(arguments)})"

    def display_type(self, ty, site):
        if ty.name == "@usize":
            return str(ty.size)
        if ty.name == "buffer":
            return self.display_application("Buffer", [self.display_type(ty.elem, site)], site)
        if ty.name in self.concrete:
            return self.concrete[ty.name].attrs["display_name"]
        if ty.name in self.declarations:
            return self.source_name(self.declarations[ty.name])
        return str(ty)

    def depends(self, ty, symbolic):
        return (ty.name in symbolic
                or (ty.name == "@usize" and isinstance(ty.size, affine.Affine))
                or (ty.elem is not None and self.depends(ty.elem, symbolic))
                or any(self.depends(arg, symbolic) for arg in ty.args))

    def fields(self, declaration, arguments, symbolic):
        mapping = {param.value: arg for param, arg in zip(self.parameters(declaration), arguments, strict=True)}
        return [Node(field.kind, field.token, field.value, attrs={
            **field.attrs, "type": self.resolve(field.attrs["type"], field, mapping, symbolic),
        }) for field in declaration.children]

    def symbolic_declaration(self, ty, node, symbolic):
        declaration = self.application(ty, node)
        fields = self.fields(declaration, ty.args, symbolic)
        return Node(declaration.kind, declaration.token, declaration.value, fields,
                    {"module_id": declaration.attrs.get("module_id", 0)})

    def resolve(self, ty, node, mapping, symbolic):
        if ty.args or ty.name in self.templates:
            declaration = self.application(ty, node)
            arguments = []
            for parameter, argument in zip(self.parameters(declaration), ty.args):
                if _is_integer(parameter):
                    arguments.append(self.integer_argument(argument, node, mapping))
                    continue
                self.check_argument(argument, mapping.keys() | symbolic, node)
                argument = self.resolve(argument, node, mapping, symbolic)
                if argument.name == "@usize":
                    self.fail("E130", f"Expected a type argument, found integer {argument}", node)
                arguments.append(argument)
            arguments = tuple(arguments)
            self.prove_requirements(declaration, arguments, node)
            if any(self.depends(arg, symbolic) for arg in arguments):
                return Ty(ty.name, args=arguments)
            return self.instantiate(declaration, arguments, node)
        if ty.name in mapping and ty.elem is None:
            return mapping[ty.name]
        if ty.name in symbolic and ty.elem is None:
            return ty
        if ty.elem is not None:
            size = ty.size
            if mapping and isinstance(size, affine.Affine):
                size = size.substitute(self.integer_mapping(mapping), node.token)
                if not size.terms:
                    size = affine.concrete(size, node.token, affine.MAX_ARRAY)
            return Ty(ty.name, self.resolve(ty.elem, node, mapping, symbolic), size)
        return ty

    def instantiate(self, declaration, arguments, site):
        identity = (declaration.value, arguments)
        if identity in self.instances:
            return self.instances[identity]
        if len(self.instances) >= affine.MAX_SPECIALIZATIONS:
            self.fail("E183", "Module exceeds 256 generic data specializations", site)
        instance = Ty(f"@data_{len(self.instances)}")
        self.instances[identity] = instance
        self.sites[instance.name] = site
        display = self.display_application(self.source_name(declaration),
                                           [self.display_type(arg, site) for arg in arguments], site)
        self.checked_arguments.extend((argument, site) for argument in arguments if argument.name != "@usize")
        fields = self.fields(declaration, arguments, frozenset())
        self.concrete[instance.name] = Node(declaration.kind, declaration.token, instance.name,
                                            fields, {"display_name": display,
                                                     "module_id": declaration.attrs.get("module_id", 0)})
        return instance

    def rewrite(self, node, symbolic=frozenset()):
        if node.kind == "fn":
            symbolic = {p.value for p in node.attrs["params"]
                        if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")}
            self.integers = {p.value for p in node.attrs["params"] if p.attrs["comptime"] and _is_integer(p)}
            try:
                self.assumptions = affine.constraints(node.attrs.get("constraints", []), self.integers)
            except Fault:
                self.assumptions = []  # The checker reports the malformed where clause.
        if node.attrs:  # most expression nodes carry no attributes
            for key in ("type", "return", "key_policy_type"):
                ty = node.attrs.get(key)
                if ty is not None:
                    node.attrs[key] = self.resolve(ty, node, {}, symbolic)
        if node.kind == "record":
            instance = node.attrs.pop("instance_type", None)
            if instance is not None or node.value in self.templates:
                ty = self.resolve(instance or Ty(node.value), node, {}, symbolic)
                node.value = ty.name
                if ty.args:
                    node.attrs["instance_type"] = ty
        if node.kind == "arm":
            instance = node.attrs.pop("enum_type", None)
            if instance is not None or node.attrs["enum"] in self.templates:
                ty = self.resolve(instance or Ty(node.attrs["enum"]), node, {}, symbolic)
                node.attrs["enum"] = ty.name
                if ty.args:
                    node.attrs["enum_type"] = ty
        if node.kind == "call":
            self.rewrite_call(node, symbolic)
        for child in node.children:
            self.rewrite(child, symbolic)
        if not node.attrs:
            return
        for key in ("params", "body", "else", "arms"):
            for child in node.attrs.get(key, ()):
                self.rewrite(child, symbolic)
        for child in node.attrs.get("fields", {}).values():
            self.rewrite(child, symbolic)

    def rewrite_call(self, node, symbolic):
        callee = node.children[0]
        if callee.kind == "member":
            owner = callee.children[0]
            head = owner.children[0] if owner.kind == "call" else owner
            if head.kind == "name" and head.value in self.templates:
                declaration = self.templates[head.value]
                if declaration.kind != "enum":
                    self.fail("E190", f"{self.source_name(declaration)} is not an enum", owner)
                ty = self.resolve(type_operand(owner), owner, {}, symbolic)
                callee.value = callee.token.text  # Variant names are local to the enum.
                callee.children[0] = Node("name", owner.token, ty.name,
                                          attrs={"applied_type": ty} if ty.args else {})
        if callee.kind == "name" and callee.value in {"buffer_reserve", "slab_reserve", "arena_reserve", "allocator_reserve"} and len(node.children) > TYPE_OPERAND_POSITIONS[callee.value] + 1:
            position = TYPE_OPERAND_POSITIONS[callee.value] + 1
            argument = node.children[position]
            if argument.kind == "call" and argument.children[0].value in self.templates:
                ty = self.resolve(type_operand(argument), argument, {}, symbolic)
                node.children[position] = Node("name", argument.token, ty.name,
                                        attrs={"comptime_type": ty} if ty.args else {})

    def fork(self):
        result = copy.copy(self)
        result.instances = self.instances.copy()
        result.concrete = clone_ast(self.concrete)
        result.sites = self.sites.copy()
        result.checked_arguments = self.checked_arguments.copy()
        return result

    def run(self, reserved_names, *, _owned=False):
        if not self.templates:
            return self.program, ()
        self.check_templates(reserved_names)
        for _ in self.declaration_order(self.declarations, self.dependencies):
            pass
        # Only the unexposed no-cache parser path may consume declaration
        # graphs. Parser declarations have separate mutable graphs; the loader
        # adds only immutable identity/type metadata. Preserve the root token
        # boundary, and keep generic/foreign/capability functions on copying.
        program = copy.copy(self.program)
        program.children = []
        for node in self.program.children:
            if node.attrs.get("type_params"):
                continue
            transfer = (_owned and node.kind == "fn"
                        and node.token is not self.program.token
                        and not node.attrs.get("foreign")
                        and not node.attrs.get("constraints")
                        and node.attrs.get("using") is None
                        and not any(param.attrs.get("comptime")
                                    for param in node.attrs.get("params", ())))
            concrete = node if transfer else clone_ast(node)
            self.integers, self.assumptions = frozenset(), []
            self.rewrite(concrete)
            program.children.append(concrete)
        program.children.extend(self.concrete.values())
        self.check_storage_depth(program)
        return program, self.checked_arguments
