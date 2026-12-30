"""catch |e|: placing the handler, checking it, and the text of error enum values.

The parser turns "A catch |e| ..." into ordinary statements before the one that
holds it, so ownership, cleanup and every backend see forms they already know:

    let @catch = A
    if enum_is(@catch, error) { let e = enum_take(@catch, error)  block }
    statement over enum_take(@catch, value)          // block form
    statement over @catch catch fallback             // expression form

enum_is and enum_take are the match nodes; on an error union their tag is
"error" or "value". Hoisting A must not change evaluation order, so the catch
has to be the first thing its statement evaluates.
"""
from bisect import bisect_left
from dataclasses import replace
from operator import attrgetter
from pathlib import Path
import re
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_TYPES, BOOL, LEAVING, VOID, Fault, Node, STRING, Token, Ty, deepcopy, lex

HELD = "@catch_"
CAUGHT = "@caught_"
TEXT_INTRINSICS = ("error_message", "error_name")
_TEXT_NAMING_KINDS = frozenset({"name", "member"})
_CALLED_KINDS = frozenset({"name"})
# Exact types of metadata that is none of Node, list, tuple or dict, so it holds no syntax.
_NO_SYNTAX = frozenset({Ty, str, bool, int, float, type(None), Token})


def parse_handler(parser, token, operand, record):
    """The part after "catch" when it binds the error, runs a block or leaves at once."""
    name = None
    if parser.accept("|"): name = parser.ident(); parser.expect("|")
    attrs = {"caught_name": name}
    if parser.t.text in LEAVING:
        attrs["handler"] = leaving_handler(parser, record)
        children = [operand]
    elif parser.t.text == "{":
        if name is None: attrs["block"] = True
        attrs["handler"] = parser.block()
        children = [operand]
    else:
        children = [operand, parser.expr(parser.PRECEDENCE["catch"] + 1, record)]
        hide_binding(children[1], name.text, CAUGHT + str(token.start))
    node = Node("binary", token, "catch", children, attrs)
    parser.caught.append(node)
    return node


def leaving_handler(parser, record):
    """The block that catch fail X, return x, break and continue stand for."""
    outer = len(parser.caught)
    statement = parser.leave(record, ("}", ";", ")", "]", ",", "{"))
    pending = parser.caught[outer:]
    del parser.caught[outer:]
    return [*place_handlers(statement, pending), statement] if pending else [statement]


def nodes_of(root):
    """Every node below root, including those held in attributes."""
    stack = [root]
    while stack:
        value = stack.pop()
        if type(value) is Node or isinstance(value, Node):
            yield value
            if value.children:
                stack.extend(value.children)
            # A resolved type and scalar metadata cannot contain syntax.
            # Push containers in insertion order to retain the same LIFO walk.
            if value.attrs:
                for attr in value.attrs.values():
                    if type(attr) not in _NO_SYNTAX and attr and isinstance(attr, (Node, list, tuple, dict)):
                        stack.append(attr)
        elif isinstance(value, (list, tuple)): stack.extend(value)
        elif isinstance(value, dict): stack.extend(value.values())


def _values_found(roots, kinds, wanted):
    """The members of wanted that a node of one of kinds below roots has as its value.

    The nodes are those of nodes_of. Only whether a value occurs is asked, so
    the walk yields nothing, builds no set of every value and ends with the
    last wanted value."""
    missing = set(wanted)
    found = set()
    if not missing: return found
    stack = [roots]
    pop, push, extend = stack.pop, stack.append, stack.extend
    while stack:
        value = pop()
        if type(value) is Node or isinstance(value, Node):
            if value.kind in kinds and value.value in missing:
                found.add(value.value)
                missing.discard(value.value)
                if not missing: break
            if value.children: extend(value.children)
            if value.attrs:
                for attr in value.attrs.values():
                    # An empty container is not queued either; any other value is refused when it is its turn.
                    if type(attr) not in _NO_SYNTAX and attr: push(attr)
        elif isinstance(value, (list, tuple)): extend(value)
        elif isinstance(value, dict): extend(value.values())
    return found


def hide_binding(fallback, name, hidden):
    """Point the fallback's uses of the binding at a name source cannot spell."""
    for node in nodes_of(fallback):
        if node.kind == "closure" and any(n.kind in {"name", "capture"} and n.value == name for n in nodes_of(node)):
            raise Fault("E314", f"{name} cannot be captured by a closure in a catch fallback", node.token,
                        "Use a handler block, which may build and call the closure itself.")
    for node in nodes_of(fallback):
        if node.kind == "name" and node.value == name: node.value = hidden


def misplaced(node, statement=None):
    name, handler = node.attrs["caught_name"], node.attrs.get("handler")
    form = f"|{name.text}|" if name is not None else "{ ... }" if "block" in node.attrs else handler[-1].token.text
    if statement is not None and statement.kind == "for" and len(statement.children) == 2 and node in nodes_of(statement.children[1:]):
        return Fault("E314", f"catch {form} in the end of a range loop needs a literal start", node.token,
                     f"Bind the end on the line before: let end = ... catch {form} ..., then for {statement.value} in start..end.".replace(" ... ...", " ..."))
    return Fault("E314", f"catch {form} must be the first thing its statement evaluates", node.token,
                 "Bind it with let on a line of its own, then use the result.")


def place_root(node):
    """The variable a name or field chain starts from, else None."""
    while node.kind == "member": node = node.children[0]
    return node.value if node.kind == "name" and node.value != "context" else None


def may_write(node, root):
    """Whether evaluating node could write the variable root: mut access or a method call on it."""
    for n in nodes_of(node):
        if n.kind == "prefix" and n.value == "mut":
            place = n.children[0]
            while place.kind in {"member", "index", "slice"}: place = place.children[0]
            if place.kind == "name" and place.value == root: return True
        if n.kind == "call" and n.children[0].kind == "member" and place_root(n.children[0]) == root: return True
    return False


def operands(node):
    """Operands node always evaluates, in order; [] when it evaluates none up front."""
    kind = node.kind
    if kind == "binary": return node.children[:1] if node.value in {"and", "or", "catch"} else node.children
    if kind == "prefix": return node.children if node.value in {"try", "-", "!", "~"} else []
    if kind in {"cast", "member", "index", "slice", "array"}: return node.children
    if kind == "record": return list(node.attrs["fields"].values())
    if kind == "call":
        callee = node.children[0]
        if callee.kind == "member": return [callee.children[0], *node.children[1:]]
        return node.children[1:] if callee.kind == "name" else []
    return []


def place_handlers(statement, pending):
    """The statements that go before statement, which is rewritten to use their results."""
    waiting = {id(n) for n in pending}
    before, result = [], []

    def name(node, text): return Node("name", node.token, text)

    def lift(node):
        for operand in operands(node):
            if any(id(n) in waiting for n in nodes_of(operand)):
                outside = len(before)
                lift(operand)
                del before[outside:]
                break
            if id(node) in waiting: break
            place = operand.children[0] if operand.kind == "prefix" and operand.value in {"mut", "ref"} else operand
            root = place_root(place)
            if root is not None: before.append(root)
            elif operand.kind != "literal": return
        if id(node) not in waiting: return
        source = node.children[0]
        if any(may_write(source, root) for root in before): return
        waiting.discard(id(node))
        caught = node.attrs.pop("caught_name"); handler = node.attrs.pop("handler", None); node.attrs.pop("block", None)
        held = HELD + str(node.token.start)
        follow = result[-1].attrs["catch_follow"] if result else None
        result.append(Node("bind", node.token, held, [source],
                           {"mutable": False, "type": None, "catch_held": True, "catch_follow": follow}))
        take = lambda tag: Node("enum_take", node.token, None, [name(node, held)], {"tag": tag})
        bind = caught and Node("bind", caught, caught.text, [take("error")], {"mutable": False, "type": None, "caught": caught.text})
        if handler is not None:
            if bind and not any(n.kind in {"name", "capture"} and n.value == caught.text for n in nodes_of(handler)): bind.attrs["unread"] = True
            failed = Node("enum_is", node.token, None, [name(node, held)], {"tag": "error"})
            result.append(Node("if", node.token, None, [failed],
                               {"body": [bind, *handler] if bind else handler, "else": [], "catch_handler": held}))
            node.kind, node.value, node.children = "enum_take", None, [name(node, held)]
            node.attrs["tag"] = "value"
        else:
            hidden = CAUGHT + str(node.token.start)
            if any(n.kind == "name" and n.value == hidden for n in nodes_of(node.children[1])):
                bind.value = hidden
                result.append(bind)
            node.children[0] = name(node, held)
            node.attrs["held_catch"] = hidden
        for item in result: item.attrs["catch_follow"] = item.attrs.get("catch_follow") or held
        # Nothing reads the value of a statement, so a void success may follow a handled failure.
        if handler is not None and statement.kind == "expr" and statement.children[0] is node: result[-1].attrs["may_end"] = True

    if statement.attrs.get("literal_match"): roots = statement.attrs["body"][0].children
    elif statement.kind == "assign":
        target = statement.children[0]
        root = place_root(target)
        roots = [] if root is None else statement.children[1:]
        if statement.value != "=": before.append(root)  # its old value is read first
    elif statement.kind in {"while", "defer"} or statement.attrs.get("borrowed"): roots = []
    elif statement.kind == "for" and len(statement.children) == 2 and statement.children[0].kind == "literal": roots = statement.children[1:]
    else: roots = statement.children[:1]
    try:
        for root in roots: lift(root)
    finally:
        lift = None  # its own closure cell would keep the statement until a full collection
    if waiting: raise misplaced(next(n for n in pending if id(n) in waiting), statement)
    statement.attrs["catch_follow"] = result[-1].attrs["catch_follow"]
    return result


def drop_unread(body):
    """Take the checked binding of a caught error out of its handler when nothing there reads it, so it costs nothing."""
    if body and body[0].attrs.get("unread"): del body[0]


def check_access(checker, node):
    """The type of enum_is or enum_take over a held error union."""
    ty = checker.expr(node.children[0])
    tag = node.attrs["tag"]
    if type(tag) is int: return BOOL  # a generated test of an error enum value
    if ty.name != "error": checker.fail("E151", "catch requires an error union", node)
    if node.kind == "enum_is": return BOOL
    if tag == "value": return ty.elem
    return ty.size


def endless(node):
    """Whether the statement is a loop that only a jump or a return can leave: while true."""
    return node.kind == "while" and node.children[0].kind == "literal" and node.children[0].value is True


def _ends(body, loops):
    """How control can leave a statement list: "next" at its end, "return", or a (jump, label) of a loop around it.

    Without loops, an endless loop counts as one that may end."""
    ends = set()
    for n in body:
        reached = _statement_ends(n, loops)
        ends |= reached - {"next"}
        if "next" not in reached: return ends
    return ends | {"next"}


def _statement_ends(n, loops):
    kind, attrs = n.kind, n.attrs
    if kind == "return": return {"return"}
    if kind in {"break", "continue"}: return {(kind, n.value)}
    if kind in {"with", "unsafe"}: return _ends(attrs["body"], loops)
    if kind == "if":
        # A match over literals, or one already lowered, always enters its body.
        always = attrs.get("literal_match") or attrs.get("match_scope")
        return _ends(attrs["body"], loops) | (set() if always else _ends(attrs["else"], loops))
    if kind == "match" and (attrs["arms"] or attrs.get("wildcard")):
        ends = _ends(attrs["else"], loops) if attrs.get("wildcard") else set()
        for arm in attrs["arms"]: ends |= _ends(arm.children, loops)
        return ends
    if kind in {"while", "for"}:
        ends = _ends(attrs["body"], loops)
        labels = {None, attrs.get("label")}
        left = not (loops and endless(n)) or any(("break", label) in ends for label in labels)
        return {end for end in ends if type(end) is not tuple or end[1] not in labels} - {"next"} | ({"next"} if left else set())
    return {"next"}


def diverges(body, loops=True):
    """Whether control never reaches the end of body. A break that cannot run does not end its loop."""
    return "next" not in _ends(body, loops)


def lower_catches(body, records):
    """Settle the expression form once types are known.

    An owning or move-only payload is moved out of the held result, so the
    error is read before that. Any other fallback reads the error where it
    uses it, and the success path does no work for the binding.
    """
    from crank_lang.semantics.ownership import affine
    result, bindings = [], {}
    for statement in body:
        if "catch_follow" not in statement.attrs:
            result.append(statement); continue
        if statement.kind == "bind" and isinstance(statement.value, str) and statement.value.startswith(CAUGHT):
            bindings[statement.value] = statement
        result.append(statement)
        child = statement.children[0] if statement.children else None
        if child is not None and child.kind == "enum_take" and child.attrs["tag"] == "value" and child.attrs["resolved"] == VOID:
            # The handler took the failure; a void success has nothing to read.
            if statement.kind == "expr": result.pop(); continue
            if statement.kind == "return": statement.children = []
        # Nested blocks settle their own statements.
        held = statement.attrs["body"][0].children if statement.attrs.get("literal_match") else statement.children
        for node in list(nodes_of(held)):
            hidden = node.attrs.pop("held_catch", None) if node.kind == "binary" else None
            if hidden is None: continue
            source = node.children[0]; ty = source.attrs["resolved"]
            if affine(ty.elem, records):
                node.children[0] = Node("prefix", source.token, "move", [source], {"resolved": ty})
                continue
            binding = bindings.get(hidden)
            if binding is None: continue
            uses, parents = [], []
            for parent in nodes_of(node.children[1]):
                if parent.kind == "name" and parent.value == hidden: uses.append(parent)
                if parent.kind in {"member", "index", "slice", "deref"} or (parent.kind == "prefix" and parent.value == "ref"):
                    parents += [c for c in parent.children if c.kind == "name" and c.value == hidden]
            if parents: continue  # a place is read there, so the binding stays
            for use in uses:
                taken = deepcopy(binding.children[0])
                use.kind, use.value, use.children = taken.kind, None, taken.children
                use.attrs = dict(taken.attrs)
            result = [s for s in result if s is not binding]
    return result


def expand_includes(program, checker):
    """Replace "include X" in each error enum by X's variants, numbered before its own.

    An enum that arrives more than once, directly and through another include,
    keeps its first place, so its variants are the same ones whichever way they
    came. included maps every error enum whose variants arrived to its runs:
    (first code, offset) pairs in ascending order, where a code of that enum
    plus the offset of the last run that starts at or below it is the same
    variant's code here. There is one run unless a repeat split the block.
    """
    declared = {n.value: n for n in program.children if n.kind in {"enum", "type", "context"}}
    expanding = []

    def expand(enum):
        includes = [n for n in enum.children if n.kind == "include"]
        if not includes: return
        expanding.append(enum.value)
        variants, included = [], {}
        names = {}  # variant name -> (the enum that declares it, its code here)

        def add(variant, origin, site):
            """The variant's code here, the earlier one if the same variant has already arrived."""
            name = variant.value
            origin = variant.attrs.get("origin", origin)
            if name in names:
                first, code = names[name]
                if first == origin and origin != enum.value: return code
                written = [written_name(checker, declared[value], enum.token)[0] for value in (origin, first)]
                raise Fault("E310", f"Variant {name} of {written[0]} clashes with {written[1]}.{name}", site,
                            "An included variant keeps its name, so two enums that declare the same name cannot both arrive. "
                            "Rename a variant of your own, or remove one include and handle that failure with catch |e|.")
            variants.append(variant)
            names[name] = origin, len(variants)
            return len(variants)

        for node in includes:
            ty = node.attrs["type"]
            source = declared.get(ty.name) if ty == Ty(ty.name) else None
            if source is None or not source.attrs.get("error_enum"):
                found = checker.type_name(ty)
                raise Fault("E310", f"include expects an error enum, found {found}", node.token,
                            declare_hint(found, source) if source is not None else "Declare it with error Name { ... }, or import it.")
            if source.value in expanding:
                cycle = [*expanding[expanding.index(source.value):], source.value]
                raise Fault("E310", "Error enums include each other: "
                            + " -> ".join(written_name(checker, declared[value], enum.token)[0] for value in cycle), node.token,
                            "Remove one of these includes.")
            expand(source)
            codes = []
            for variant in source.children:
                attrs = {"origin": source.value, **variant.attrs}
                codes.append(add(Node("variant_decl", variant.token, variant.value, attrs=attrs), source.value, node.token))
            for name, inner in source.attrs.get("included", {}).items():
                size = len(declared[name].children)
                included[name] = _runs([codes[mapped_code(inner, code) - 1] for code in range(1, size + 1)])
            included[source.value] = _runs(codes)
        for variant in enum.children:
            if variant.kind != "include": add(variant, enum.value, variant.token)
        if len(variants) > 65535:
            raise Fault("E310", "An error enum has at most 65535 variants, included ones counted", enum.token)
        enum.children = variants
        enum.attrs["included"] = included
        expanding.pop()

    try:
        # Not declared.values(): a second enum of one name is refused later, and until then it is read as well.
        for enum in program.children:
            if enum.attrs.get("error_enum"): expand(enum)
    finally:
        expand = None  # its own closure cell would keep the checker until a full collection


def _runs(codes):
    """The (first code, offset) pairs that take code i + 1 to codes[i]."""
    runs = []
    for code, target in enumerate(codes, 1):
        if not runs or runs[-1][1] != target - code: runs.append((code, target - code))
    return tuple(runs)


def mapped_code(runs, code):
    """The code an including enum gives to a code of the enum its runs describe."""
    return code + next(offset for first, offset in reversed(runs) if first <= code)


# The bundled enum that says how a builtin fails: its module, its name, and the
# variant of each message a runtime has for it. The first byte tells the messages of one builtin apart
# (tests/test_builtin_failures.py holds each entry to the backends' sources).
BUILTIN_FAILURES = {
    **dict.fromkeys(("buffer", "buffer.fill", "buffer.reserve", "buffer.grow", "buffer.push", "buffer.append", "buffer.extend", "clone",
                     "arena_reserve", "slab_reserve", *ALLOCATOR_FORMS.values(),
                     "byte_builder.with_capacity", "byte_builder.with_capacity_in", "allocator_byte_builder_with_capacity",
                     "byte_builder.reserve", "byte_builder.append_slice"),
                    ("core.mem", "Error", {"allocation failed": "OutOfMemory"})),
    "buffer.pop": ("core.mem", "PopError", {"buffer empty": "BufferEmpty"}),
    "slab_push": ("core.mem", "SlabError", {"slab full": "SlabFull"}),
    **dict.fromkeys(("arena", "arena_from_slice"),
                    ("core.mem", "ArenaError", {"allocation failed": "OutOfMemory", "invalid arena size": "InvalidArenaSize"})),
    "arena_from_address": ("core.mem", "ArenaError", {"allocation failed": "OutOfMemory"}),
    "native_allocator": ("core.mem", "Error", {"allocation failed": "OutOfMemory"}),
    **dict.fromkeys(("write_stdout", "write_stderr"), ("core.io", "Error", {"output write failed": "OutputFailed"})),
    **dict.fromkeys(("int.checked_add", "int.checked_sub", "int.checked_mul", "int.convert"),
                    ("core.number", "Error", {"integer overflow": "Overflow"})),
    # A Wasm host that answers -1 to either query gives the unset message.
    **dict.fromkeys(("os.args", "os.env"),
                    ("core.host", "Error", {"allocation failed": "OutOfMemory", "host query failed": "HostQueryFailed",
                                            "environment variable not set": "VariableNotSet"})),
}


def _builtin_failure(node):
    """How the builtin this expression calls fails, or None."""
    if node.kind != "call" or not node.children or node.children[0].kind != "name": return None
    return BUILTIN_FAILURES.get(node.children[0].value)


_BUILTIN_SPELLINGS = tuple((name, name.split(".")) for name in BUILTIN_FAILURES)

_token_start = attrgetter("start")
# A name followed by one of these is the start of a longer name.
_NAME_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_0123456789")


def _spelling_families():
    """The builtins under a text that each of them holds: a source without it calls none."""
    families = {}
    for name, words in _BUILTIN_SPELLINGS:
        shared = words[0] if len(words) > 1 else name.split("_")[0]
        families.setdefault(shared, []).append((words, BUILTIN_FAILURES[name][0]))
    return tuple(families.items())


_BUILTIN_FAMILIES = _spelling_families()


def enums_read(source, tokens):
    """What the loader reads for the enums a module fails with but does not import, by its tokens.

    The bundled module of each builtin called, "task" for a member of task, and
    "NAME.Error" for an Error taken from a namespace. source, the text of the
    tokens, only tells quickly that a name does not occur."""
    found, find = set(), source.find
    def places(word):
        # Tokens are in source order and EOF starts at the end of source, so the
        # token at an offset is found without reading the others.
        at, size = find(word), len(word)
        while at >= 0:
            if source[at + size:at + size + 1] not in _NAME_CHARACTERS:
                index = bisect_left(tokens, at, key=_token_start)
                if tokens[index].start == at and tokens[index].text == word: yield index
            at = find(word, at + 1)
    for shared, spellings in _BUILTIN_FAMILIES:
        if shared not in source: continue
        for words, module in spellings:
            if module in found: continue
            for at in places(words[-1]):
                if tokens[at + 1].text == "(" and (len(words) == 1 or at > 1 and tokens[at - 1].text == "."
                                                   and tokens[at - 2].text == words[0]):
                    found.add(module)
                    break
    if any(True for _ in places("closure_in")): found.add("core.mem")
    if any(tokens[at + 1].text == "." for at in places("task")): found.add("task")
    for at in places("Error"):
        if at > 1 and tokens[at - 1].text == ".": found.add(f"{tokens[at - 2].text}.Error")
    return tuple(sorted(found))


def written_name(checker, enum, reader):
    """How the file of the token reader writes an error enum, and the import it lacks for that.

    The import is None when the file can write the name already, and "" when no
    import gives it the name."""
    shown = shown_name(enum)
    if enum.token.file == reader.file: return shown, None
    namespaces, imported = getattr(checker, "module_scopes", {}).get(reader.file, ({}, {}))
    for local, declared in imported.items():
        if declared == enum.value: return local, None
    for namespace, (_, symbols, package_only, _) in namespaces.items():
        for exported, declared in symbols.items():
            if declared == enum.value and exported not in package_only: return f"{namespace}.{exported}", None
    from crank_lang.frontend.modules import BASE_MODULES
    module = _bundled_module(enum.token)
    if module is None: return f"{Path(enum.token.file).stem}.{shown}", ""
    short = module.rpartition(".")[2]
    if module == "compiler.task": return f"task.{shown}", None
    root = "base" if short in BASE_MODULES or module == "compiler.c" else "core"
    words = {token.text for token in lex(getattr(checker, "source_inputs", {}).get(reader.file, ""))[0]}
    namespace = short if short not in words else f"{root}_{short}"
    while namespace in words: namespace += "_"
    line = f'import "{root}:{short}"' + (f" as {namespace}" if namespace != short else "")
    return f"{namespace}.{shown}", line


def enum_name(checker, ty, node):
    """written_name of a type at a node; another type under its own name."""
    enum = checker.records.get(ty.name)
    if enum is None or not enum.attrs.get("error_enum"): return checker.type_name(ty)
    return written_name(checker, enum, node.token)[0]


def declare_hint(name, declaration):
    """The help where an error enum is expected and name is something else."""
    if declaration is None or declaration.kind not in {"enum", "type", "record"}: return "Declare it with error Name { ... }."
    if declaration.kind != "enum": return f"{name} is a record type. Declare the errors under a free name, with error Name {{ ... }}."
    return f"{name} is an ordinary enum. Write error {name} {{ ... }} in place of enum {name} {{ ... }}; its variants carry nothing, or named fields of plain data."


def error_value_hint(checker, want, got, node):
    """The help where the value of an error enum meets another type, or None. No 'as' converts one."""
    wide, narrow = (ty.elem is None and (enum := checker.records.get(ty.name)) is not None and enum.attrs.get("error_enum")
                    for ty in (want, got))
    if not (wide or narrow): return None
    if STRING in {want, got}: return "Write error_message(e) for the text of an error value e."
    if not (wide and narrow): return ""
    outer, inner = enum_name(checker, want, node), enum_name(checker, got, node)
    if included_runs(checker, got, want) is None:
        return f"One error enum does not convert to another: match on the value and name the variant of {outer} to use."
    return (f"fail, try and return try pass {inner} on as {outer}. Elsewhere its type stays: "
            f"take {inner} here, or call a function that fails with {outer}.")


def failure_enum(checker, module, title):
    """The type of a bundled error enum."""
    if checker.failure_enums is None:
        checker.failure_enums = {(_bundled_module(enum.token), name.rsplit("__", 1)[-1]): name
                                 for name, enum in checker.records.items() if enum.attrs.get("error_enum")}
    return Ty(checker.failure_enums[module, title])


def builtin_result(checker, node, ty):
    """The type of a call: that of a builtin names the enum it fails with."""
    if ty.name != "error" or ty.size is not None: return ty
    return Ty("error", ty.elem, failure_enum(checker, *_builtin_failure(node)[:2]))


def failure_code(records, ty, message):
    """The code of the variant that a builtin with result type ty fails with for a message."""
    return next(code for code, v in enumerate(records[ty.size.name].children, 1) if v.attrs["message"] == message)


def _bundled_module(token):
    """The bundled module a token was read from, or None."""
    from crank_lang.frontend.modules import builtin_module_name
    path = getattr(token, "file", None)  # empty for a source given as text
    return builtin_module_name(path) if path else None


def included_runs(checker, caught, target):
    """The runs that map a code of enum caught to one of target, or None when target does not hold its variants."""
    return ((1, 0),) if caught == target else checker.records[target.name].attrs.get("included", {}).get(caught.name)


def convert_fail(checker, node, value, ty):
    """Accept a fail with a value of an enum that the enum of the function includes, or report E312."""
    target = checker.ret.size
    runs = included_runs(checker, ty, target)
    if runs is not None:
        node.attrs["error_runs"] = runs
        return
    expected = enum_name(checker, target, node)
    if ty == STRING:
        from crank_lang.frontend.frontend import NAME_THE_ERROR
        checker.fail("E316", f"An error is a value of an enum, not a string: fail with a variant of {expected}", value, NAME_THE_ERROR)
    found, way = way_to_include(checker, ty, target, node, f"fail with a variant of {expected}.")
    checker.fail("E312", f"fail expects a value of {expected}, found {found}", value, way[0].upper() + way[1:])


def way_to_include(checker, caught, target, node, otherwise):
    """The name of enum caught at a node, and how target comes to include it, or else otherwise."""
    enum = checker.records[target.name]
    found, outer = enum_name(checker, caught, node), enum_name(checker, target, node)
    inner, hint = found, otherwise
    declared = checker.records.get(caught.name)  # absent or no enum: another type, or E313 was reported
    if declared is not None and declared.attrs.get("error_enum"):
        line = written_name(checker, declared, node.token)[1]
        if line: found = f"{_bundled_module(declared.token).rpartition('.')[2]}.{shown_name(declared)}"  # not yet under an alias
        own = {v.value: v.attrs.get("origin", enum.value) for v in enum.children}
        clash = next((v.value for v in declared.children
                      if own.get(v.value, v.attrs.get("origin", declared.value)) != v.attrs.get("origin", declared.value)), None)
        if target.name in declared.attrs.get("included", {}):
            hint = f"include is one way, from {outer} to {inner}; " + hint
        elif clash is not None: hint = f"include cannot join {inner} and {outer}, which both declare {clash}; " + hint
        elif enum.token.file == node.token.file and line != "":
            hint = f"{line + ' and add' if line else 'add'} include {inner} to error {outer}, or {hint}"
    return found, hint


def convert_try(checker, node, ty):
    """Accept a try whose operand fails with the enum of the function or one it includes, or report E311.

    An including enum maps the code by its runs, error_runs. A builtin that fails
    in one way gives error_code, the code itself."""
    if len(node.children) > 1: return  # the IR's recheck of a test body: report_try settled this one
    target, caught = checker.ret.size, ty.size
    runs = included_runs(checker, caught, target)
    failure = _builtin_failure(node.children[0])
    if runs is not None:
        if failure is not None and len(failure[2]) == 1:
            node.attrs["error_code"] = mapped_code(runs, failure_code(checker.records, ty, *failure[2]))
        elif caught != target: node.attrs["error_runs"] = runs
        return
    inner, outer = enum_name(checker, caught, node), enum_name(checker, target, node)
    hint = (f"handle the failure with catch |_e| and fail with a value of {outer}." if failure is not None
            else f"handle the error with catch |e| and fail with a value of {outer}.")
    if ty.elem.name in ALLOCATOR_TYPES:  # catch takes no arena
        hint = f"open it in a function of its own that fails with {inner}, and catch the error of that call."
    found, hint = way_to_include(checker, caught, target, node, hint)
    if failure is not None: hint = f"This can only fail with {' or '.join(failure[2].values())}: {hint}"
    checker.fail("E311", f"try would change the error type from {found} to {outer}", node, hint[0].upper() + hint[1:])


# What a test that uses try returns inside the compiler (SPEC "Tests"). No source
# can write the name of the enum, which has one code and no declaration.
TEST_RESULT = Ty("error", VOID, Ty("__TestFailed"))
TEST_FAILED = "__test_failed"
# The words around the record a failed try of a test prints for run_tests.settle.
TRY_FAILED, TRY_FAILED_END = "\x01try", "\x02"


def uses_try(test):
    """Whether a try of the test itself, not of a closure in it, can fail."""
    stack = [test.children]
    while stack:
        value = stack.pop()
        if isinstance(value, Node):
            if value.kind == "closure": continue
            if value.kind == "prefix" and value.value == "try": return True
            stack.append(value.children); stack.append(value.attrs)
        elif isinstance(value, (list, tuple)): stack.extend(value)
        elif isinstance(value, dict): stack.extend(value.values())
    return False


def report_try(checker, node, ty):
    """Give a try of a test a second child: the call that reports the caught error
    with the position of the try, on the failure path."""
    token = node.token
    name = lambda text: Node("name", token, text)
    literal = lambda text: Node("literal", token, text)
    reporter = f"{TEST_FAILED}_{ty.size.name}"
    if reporter not in checker.functions:
        added, named = [], text_function("error_name", ty.size.name)
        if named not in checker.functions: added.append(text_declaration("error_name", checker.error_enum(ty, node)))
        shown = Node("call", token, None, [name(named), name("e")])
        show = Node("call", token, None, [name("print"), literal(TRY_FAILED), name("at"), shown, literal(TRY_FAILED_END)])
        parameter = lambda text, of: Node("param", token, text, attrs={"type": of, "mutable": False, "comptime": False})
        added.append(Node("fn", token, reporter, [Node("expr", token, None, [show])],
                          {"params": [parameter("e", ty.size), parameter("at", STRING)],
                           "return": VOID, "using": None, "constraints": []}))
        for function in added:
            function.attrs["test_only"] = True
            checker.program.children.append(function)
            checker.functions[function.value] = function
    caught = Node("literal", token, 0, attrs={"resolved": ty.size})
    at = Node("literal", token, f"{token.line}:{token.col}", attrs={"resolved": STRING})
    node.children[1:] = [Node("call", token, None, [name(reporter), caught, at], {"resolved": VOID})]
    node.attrs["error_code"] = 1


def report_call(node, caught):
    """The report of a failed try of a test, over the node that holds the caught error."""
    call = node.children[1]
    return Node("call", call.token, call.value, [call.children[0], caught, *call.children[2:]], call.attrs)


def split_test(test, body_name):
    """A test that uses try as two IR functions: the body, which returns TEST_RESULT and so
    cleans up like any function, and the void test, which traps when the body failed."""
    token = test.token
    call = Node("call", token, None, [Node("name", token, body_name)], {"resolved": TEST_RESULT})
    failed = Node("call", token, None, [Node("name", token, "assert"), Node("literal", token, False, attrs={"resolved": BOOL})],
                  {"resolved": VOID})
    caught = Node("binary", token, "catch", [call, failed], {"resolved": VOID})
    attrs = {key: test.attrs.pop(key) for key in ("test_name", "traps") if key in test.attrs}
    del test.attrs["test_try"]
    entry = Node("fn", token, test.value, [Node("expr", token, None, [caught])], {**test.attrs, **attrs})
    test.value = body_name
    test.attrs["return"] = replace(TEST_RESULT)
    return entry


def add_text_functions(program):
    """Declare error_message and error_name for each error enum, if the program names them."""
    enums = [n for n in program.children if n.attrs.get("error_enum")]
    declared = {n.value for n in program.children}
    # Only a text that some enum still lacks can add a declaration, so only those are searched for.
    lacking = [text for text in TEXT_INTRINSICS if any(text_function(text, enum.value) not in declared for enum in enums)]
    used = _values_found(program.children, _TEXT_NAMING_KINDS, lacking)
    used = [text for text in lacking if text in used]
    for enum in enums:
        for text in used:
            if (name := text_function(text, enum.value)) not in declared:
                declared.add(name)  # once for two enums of one name
                program.children.append(text_declaration(text, enum))


def text_declaration(text, enum):
    """The function from a value of enum to its message or name."""
    shown = shown_name(enum)
    token = replace(enum.token)  # the IR may take this function without a copy
    value = lambda v: v.attrs["message"] if text == "error_message" else f"{shown}.{v.value}"
    answer = lambda v: Node("return", token, None, [Node("literal", token, value(v))])
    last = enum.children[-1]
    body = [Node("if", token, None, [Node("enum_is", token, None, [Node("name", token, "e")], {"tag": tag})],
                 {"body": [answer(v)], "else": []}) for tag, v in enumerate(enum.children[:-1], 1)]
    return Node("fn", token, text_function(text, enum.value), [*body, answer(last)], {
        "params": [Node("param", token, "e", attrs={"type": Ty(enum.value), "mutable": False, "comptime": False})],
        "return": STRING, "using": None, "constraints": [], "error_text": True})


def shown_name(declaration):
    """The name of a record or enum as its source writes it, without the module that the loader adds."""
    return re.sub(r"\bm\d+__", "", declaration.attrs.get("display_name", declaration.value))


def text_function(text, enum): return f"__{text}_{enum}"


def text_call_hint(name, ty, declaration):
    """The help where error_message or error_name is given something that is no error enum value."""
    if ty.name == "error":  # the result of a fallible call, which may hold a value instead
        return (f"This is a result that may hold a value, not the error. Handle it with catch |e| {{ ... }} "
                f"and call {name}(e) in the handler.")
    if ty == STRING: return f"A str is text already: {name} turns a caught error value into text."
    if declaration is not None and declaration.kind == "enum": return declare_hint(shown_name(declaration), declaration)
    return ""


def check_text_call(checker, node, name, args):
    if len(args) != 1: checker.fail("E108", f"{name} expects one error enum value", node)
    ty = checker.expr(args[0])
    declaration = checker.records.get(ty.name)
    if declaration is None or not declaration.attrs.get("error_enum"):
        checker.fail("E103", f"{name} expects an error enum value, found {ty}", args[0], text_call_hint(name, ty, declaration))
    node.children = [Node("name", node.token, text_function(name, ty.name)), args[0]]
    checker.rewritten = True
    return STRING


def drop_unused_text(checker):
    """Remove the text functions no checked call reaches."""
    generated = [n for n in checker.program.children if n.attrs.get("error_text")]
    if not generated: return
    used = _values_found([n for n in checker.program.children if not n.attrs.get("error_text")], _CALLED_KINDS,
                         [n.value for n in generated])
    unused = {n.value for n in generated if n.value not in used}
    checker.program.children = [n for n in checker.program.children if not (n.attrs.get("error_text") and n.value in unused)]
    for name in unused: checker.functions.pop(name, None)
