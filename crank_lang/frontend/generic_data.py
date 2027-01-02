"""Elaborate explicit generic records and enums to ordinary nominal types."""
import copy
import re

from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES
from crank_lang.semantics import affine
# Raw pointers and C function pointers (c_interop): one word, no declaration.
_MACHINE_WORD_TYPES = frozenset(("Ptr", "MutPtr", "NullablePtr", "NullableMutPtr", "CFn"))
from crank_lang.frontend.frontend import (Diagnostic, Fault, Node, Ty, cell_element, clone_ast, TYPES, VOID,
                                          type_operand, TYPE_OPERAND_POSITIONS, ViewTypes, mentions_ref)

# For incremental/program_join.py: a module that is lowered alone and joined with others later
# numbers the copies of generic types and functions by what they are, not by how many came before.
# Off for every ordinary build, whose names and output stay as they are.
CONTENT_NAMES = [False]


def _instance_number(identity):
    """A number for the whole identity: the declaration with its module, and every argument."""
    from hashlib import sha256
    return int(sha256(repr(identity).encode()).hexdigest()[:15], 16)



_DATA_SCALARS = TYPES - {"void", "Type", "ByteBuilder"}
# One 128-bit block per lane type. A portable vector holds one or two blocks.
_LANES_PER_BLOCK = {Ty(name): 128 // row.bits for name, row in INTEGER_TYPES.items() if name in FIXED_WIDTH_INTEGERS}
_LANES_PER_BLOCK.update({Ty("f32"): 4, Ty("f64"): 2})
_ATOMIC_CELL_TYPE = re.compile(r"(^|_)AtomicCell$")
# What the task forms put before the name of the function that a spawn runs (task_forms.wrapper).
_SPAWNED = re.compile(r"\b(?:__task_spawn_(?:(?:signalled|tracked)_checked|signalled|tracked|checked|plain|deadline)_)+")
_DATA_DECLARATIONS = {"type", "enum"}
_MAX_STORAGE_DEPTH = 64
_STORAGE_TYPES = ("type", "return", "key_policy_type")
_STORAGE_NESTED = ("params", "body", "else", "arms")
_REWRITTEN_TYPES = frozenset({"type", "return", "key_policy_type"})
_REWRITTEN_NESTED = frozenset({"params", "body", "else", "arms", "fields"})
_BARE_LEAVES = frozenset({"name", "literal"})
_STORAGE_ATTRIBUTES = frozenset((*_STORAGE_TYPES, *_STORAGE_NESTED, "fields"))
_MAX_DISPLAY_LENGTH = 4096
_NO_NAMES = frozenset()


def vector_block_lanes(element):
    """Number of lanes per 128-bit block for a checked SIMD element type."""
    return _LANES_PER_BLOCK[element]


def valid_vector_shape(shape):
    """Check a concrete vector after alias resolution or specialization."""
    lanes = _LANES_PER_BLOCK.get(shape.elem)
    return lanes is not None and shape.size in (lanes, 2 * lanes)


def _dyn_marks(declaration):
    """Symbolic and concrete instances must agree on field loans and copy restrictions."""
    return {key: True for key in ("dyn_fields", "exclusive_fields") if declaration.attrs.get(key)}


def _atomic_mark(declaration):
    """Instances keep the base:atomic mark that selects E764 over E206."""
    return {"base_atomic": True} if declaration.attrs.get("base_atomic") else {}


def _variant_mark(declaration, display=None):
    """Instances of a variant's named-field record keep its mark and the variant's name."""
    if not declaration.attrs.get("variant_record"): return {}
    return {"variant_record": True, "display_name": display or declaration.attrs["display_name"]}


def _substitute(ty, mapping):
    """ty with each type parameter in mapping replaced by its argument."""
    if ty.name in mapping and ty.elem is None: return mapping[ty.name]
    if ty.elem is None and not ty.args: return ty
    return Ty(ty.name, ty.elem and _substitute(ty.elem, mapping), ty.size,
              tuple(_substitute(argument, mapping) for argument in ty.args))


class GenericData(ViewTypes):
    def __init__(self, program):
        self.program = program
        self.declarations = {}
        self.templates = {}
        self.reference_templates = set()
        self.trait_dispatch = {}
        self.trait_supers = {}
        self.instances = {}
        self.applications = {}  # the template and the arguments of each instance
        self.levels = {}  # how deep the types of each instance nest, itself included
        self.concrete = {}
        self.sites = {}
        # What each application resolved to without a mapping, by the application and the
        # comptime names in scope. This generic data's own; a fork takes a copy.
        self.resolved = {}
        self.symbolic_fields = {}
        self.checked_arguments = []
        self.invalid_cells = {}
        self.bounded = False
        # Whether an instance is applied to a distinct type, so that erasure can make two
        # instances one type (distinct_types.clash).
        self.may_unify = False
        # Whether some constructor leaves out its type arguments (open_constructor).
        self.has_open = False
        # While run rewrites the program: each written type slot rewrite resolved, with its
        # node, for check_storage_depth. None otherwise, so other callers of rewrite keep nothing.
        self.storage_slots = None
        for node in program.children:
            if node.kind not in _DATA_DECLARATIONS | {"context", "fn"}:
                continue
            tag = node.attrs.get("trait_dispatch")
            if tag:
                self.trait_dispatch[tag] = node
                if not tag[1]: self.trait_supers[tag[0]] = node.attrs["trait_supers"]
            previous = self.declarations.get(node.value)
            if previous is not None and (previous.attrs.get("type_params") or node.attrs.get("type_params")):
                self.fail("E104", f"Duplicate declaration {node.value}", node)
            self.declarations.setdefault(node.value, node)
            if node.attrs.get("type_params"):
                self.templates[node.value] = node
                if any(field.attrs["type"].name == "ref" for field in node.children):
                    self.reference_templates.add(node.value)

    def fail(self, code, message, node):
        raise Fault(code, message, node.token)

    def parameters(self, declaration):
        return declaration.attrs["type_params"]

    def application(self, ty, node):
        declaration = self.templates.get(ty.name)
        if ty.name == "fn":
            self.fail("E130", f"{ty} is a function type, which generic data and generic arguments do not take yet", node)
        if declaration is None:
            self.fail("E130", f"{ty.name} is not a generic record or enum", node)
        count = len(self.parameters(declaration))
        if count != len(ty.args):
            self.fail("E130", f"{self.source_name(declaration)} expects {count} type arguments, found {len(ty.args)}", node)
        return declaration

    @staticmethod
    def invalid_reference_target(node, reference, source, kind):
        # The application, the ref field and the incompatible part of its
        # target can be in three different modules.
        notes = []
        if reference.token != node.token:
            notes.append((f"Reference field {reference.value} declared here", reference.token))
        if source.token != reference.token and source.token != node.token:
            notes.append(("The borrowed type contains this field or payload", source.token))
        if kind == "slice":
            hint = "A slice already borrows its elements. Pass it separately or store it directly in a slice field."
        elif kind == "error":
            hint = "Handle the error with try or catch before borrowing the successful value."
        elif kind == "ref":
            hint = "Borrow the underlying value directly instead of borrowing another reference."
        else:
            hint = "Pass the non-storable value separately and borrow only the data the record needs."
        what = {"slice": "a slice", "error": "a fallible result", "ref": "another reference",
                "dyn": "a trait view", "context": "a context"}.get(kind, kind)
        if source is not reference: what = "a type containing " + what
        raise Fault("E172", f"Reference field {reference.value} cannot borrow {what}",
                    node.token, hint, notes=tuple(notes))

    def check_reference_target(self, target, node, reference):
        # A non-storable field can be hidden behind ordinary records or
        # substituted enum payloads even when there is no concrete use.
        # Walk shared shapes once. Type parameters are checked on substitution.
        pending, seen = [(target, reference)], set()
        while pending:
            held, source = pending.pop()
            if held in seen: continue
            seen.add(held)
            if held.name in {"buffer", "array"} and held.elem is not None:
                pending.append((held.elem, source))
                continue
            declaration = self.value_declaration(held)
            if held.name in {"slice", "error", "ref", "ByteBuilder", "IO"}:
                self.invalid_reference_target(node, reference, source, held.name)
            if declaration is not None and declaration.kind == "context":
                self.invalid_reference_target(node, reference, source, "context")
            if declaration is None or declaration.kind not in _DATA_DECLARATIONS: continue
            for field, part in self.value_fields(held):
                if field.attrs.get("dyn_trait"):
                    self.invalid_reference_target(node, reference, field, "dyn")
                if part != VOID: pending.append((part, field))

    def check_argument(self, ty, parameters, node):
        if ty.name in _MACHINE_WORD_TYPES: return
        if ty.name == "@simd.Vector": return
        if mentions_ref(ty): self.fail("E172", "Borrowed results cannot be generic storage arguments", node)
        if ty.name in {"Arena", "NativeAllocator", "Allocator", "SystemAllocator"}:
            self.fail("E172", "Allocation authorities cannot be generic storage arguments", node)
        if ty.args:
            self.application(ty, node)
            for argument in ty.args:
                self.check_argument(argument, parameters, node)
        elif ty.name in {"buffer", "slice"} and ty.elem is not None:
            if ty.elem.name == "slice":
                self.fail("E120", "Views cannot be elements of buffers or of other views", node)
            self.check_argument(ty.elem, parameters, node)
        elif ty.name not in _DATA_SCALARS and ty.name not in parameters and ty.name not in self.concrete:
            if "." in ty.name and ty.name.split(".", 1)[0] in parameters:
                owner, name = ty.name.split(".", 1)
                self.fail("E392", f"{owner} has no associated type {name}", node)
            declaration = self.declarations.get(ty.name)
            if declaration is None or declaration.kind not in _DATA_DECLARATIONS or ty.name in self.templates:
                self.fail("E130", f"{ty} is not an admitted generic data argument", node)
        # Check both written applications and the concrete records produced by
        # inference. Either can hide a reference inside an optional value.
        if ty.elem is None and ty.name not in parameters and ty.name not in _DATA_SCALARS and self.holds_reference(ty):
            name = str(ty) if ty.args else self.display_type(ty, node)
            raise Fault("E172", f"{name} holds a reference and cannot be a type argument", node.token,
                        "Keep the record in a local or a parameter, or pass the values it refers to.",
                        notes=self.reference_notes(ty))

    def check_field_type(self, ty, parameters, node, view_ok=False):
        if ty.name == "@simd.Vector": return
        if ty.name == "ref" and node.kind == "field" and view_ok:
            # Validate the written shape first (including generic arity).
            # stored_view checks pointees once all field shapes are known.
            if ty.elem.name in {"slice", "error", "ref"}:
                self.invalid_reference_target(node, node, node, ty.elem.name)
            self.check_field_type(ty.elem, parameters, node)
            return
        if mentions_ref(ty): self.fail("E172", "Borrowed results cannot be stored in fields or variant payloads", node)
        if ty.name in {"Arena", "NativeAllocator", "Allocator", "SystemAllocator"}:
            self.fail("E172", f"{ty.name} cannot be stored in generic records or enums", node)
        if ty.args:
            self.application(ty, node)
            for argument in ty.args:
                self.check_argument(argument, parameters, node)
        elif ty.name in self.templates:
            self.application(ty, node)
        elif ty.name == "slice":
            # A generic record may hold a view field; the frontend checks each
            # instance's fields and origins like a non-generic record's.
            if not view_ok or ty.elem is None:
                self.fail("E120", "Views can be fields or payloads, not elements of arrays, buffers or other views", node)
            self.check_field_type(ty.elem, parameters, node)
        elif ty.name in {"array", "error", "buffer"}:
            if ty.elem is None:
                self.fail("E102", f"Unknown type {ty.name}", node)
            if ty.name == "array":
                affine.concrete(affine.as_affine(ty.size), node.token, affine.MAX_ARRAY)
            if ty.name == "error" and ty.elem == VOID:
                return
            self.check_field_type(ty.elem, parameters, node)
        else:
            declaration = self.declarations.get(ty.name)
            if ty.name not in _DATA_SCALARS | parameters | {"IO", "ByteBuilder"} and (
                    declaration is None or declaration.kind == "fn"):
                self.fail("E102", f"Unknown or non-storable field type {ty}", node)

    def applied_fields(self, ty):
        """(field, type) pairs of a generic application with its arguments substituted.
        Unlike fields(), this creates no instance, so emitted code is unchanged."""
        declaration = self.templates.get(ty.name)
        if declaration is None: return []
        mapping = {param.value: arg for param, arg in zip(self.parameters(declaration), ty.args)}
        return [(field, _substitute(field.attrs["type"], mapping)) for field in declaration.children]

    def value_declaration(self, ty):
        if ty.args: return self.templates.get(ty.name)
        return self.concrete.get(ty.name) or self.declarations.get(ty.name)

    def value_fields(self, ty):
        if ty.args: return self.applied_fields(ty)
        return [(field, field.attrs["type"]) for field in self.value_declaration(ty).children]

    def stored_view(self, held, node, field):
        """The view-carrying value that a container in held would store, such as Cursor(T)
        in Box(Buffer(Cursor(T))), or a record with a mut view, or None. Only generic types
        are entered: the frontend checks the fields of ordinary types and of each instance."""
        seen, pending = set(), [(field, held)]
        while pending:
            field, held = pending.pop()
            contained = held.name in {"array", "buffer", "error", "slice"}
            while held.name in {"array", "buffer", "error", "slice"}: held = held.elem
            if held.name == "ref":
                # A nested application such as Pick([]T) can already be invalid
                # inside an unused template, before concrete instances exist.
                self.check_reference_target(held.elem, node, field)
            if contained and self.view_value(held) or self.mut_view_record(held): return held
            if held in seen: continue
            seen.add(held)
            pending.extend(self.applied_fields(held))
        return None

    def refuse_stored_view(self, declaration, fields, node=None):
        """E713 for a field that keeps a view in a container or copies a mut view, and for
        an enum that holds a view in one payload and owns storage in another."""
        enum = declaration is not None and declaration.kind == "enum"
        for field, ty in fields:
            if enum and self.holds_reference(ty):
                name = str(ty) if ty.args else self.display_type(ty, node or field)
                self.refuse_reference_payload(ty, name, node or field)
            held = self.stored_view(ty, node or field, field)
            if held is not None:
                what = "enum" if self.view_enum(held) else "record"
                self.fail("E713", f"View-carrying {what} {held} cannot be stored in another value type", node or field)
        if enum and any(ty.name == "slice" or self.view_value(ty) for _, ty in fields):
            from crank_lang.semantics.ownership import owns
            owned = next((field for field, ty in fields if owns(ty, self.declarations)), None)
            if owned is not None:
                self.fail("E713", f"An enum with a view payload cannot also own storage in {owned.value}", node or owned)

    def check_templates(self, reserved_names):
        for declaration in self.templates.values():
            source_name = self.source_name(declaration)
            if source_name in reserved_names:
                self.fail("E104", f"Reserved declaration name {source_name}", declaration)
            parameters = set()
            for parameter in self.parameters(declaration):
                if parameter.attrs["type"] != Ty("Type"):
                    self.fail("E130", "Generic data parameters must be comptime Type", parameter)
                # The loader already checks shadowing against the declaring
                # module's names before it combines declarations across modules.
                shadows = not parameter.token.file and parameter.value in self.declarations
                if parameter.value in parameters or parameter.value in reserved_names or shadows:
                    self.fail("E104", f"Duplicate or reserved type parameter {parameter.value}", parameter)
                parameters.add(parameter.value)
            if declaration.attrs.get("bounds"):
                self.bounded = True
                for traits in declaration.attrs["bounds"].values():
                    for trait in traits:
                        if trait not in self.trait_supers:
                            self.fail("E220", f"Unknown trait {trait}", declaration)
            if declaration.kind == "enum" and not declaration.children:
                self.fail("E190", "An enum must declare at least one variant", declaration)
            names = set()
            for field in declaration.children:
                if field.value in names:
                    self.fail("E104", f"Duplicate field or variant {field.value}", field)
                names.add(field.value)
                ty = field.attrs["type"]
                if field.attrs.get("dyn_trait"): continue  # Checked with the declared trait slots.
                if field.attrs.get("mutable") and ty.name != "slice":
                    raise Fault("E172", f"A record cannot hold mut {ty}", field.token,
                                f"Only a view may be writable, as in {field.value}: mut []T or {field.value}: mut dyn Trait. "
                                f"Write {field.value}: {ty} to store the value itself.")
                if ty.name == "ref" and (declaration.kind != "type" or declaration.attrs.get("variant_record")):
                    raise Fault("E172", "Only a record can hold a reference", field.token,
                                "Keep the reference in a parameter or a local, or store the value itself.")
                if declaration.kind != "enum" or ty != VOID:
                    self.check_field_type(ty, parameters, field, view_ok=True)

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

    def check_storage_depth(self, program, rewritten=None):
        """E183 for a layout with generic data that nests past the storage limit.

        rewritten is (count, slots) when rewrite has just visited the first count children
        of program and kept every written type slot under them: those children are then
        only walked to report a fault, never to find that there is none."""
        declarations = {node.value: node for node in program.children
                        if node.kind in _DATA_DECLARATIONS | {"context"}}
        depths = {}
        # The levels of each declaration whose layout involves generic data: only a type
        # that ends in one of these can be refused.
        limited = {}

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
            if generic: limited[node.value] = levels
        if not limited:
            return  # no layout involves generic data, so no slot can be refused

        def unfit(ty):
            """Whether require_fit(*depth(ty), ...) would refuse ty."""
            wrappers = 0
            while ty.elem is not None:
                wrappers += 1
                ty = ty.elem
            levels = limited.get(ty.name)
            return levels is not None and levels + wrappers > _MAX_STORAGE_DEPTH

        def walk(pending):
            """Refuse the first unfit slot under these nodes, last node first."""
            pop, extend = pending.pop, pending.extend
            has_no_storage_attributes = _STORAGE_ATTRIBUTES.isdisjoint
            while pending:
                node = pop()
                children = node.children
                if children: extend(children)
                attrs = node.attrs
                # Checked expression nodes usually carry only inferred metadata.
                # The depth limit uses written type slots and the nested ASTs.
                if not attrs or has_no_storage_attributes(attrs):
                    continue
                for key in _STORAGE_TYPES:
                    if key in attrs:
                        ty = attrs[key]
                        if ty is not None and unfit(ty):
                            require_fit(*depth(ty), node)
                for key in _STORAGE_NESTED:
                    if key in attrs: extend(attrs[key])
                if "fields" in attrs:
                    extend(attrs["fields"].values())

        if rewritten is None:
            walk(list(program.children))
            return
        # The walk takes the last child first, so the children after the rewritten ones
        # come first here as they do in the walk of the whole program.
        count, slots = rewritten
        walk(program.children[count:])
        for ty, _ in slots:
            if unfit(ty):
                # The walk of the whole program decides, and reports the slot it meets first.
                walk(program.children[:count])
                return

    def source_name(self, declaration):
        if declaration.attrs.get("variant_record"): return declaration.attrs["display_name"]
        return self.program.attrs.get("type_spellings", {}).get(declaration.value, declaration.value)

    def display_application(self, name, arguments, site):
        length = len(name) + 2 + sum(map(len, arguments)) + 2 * max(0, len(arguments) - 1)
        if length > _MAX_DISPLAY_LENGTH:
            fault = Fault("E183", f"Generic data display name exceeds {_MAX_DISPLAY_LENGTH} characters", site.token)
            fault.long_name = True  # in a chain of copies the lowerer names the chain instead
            raise fault
        return f"{name}({', '.join(arguments)})"

    def readable(self, text):
        """A diagnostic's text with each generated type name spelled as the source does.

        Types reach messages through str(ty), under the names the compiler gave
        them: m1__Shape, @template_0_Slot(T), the instance @data_3, and Shape@Rect
        for the record behind a variant's named fields, shown as Shape.Rect or
        Slot(i32).Full. A spawned call goes to a function that the task forms made,
        such as __task_spawn_checked_work, which reads as the function that it runs.
        """
        if "@" not in text and "__" not in text: return text
        def instance(match):
            if match[0] not in self.concrete: return match[0]
            if not self.concrete[match[0]].attrs.get("variant_record"): return self.concrete[match[0]].attrs["display_name"]
            name, arguments = self.applications[match[0]]
            return f"{name}({', '.join(self.display_type(argument, None) for argument in arguments)})"
        text = re.sub(r"@data_\d+", instance, text)
        text = _SPAWNED.sub("", text)
        text = re.sub(r"@template_\d+_|\bm\d+__", "", text)
        for record in [name for name, node in self.declarations.items() if node.attrs.get("variant_record")]:
            enum, variant = re.sub(r"^(@template_\d+_|m\d+__)", "", record).split("@")
            for match in reversed(list(re.finditer(rf"\b{enum}@{variant}\b", text))):
                end, depth = match.end(), 0
                if text[end:end + 1] == "(":
                    for end in range(end, len(text)):
                        depth += {"(": 1, ")": -1}.get(text[end], 0)
                        if not depth: break
                    end += 1
                text = f"{text[:match.start()]}{enum}{text[match.end():end]}.{variant}{text[end:]}"
        return text

    def spell(self, diagnostic):
        """Give a diagnostic the names of the source: in its message, its hint and its notes."""
        diagnostic.message, diagnostic.hint = self.readable(diagnostic.message), self.readable(diagnostic.hint)
        if diagnostic.notes: diagnostic.notes = tuple((self.readable(text), token) for text, token in diagnostic.notes)

    def display_type(self, ty, site):
        if ty == Ty(ty.name) and ty.name in {"array", "buffer", "slice"}:
            return ty.name  # not that type: a name of the source, as in the match arm buffer.Full
        if ty.name == "buffer":
            return self.display_application("Buffer", [self.display_type(ty.elem, site)], site)
        if ty.name in self.concrete:
            return self.concrete[ty.name].attrs["display_name"]
        if ty.name in self.declarations:
            return self.source_name(self.declarations[ty.name])
        return str(ty)

    def depends(self, ty, symbolic):
        return (ty.name in symbolic
                or (ty.name == "@simd.Vector" and isinstance(ty.size, affine.Affine))
                or (ty.elem is not None and self.depends(ty.elem, symbolic))
                or any(self.depends(arg, symbolic) for arg in ty.args))

    def fields(self, declaration, arguments, symbolic):
        mapping = {param.value: arg for param, arg in zip(self.parameters(declaration), arguments, strict=True)}
        return [Node(field.kind, field.token, field.value, attrs={
            **field.attrs, "type": self.resolve(field.attrs["type"], field, mapping, symbolic),
        }) for field in declaration.children]

    def symbolic_declaration(self, ty, node, symbolic):
        declaration = self.application(ty, node)
        # Member accesses in a generic body repeatedly ask for the same
        # applied record, including nested field types such as Buffer(Entry(V)).
        # Keep only successful substitutions within this compilation and scope.
        # Each use still owns its field nodes and their mutable annotations.
        key = (ty, frozenset(symbolic) if symbolic else _NO_NAMES)
        types = self.symbolic_fields.get(key)
        if types is None:
            fields = self.fields(declaration, ty.args, symbolic)
            self.symbolic_fields[key] = tuple(field.attrs["type"] for field in fields)
        else:
            fields = [Node(field.kind, field.token, field.value, attrs={**field.attrs, "type": held})
                      for field, held in zip(declaration.children, types, strict=True)]
        return Node(declaration.kind, declaration.token, declaration.value, fields,
                    {"module_id": declaration.attrs.get("module_id", 0), **_dyn_marks(declaration),
                     **_atomic_mark(declaration), **_variant_mark(declaration)})

    @staticmethod
    def valid_vector_elements():
        return _LANES_PER_BLOCK.keys()

    def vector(self, shape, node, mapping, symbolic):
        element = self.resolve(shape.elem, node, mapping, symbolic)
        length = shape.size
        if isinstance(length, affine.Affine):
            length = length.substitute(mapping, node.token)
            if not length.terms:
                length = length.constant
        shape = Ty("@simd.Vector", element, length)
        if isinstance(length, affine.Affine):
            return shape
        if self.depends(element, symbolic):
            return shape
        if not valid_vector_shape(shape):
            self.fail("E385", f"Unsupported SIMD shape {shape}", node)
        identity = ("@simd.Vector", shape)
        if identity in self.instances:
            return self.instances[identity]
        instance = Ty(f"@data_{_instance_number(identity) if CONTENT_NAMES[0] else len(self.instances)}")
        self.instances[identity] = instance
        self.levels[instance.name] = 2
        self.sites[instance.name] = node
        field = Node("field", node.token, "lanes", attrs={
            "type": Ty("array", element, length), "private": True, "mutable": False, "align": 16,
        })
        self.concrete[instance.name] = Node("type", node.token, instance.name, [field], {
            "display_name": str(shape), "module_id": -1, "simd_shape": shape,
        })
        return instance

    def resolve(self, ty, node, mapping, symbolic):
        if ty.name == "@simd.Vector":
            return self.vector(ty, node, mapping, symbolic)
        if ty.name in ("Ptr", "MutPtr") and ty.name not in self.templates:
            return Ty(ty.name, args=tuple(self.resolve(arg, node, mapping, symbolic) for arg in ty.args))
        if ty.name in _MACHINE_WORD_TYPES:
            return ty  # a raw or C function pointer names no generic declaration
        if ty.name == "fn" and ty.size in (None, "own"):
            return Ty("fn", self.resolve(ty.elem, node, mapping, symbolic), ty.size,
                      tuple(self.resolve(arg, node, mapping, symbolic) for arg in ty.args))
        if ty.args or ty.name in self.templates:
            # An application is admitted and resolved by its parts and the comptime names in
            # scope alone. Instances are only added, so one that resolved resolves to the
            # same type again and adds nothing: the site is only read to report a fault or
            # to name where a new instance was first made. A fault is never kept.
            key = None if mapping else (ty, frozenset(symbolic) if symbolic else _NO_NAMES)
            if key is not None:
                result = self.resolved.get(key)
                if result is not None: return result
            declaration = self.application(ty, node)
            for argument in ty.args:
                self.check_argument(argument, mapping.keys() | symbolic, node)
            arguments = tuple(self.resolve(arg, node, mapping, symbolic) for arg in ty.args)
            if ty.name in self.reference_templates:
                # A concrete type can be discovered late, while checking or
                # lowering a generic function, after declaration checking.
                for field, held in self.applied_fields(Ty(ty.name, args=arguments)):
                    if held.name == "ref":
                        self.check_reference_target(held.elem, node, field)
            if any(self.depends(arg, symbolic) for arg in arguments):
                result = Ty(ty.name, args=arguments)
            else:
                result = self.instantiate(declaration, arguments, node)
            if key is not None: self.resolved[key] = result
            return result
        if ty.name in mapping and ty.elem is None:
            return mapping[ty.name]
        if ty.name in symbolic and ty.elem is None:
            return ty
        if ty.elem is not None:
            return Ty(ty.name, self.resolve(ty.elem, node, mapping, symbolic), ty.size)
        return ty

    def instantiate(self, declaration, arguments, site):
        identity = (declaration.value, arguments)
        if identity in self.instances:
            return self.instances[identity]
        # A cell can become concrete during inference or IR specialization.
        # Finish interning any enclosing records before reporting the error
        # so a second use never sees a half-built record.
        if (declaration.attrs.get("base_atomic") and _ATOMIC_CELL_TYPE.search(declaration.value)
                and not cell_element(arguments[0])):
            element = self.display_type(arguments[0], site)
            self.invalid_cells[arguments[0]] = Diagnostic(
                "E760", f"atomic.AtomicCell({element}) is not allowed", site.token,
                "A cell holds bool, an integer, f32 or f64.")
        instance = Ty(f"@data_{_instance_number(identity) if CONTENT_NAMES[0] else len(self.instances)}")
        self.instances[identity] = instance
        self.applications[instance.name] = identity
        self.levels[instance.name] = 1 + max(map(self.nesting, arguments))
        self.sites[instance.name] = site
        display = self.display_application(self.source_name(declaration),
                                           [self.display_type(arg, site) for arg in arguments], site)
        self.checked_arguments.extend((argument, site) for argument in arguments)
        fields = self.fields(declaration, arguments, frozenset())
        self.concrete[instance.name] = Node(declaration.kind, declaration.token, instance.name,
                                            fields, {"display_name": display,
                                                     "type_arguments": arguments,
                                                     "module_id": declaration.attrs.get("module_id", 0),
                                                     **_dyn_marks(declaration),
                                                     **_atomic_mark(declaration), **_variant_mark(declaration, display)})
        return instance

    def nesting(self, ty):
        """How many types are written around each other in ty; a scalar or a plain record has none."""
        if ty.elem is None and not ty.args: return self.levels.get(ty.name, 0)
        return 1 + max(self.nesting(part) for part in (ty.elem, *ty.args) if part is not None)

    def is_application_of(self, ty, template):
        """True if ty applies the generic declaration named template, concretely or symbolically."""
        return (bool(ty.args) and ty.name == template
                or ty.elem is None and self.applications.get(ty.name, (None,))[0] == template)

    def rewrite(self, node, symbolic=frozenset()):
        if node.kind == "fn":
            symbolic = {p.value for p in node.attrs["params"]
                        if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")}
            # Trait signatures can wrap associated types in generic data.
            # Their concrete arguments come from the selected impl.
            symbolic.update(node.attrs.get("trait_types", ()))
            # The same applies to T.Item in a bounded function, including
            # associated types supplied by an inherited trait.
            if node.attrs.get("bounds") and self.trait_dispatch:
                from crank_lang.frontend.traits import associated_types
                symbolic.update(associated_types(self, node))
        attrs = node.attrs
        if attrs and not _REWRITTEN_TYPES.isdisjoint(attrs):  # most expression nodes carry no attributes
            for key in ("type", "return", "key_policy_type"):
                ty = attrs.get(key)
                if ty is not None:
                    node.attrs[key] = ty = self.resolve(ty, node, {}, symbolic)
                    if self.storage_slots is not None: self.storage_slots.append((ty, node))
        if node.kind == "record":
            instance = node.attrs.pop("instance_type", None)
            if instance is None and node.value in self.templates: self.open_constructor(node)
            elif instance is not None:
                ty = self.resolve(instance, node, {}, symbolic)
                node.value = ty.name
                if ty.args:
                    node.attrs["instance_type"] = ty
        if node.kind == "arm":
            # A bare generic name stays as written: checking reads its arguments from the scrutinee.
            instance = node.attrs.pop("enum_type", None)
            if instance is not None:
                ty = self.resolve(instance, node, {}, symbolic)
                node.attrs["enum"] = ty.name
                if ty.args:
                    node.attrs["enum_type"] = ty
        if node.kind == "call":
            self.rewrite_call(node, symbolic)
        for child in node.children:
            # Nothing above applies to a bare name or literal.
            if child.attrs or child.children or child.kind not in _BARE_LEAVES: self.rewrite(child, symbolic)
        if not node.attrs or _REWRITTEN_NESTED.isdisjoint(node.attrs):
            return
        for key in ("params", "body", "else", "arms"):
            for child in node.attrs.get(key, ()):
                self.rewrite(child, symbolic)
        for child in node.attrs.get("fields", {}).values():
            self.rewrite(child, symbolic)

    def open_constructor(self, node):
        """Box { ... } or Option.Some(x) without type arguments: the checker reads them
        from the type its place expects (close_constructor)."""
        node.attrs["open_data"] = self.has_open = True

    def close_constructor(self, node, want):
        """Give an open constructor the type want, if want applies the same generic type."""
        owner = node if node.kind == "record" else node.children[0].children[0]
        if not self.is_application_of(want, owner.value): return False
        del node.attrs["open_data"]
        if node.kind == "record":
            node.value = want.name
            if want.args: node.attrs["instance_type"] = want
        else:
            node.children[0].children[0] = Node("name", owner.token, want.name, attrs={"applied_type": want} if want.args else {})
        return True

    def rewrite_call(self, node, symbolic):
        callee = node.children[0]
        if callee.kind == "member":
            owner = callee.children[0]
            head = owner.children[0] if owner.kind == "call" else owner
            if head.kind == "name" and head.value in self.templates:
                declaration = self.templates[head.value]
                if declaration.kind != "enum":
                    self.fail("E190", f"{self.source_name(declaration)} is not an enum", owner)
                callee.value = callee.token.text  # Variant names are local to the enum.
                if owner.kind == "name": self.open_constructor(node)
                else:
                    ty = self.resolve(type_operand(owner, parameters=symbolic), owner, {}, symbolic)
                    callee.children[0] = Node("name", owner.token, ty.name,
                                              attrs={"applied_type": ty} if ty.args else {})
        if callee.kind == "name" and callee.value in {"buffer.reserve", "slab_reserve", "arena_reserve"} and len(node.children) > TYPE_OPERAND_POSITIONS[callee.value] + 1:
            position = TYPE_OPERAND_POSITIONS[callee.value] + 1
            argument = node.children[position]
            if argument.kind == "call" and argument.children[0].value in self.templates:
                ty = self.resolve(type_operand(argument), argument, {}, symbolic)
                node.children[position] = Node("name", argument.token, ty.name,
                                        attrs={"comptime_type": ty} if ty.args else {})

    def _with_closed_fields(self):
        """Check concrete uses inside unused templates without emitting their layouts."""
        probe = self
        for declaration in self.templates.values():
            symbolic = {param.value for param in self.parameters(declaration)}
            expanded = set()
            for field in declaration.children:
                pending = [field.attrs["type"]]
                while pending:
                    ty = pending.pop()
                    if ty.name in self.templates and not self.depends(ty, symbolic):
                        # Resolving the outer application also checks the types
                        # introduced through substitution into nested fields.
                        if probe is self: probe = self.fork()
                        probe.resolve(ty, field, {}, symbolic)
                    else:
                        # Pair(bool, T) can already contain a closed Pick(bool).
                        # When every argument still depends on a parameter, no
                        # application closes beyond those in the declaration itself.
                        if (ty.name in self.templates and ty not in expanded
                                and any(not self.depends(arg, symbolic) for arg in ty.args)):
                            expanded.add(ty)
                            pending.extend(part for _, part in reversed(self.applied_fields(ty)))
                        pending.extend(reversed(ty.args))
                        if ty.elem is not None: pending.append(ty.elem)
        return probe

    def check_bounds(self, checker):
        """Check each closed application, including those created during lowering.

        Use the source impl table with this fork's concrete records. A nested
        argument can itself have a generic impl or a structural task property.
        The final IR checker no longer has the source trait declarations.
        """
        from crank_lang.frontend.traits import check_bound
        # Only the source checker needs to inspect unused declarations.
        data = self._with_closed_fields() if checker.data is self else self
        context = copy.copy(checker)
        context.data = data
        context.generics = set()
        context.records = {**checker.records, **data.concrete}
        for instance, (name, arguments) in data.applications.items():
            declaration = self.templates[name]
            if declaration.attrs.get("bounds"):
                for parameter, ty in zip(self.parameters(declaration), arguments):
                    check_bound(context, declaration, parameter, ty, data.sites[instance])

    def fork(self):
        result = copy.copy(self)
        result.instances = self.instances.copy()
        result.applications = self.applications.copy()
        result.levels = self.levels.copy()
        result.concrete = clone_ast(self.concrete)
        result.sites = self.sites.copy()
        result.resolved = self.resolved.copy()
        result.symbolic_fields = self.symbolic_fields.copy()
        result.checked_arguments = self.checked_arguments.copy()
        result.invalid_cells = self.invalid_cells.copy()
        return result

    def run(self, reserved_names, *, _owned=False, _share_source_tokens=False):
        if not self.templates and not self.program.attrs.get("has_simd"):
            return self.program, ()
        # Reject cycles before following references through applied template fields.
        for _ in self.declaration_order(self.declarations, self.dependencies):
            pass
        self.check_templates(reserved_names)
        for declaration in self.templates.values():
            self.refuse_stored_view(declaration, [(field, field.attrs["type"]) for field in declaration.children])
        # Only the unexposed no-cache parser path may consume declaration
        # graphs. Parser declarations have separate mutable graphs; the loader
        # adds only immutable identity/type metadata. Preserve the root token
        # boundary, and keep foreign/capability functions on copying. A generic
        # function is consumed too: what the source declared is asked only for the
        # kind and the name of a function, never for its parameters or its body.
        snapshot = clone_ast
        if _share_source_tokens:
            from crank_lang.frontend.frontend import _snapshot_template
            snapshot = _snapshot_template
        program = copy.copy(self.program)
        program.children = []
        self.storage_slots = slots = []
        try:
            for node in self.program.children:
                if node.attrs.get("type_params"):
                    continue
                transfer = (_owned and node.kind in {"fn", "test"}
                            and node.token is not self.program.token
                            and not node.attrs.get("foreign")
                            and not node.attrs.get("constraints")
                            and node.attrs.get("using") is None)
                concrete = node if transfer else snapshot(node)
                self.rewrite(concrete)
                program.children.append(concrete)
        finally:
            self.storage_slots = None
        rewritten = len(program.children)
        program.children.extend(self.concrete.values())
        self.check_storage_depth(program, (rewritten, slots))
        return program, self.checked_arguments
