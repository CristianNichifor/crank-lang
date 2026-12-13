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
from dataclasses import replace
import re
from crank_lang.frontend.frontend import BOOL, LEAVING, VOID, Diagnostic, Fault, Node, STRING, Ty, deepcopy

HELD = "@catch_"
CAUGHT = "@caught_"
TEXT_INTRINSICS = ("error_message", "error_name")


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
        if isinstance(value, Node):
            yield value
            stack.extend(value.children); stack.extend(value.attrs.values())
        elif isinstance(value, (list, tuple)): stack.extend(value)
        elif isinstance(value, dict): stack.extend(value.values())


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
    if kind == "prefix": return node.children if node.value in {"try", "-", "!"} else []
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
    for root in roots: lift(root)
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
    return ty.size or STRING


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


def expand_includes(program):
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
                raise Fault("E310", f"Variant {name} of {origin} clashes with {first}.{name}", site,
                            "An included variant keeps its name, so two enums that declare the same name cannot both arrive.")
            variants.append(variant)
            names[name] = origin, len(variants)
            return len(variants)

        for node in includes:
            ty = node.attrs["type"]
            source = declared.get(ty.name) if ty == Ty(ty.name) else None
            if source is None or not source.attrs.get("error_enum"):
                raise Fault("E310", f"include expects an error enum, found {ty}", node.token,
                            "Declare it with error Name { ... }, or import it.")
            if source.value in expanding:
                cycle = [*expanding[expanding.index(source.value):], source.value]
                raise Fault("E310", "Error enums include each other: " + " -> ".join(cycle), node.token)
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

    for enum in declared.values():
        if enum.attrs.get("error_enum"): expand(enum)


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
# variant of each message. The builtin's own result is !T; a try of one in a
# function that fails with that enum, or with one that includes it, returns the
# variant's code. The first byte tells the messages of one builtin apart
# (tests/test_builtin_failures.py holds each entry to the backends' sources).
BUILTIN_FAILURES = {
    **dict.fromkeys(("buffer", "buffer_fill", "buffer_reserve", "buffer_grow", "buffer_append", "clone",
                     "arena_reserve", "allocator_reserve", "slab_reserve",
                     "bytebuf_with_capacity", "bytebuf_with_capacity_in", "allocator_bytebuf_with_capacity",
                     "bytebuf_reserve", "bytebuf_append_slice"),
                    ("core.mem", "Error", {"allocation failed": "OutOfMemory"})),
    "buffer_push": ("core.mem", "Error", {"buffer full": "BufferFull"}),
    "buffer_pop": ("core.mem", "PopError", {"buffer empty": "BufferEmpty"}),
    "slab_push": ("core.mem", "SlabError", {"slab full": "SlabFull"}),
    **dict.fromkeys(("arena", "arena_from_slice"),
                    ("core.mem", "ArenaError", {"allocation failed": "OutOfMemory", "invalid arena size": "InvalidArenaSize"})),
    "arena_from_address": ("core.mem", "ArenaError", {"allocation failed": "OutOfMemory"}),
    "native_allocator": ("core.mem", "Error", {"allocation failed": "OutOfMemory"}),
    "read_stdin": ("core.io", "Error", {"allocation failed": "InputTooLarge", "input read failed": "InputFailed"}),
    "write_stdout": ("core.io", "Error", {"output write failed": "OutputFailed"}),
    **dict.fromkeys(("int.checked_add", "int.checked_sub", "int.checked_mul"),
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


# A call of a builtin in a source, which makes the loader read the module of its enum.
_BUILTIN_CALL = re.compile(r"\b(" + "|".join(map(re.escape, BUILTIN_FAILURES)) + r")\s*\(")


def failure_modules(source):
    """The bundled modules that declare how the builtins called in a source fail."""
    return sorted({BUILTIN_FAILURES[name][0] for name in _BUILTIN_CALL.findall(source)}
                  | ({"core.mem"} if "closure_in" in source else set()))


def failure_enum(checker, module, title):
    """The type of a bundled error enum; None where its module is not loaded, or in a !T function."""
    if checker.ret.name == "error" and checker.ret.size is None and not checker.in_fallible_test(): return None
    if checker.failure_enums is None:
        checker.failure_enums = {(_bundled_module(enum.token), name.rsplit("__", 1)[-1]): name
                                 for name, enum in checker.records.items() if enum.attrs.get("error_enum")}
    name = checker.failure_enums.get((module, title))
    return None if name is None else Ty(name)


def builtin_result(checker, node, ty):
    """The type of a call: that of a builtin names the enum it fails with.

    Two calls keep the message inside the compiler. The operand of a try has no
    reader but the try, which takes the code from it (convert_try). In a !T
    function the message is what a handler there reads, until !T is gone.
    """
    if ty.name != "error" or ty.size is not None or node is checker.try_operand: return ty
    failure = _builtin_failure(node)
    return ty if failure is None else Ty("error", ty.elem, failure_enum(checker, *failure[:2]))


def failure_code(records, ty, message):
    """The code of the variant that a builtin with result type ty fails with for a message."""
    return next(code for code, v in enumerate(records[ty.size.name].children, 1) if v.attrs["message"] == message)


def _bundled_module(token):
    """The bundled module a token was read from, or None."""
    from crank_lang.frontend.modules import builtin_module_name
    path = getattr(token, "file", None)  # empty for a source given as text
    return builtin_module_name(path) if path else None


def _is_bundled_error(checker, name, module, title):
    enum = checker.records.get(name)
    return (enum is not None and enum.attrs.get("error_enum") and name.rsplit("__", 1)[-1] == title
            and _bundled_module(enum.token) == module)


def convert_try(checker, node, ty):
    """Accept a try whose operand fails with another error type, or report E311.

    An including enum maps the code by its runs, error_runs. A builtin with one
    message gives error_code, a constant; one with several gives error_codes, the
    code of each message (BUILTIN_FAILURES). The migration bridge keeps
    a call of the enum's message function as a second child; its argument stands
    for the caught error. Either runs on the failure path only.
    """
    target = checker.ret
    if len(node.children) > 1 and node.children[1].children[0].value.startswith(TEST_FAILED):
        return  # the IR's recheck of a test body: report_try settled this one
    if ty.size and target.size:
        runs = checker.records[target.size.name].attrs.get("included", {}).get(ty.size.name)
        if runs is not None:
            node.attrs["error_runs"] = runs
            return
        handle = f"handle the error with catch |e| and fail with a value of {target.size}."
        if target.size.name in checker.records[ty.size.name].attrs.get("included", {}):
            hint = f"include is one way, from {target.size} to {ty.size}; " + handle
        else: hint = f"Add include {ty.size} to error {target.size}, or " + handle
    elif ty.size:
        enum = checker.records[ty.size.name]
        name = text_function("error_message", enum.value)
        if name not in checker.functions:
            function = text_declaration("error_message", enum)
            checker.program.children.append(function)
            checker.functions[name] = function
        if len(node.children) > 1 and node.children[1].children[0].value == name:
            return  # the IR's recheck: lowering has resolved this call already
        caught = Node("literal", node.token, 0, attrs={"resolved": ty.size})
        node.children[1:] = [Node("call", node.token, None, [Node("name", node.token, name), caught], {"resolved": STRING})]
        # Who builds the program cannot move a bundled module to typed errors.
        if not _bundled_module(node.token):
            checker.warnings.append(Diagnostic("W311", f"try turns {ty.size} into its message; this bridge is for migration only", node.token,
                                           f"Return {ty.size}!T, or write catch |e| {{ fail error_message(e) }}."))
        return
    elif (failure := _builtin_failure(node.children[0])) is not None:
        module, title, variants = failure
        enum = checker.records[target.size.name]
        if any(_is_bundled_error(checker, name, module, title) for name in (enum.value, *enum.attrs.get("included", {}))):
            # No other variant of the enum has the name (E310).
            codes = {v.value: code for code, v in enumerate(enum.children, 1)}
            found = tuple((message, codes[variant]) for message, variant in variants.items())
            if len(found) == 1: node.attrs["error_code"] = found[0][1]
            else: node.attrs["error_codes"] = found
            return
        short = module.rpartition(".")[2]
        hint = (f'This can only fail with {" or ".join(variants.values())}: import "{"base" if short == "mem" else "core"}:{short}" '
                f"and add include {short}.{title} to error {target.size}, "
                f"or handle the failure with catch |_e| and fail with a value of {target.size}.")
    else:
        hint = (f"Only an error enum can be added with include; handle the string with catch |e| "
                f"and fail with a value of {target.size}.")
    checker.fail("E311", f"try would change the error type from {ty.size or 'a string'} to {target.size}", node, hint)


def bridge_call(node, caught):
    """The message call of a bridged try, over the node that holds the caught error."""
    call = node.children[1]
    return Node("call", call.token, call.value, [call.children[0], caught, *call.children[2:]], call.attrs)


# What a test that uses try returns inside the compiler (SPEC "Tests"). Its
# identity tells it from the !void a function declares.
TEST_RESULT = Ty("error", VOID)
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
    """Give a try of a test a second child, like the W311 bridge: the call that
    reports the caught error with the position of the try, on the failure path."""
    token = node.token
    name = lambda text: Node("name", token, text)
    reporter = f"{TEST_FAILED}_{ty.size.name}" if ty.size else TEST_FAILED
    if reporter not in checker.functions:
        added, shown = [], name("e")
        if ty.size:
            named = text_function("error_name", ty.size.name)
            if named not in checker.functions: added.append(text_declaration("error_name", checker.records[ty.size.name]))
            shown = Node("call", token, None, [name(named), shown])
        literal = lambda text: Node("literal", token, text)
        show = Node("call", token, None, [name("print"), literal(TRY_FAILED), name("at"), shown, literal(TRY_FAILED_END)])
        parameter = lambda text, of: Node("param", token, text, attrs={"type": of, "mutable": False, "comptime": False})
        added.append(Node("fn", token, reporter, [Node("expr", token, None, [show]), Node("return", token, None, [name("at")])],
                          {"params": [parameter("e", ty.size or STRING), parameter("at", STRING)],
                           "return": STRING, "using": None, "constraints": []}))
        for function in added:
            function.attrs["test_only"] = True
            checker.program.children.append(function)
            checker.functions[function.value] = function
    caught = Node("literal", token, 0 if ty.size else "", attrs={"resolved": ty.size or STRING})
    at = Node("literal", token, f"{token.line}:{token.col}", attrs={"resolved": STRING})
    node.children[1:] = [Node("call", token, None, [name(reporter), caught, at], {"resolved": STRING})]


def split_test(test, body_name):
    """A test that uses try as two IR functions: the body, which returns !void and so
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
    test.attrs["return"] = Ty("error", VOID)
    return entry


def add_text_functions(program):
    """Declare error_message and error_name for each error enum, if the program names them."""
    used = {n.value for n in nodes_of(program.children) if n.kind in {"name", "member"}}
    used = [text for text in TEXT_INTRINSICS if text in used]
    declared = {n.value for n in program.children}
    for enum in [n for n in program.children if used and n.attrs.get("error_enum")]:
        for text in used:
            if text_function(text, enum.value) not in declared: program.children.append(text_declaration(text, enum))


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


def check_text_call(checker, node, name, args):
    if len(args) != 1: checker.fail("E108", f"{name} expects one error enum value", node)
    ty = checker.expr(args[0])
    declaration = checker.records.get(ty.name)
    if declaration is None or not declaration.attrs.get("error_enum"):
        checker.fail("E103", f"{name} expects an error enum value, found {ty}", args[0],
                     "The error of an !T is already a str." if ty == STRING else "")
    node.children = [Node("name", node.token, text_function(name, ty.name)), args[0]]
    return STRING


def drop_unused_text(checker):
    """Remove the text functions no checked call reaches."""
    generated = [n for n in checker.program.children if n.attrs.get("error_text")]
    if not generated: return
    used = {n.value for n in nodes_of([n for n in checker.program.children if not n.attrs.get("error_text")]) if n.kind == "name"}
    for n in generated:
        if n.value not in used:
            checker.program.children.remove(n)
            checker.functions.pop(n.value, None)
