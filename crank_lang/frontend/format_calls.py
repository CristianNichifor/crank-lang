"""format.write(mut out, "line {}: {}\\n", a, b): one call for a chain of writes.

The loader hangs the names of the functions that the chain may use on the call (attach).
When the types of the arguments are known, the checker reads the literal and makes a
function of the call's own (expand):

    fn @(out: mut format.Writer, a0: u64, a1: str) -> format.Error!void {
        try format.text(mut out, "line ")
        try format.decimal_u64(mut out, a0)
        ...
        return format.byte(mut out, 10)
    }

The call becomes an ordinary call of it. So the arguments are evaluated once and in
order, before anything is written, and borrowing, try and catch are those of any call.
The function has one caller, so Direct Wasm expands it in place (wasm_inline.py), and
the C backend asks for the same with the mark written_in_place. The function of a call
in a generic function has the same compile-time parameters if an argument needs them.

A statement `try format.write(...)` whose arguments are plain places and scalars needs no
function: the chain itself takes its place (splice), as a person would write it.
"""
from copy import copy
import re

from crank_lang.frontend.frontend import Fault, Node, STRING, Token, Ty, VOID, _string_value, borrowed_type, clone_ast, is_id

FUNCTION = "__format_write_"
# What the chain uses of each module.
_OF_FORMAT = ("append", "append_u64", "boolean", "byte", "bytes", "decimal_i64", "decimal_u64", "owned_text", "text", "Describe")
_OF_WRITE = ("append_bool", "append_f32", "append_f64", "append_i64", "put_f32", "put_f64")
_UNSIGNED, _SIGNED = frozenset({"u8", "u16", "u32", "u64", "usize"}), frozenset({"i8", "i16", "i32", "i64"})
_BYTES = Ty("slice", Ty("u8"))
_ONLY = "A placeholder is {} and takes the next argument. For columns use format.padded_text and format.padded_u64; {{ and }} write a brace."
# One character of a string as its source spells it.
_UNIT = re.compile(r"\\x[0-9A-Fa-f]{2}|\\u[0-9A-Fa-f]{4}|\\.|.", re.DOTALL)
_BRACES = {**dict.fromkeys(("{", "\\x7b", "\\x7B", "\\u007b", "\\u007B"), "{"),
           **dict.fromkeys(("}", "\\x7d", "\\x7D", "\\u007d", "\\u007D"), "}")}


def attach(call, format_symbols, write_symbols, text_symbols):
    """Give a call of format.write the names its chain may need, as nodes, so that whoever
    looks for the names a declaration mentions finds them."""
    call.attrs["format_pieces"] = {name: Node("name", call.token, symbols[name])
                                   for names, symbols in ((_OF_FORMAT, format_symbols), (_OF_WRITE, write_symbols), (("as_bytes",), text_symbols))
                                   for name in names}


def _part(token, start, end):
    """The token of token.text[start:end], a part of a string literal."""
    return Token("string", token.text[start:end], token.start + start, token.start + end, token.line, token.col + start, token.file)


def pieces(token):
    """The texts between the placeholders of a string literal, as str, and the placeholders, as tokens.

    There is one text more than there are placeholders."""
    units = [(match.group(), match.start()) for match in _UNIT.finditer(token.text, 1, len(token.text) - 1)]
    texts, holes, written, index = [], [], [], 0

    def close():
        texts.append(_string_value(Token("string", f'"{"".join(written)}"', token.start, token.end, token.line, token.col, token.file)))
        written.clear()

    while index < len(units):
        unit, at = units[index]
        brace = _BRACES.get(unit)
        follows = _BRACES.get(units[index + 1][0]) if index + 1 < len(units) else None
        index += 1
        if brace is None: written.append(unit); continue
        if brace == follows: written.append(brace)
        elif brace == "}": raise Fault("E342", "} without {", _part(token, at, at + len(unit)), "Write }} for one closing brace.")
        elif follows is None:
            end = next((place + len(text) for text, place in units[index:] if _BRACES.get(text) == "}"), None)
            if end is None: raise Fault("E342", "{ without }", _part(token, at, at + len(unit)), "Write {{ for one opening brace.")
            raise Fault("E342", f"{token.text[at:end]} is not a placeholder", _part(token, at, end), _ONLY)
        else:
            holes.append(_part(token, at, units[index][1] + len(units[index][0])))
            close()
        index += 1
    close()
    return texts, holes


def _literal(checker, node):
    if node.kind == "literal" and type(node.value) is str and node.token.kind == "string" and node.token.text[0] == '"': return node.token
    checker.fail("E340", "The format of format.write must be a string literal", node,
                 'It is read when compiling. To write a text that is only known later, pass it as an argument: format.write(mut out, "{}", text).')


def _target(checker, node, names):
    """Whether the call writes into a Buffer(u8), and not into a Writer."""
    if node.kind != "prefix" or node.value != "mut":
        checker.fail("E111", "format.write requires an explicit mut target", node, 'Write format.write(mut out, "...").')
    place = node.children[0]
    ty = checker.expr(place, projection_base=True)
    if ty.name == "ref" and ty.elem is not None: ty = ty.elem
    if ty == Ty("buffer", Ty("u8")): return True, ty
    writer = checker.functions[names["text"].value].attrs["params"][0].attrs["type"]
    if ty == writer: return False, ty
    checker.fail("E103", f"format.write writes into a format.Writer or a Buffer(u8), found {checker.type_display(ty)}", place)


def _refuse(checker, node, ty):
    record = checker.records.get(ty.name)
    if ty.name == "error": hint = "Handle the error first, with try or catch."
    elif record is not None and record.attrs.get("error_enum"): hint = "Write error_message(e) or error_name(e)."
    elif is_id(ty): hint = "Write id_index(id)."
    elif ty.name in checker.generics: hint = f"Add where {ty.name}: format.Describe to the function."
    elif record is not None and record.kind in {"type", "enum"}: hint = "Declare impl format.Describe for it from fields, or write describe by hand."
    else: hint = "{} takes integers, floats, bool, str, []u8, text.Text and types with format.Describe."
    checker.fail("E343", f"{{}} cannot write {checker.type_display(ty)}", node, hint)


def _argument(checker, node, names):
    """How an argument is written: (piece, the type of its parameter, whether that is a ref parameter)."""
    if node.kind == "prefix" and node.value == "mut":
        checker.fail("E111", "An argument of format.write is read, and takes no mut", node)
    ty = checker.read_through(node, checker.expr(node, projection_base=True), owning=True)
    if ty.elem is None and not ty.args and ty.size is None:
        if ty.name in _UNSIGNED: return "unsigned", ty, False
        if ty.name in _SIGNED: return "signed", ty, False
        if ty.name in {"bool", "f32", "f64"}: return ty.name, ty, False
        if ty == STRING: return "str", ty, False
    if ty == _BYTES or ty.elem == Ty("u8") and (ty.name == "array" or ty.name == "buffer" and ty.size is None): return "bytes", _BYTES, False
    if ty == checker.functions[names["owned_text"].value].attrs["params"][1].attrs["type"]: return "text", ty, True
    from crank_lang.frontend.traits import implements
    if not borrowed_type(ty) and implements(checker, names["Describe"].value, ty): return "describe", ty, True
    _refuse(checker, node, ty)


class _Chain:
    """The body of the function that a call becomes."""

    def __init__(self, token, names, buffered, target=None):
        self.token, self.names, self.buffered, self.target, self.calls = token, names, buffered, target, []

    def node(self, kind, value=None, children=(), attrs=None): return Node(kind, self.token, value, list(children), attrs or {})

    def name(self, value): return self.node("name", value)

    def out(self): return self.node("prefix", "mut", [self.name("out")]) if self.target is None else clone_ast(self.target)

    def call(self, function, *operands):
        head = function if isinstance(function, Node) else self.name(self.names[function].value if function in self.names else function)
        self.calls.append(self.node("call", None, [head, *operands]))

    def text(self, value):
        data = value.encode()
        if not data: return
        if len(data) == 1: self.call("buffer.push" if self.buffered else "byte", self.out(), self.node("literal", data[0]))
        else: self.call("buffer.append" if self.buffered else "text", self.out(), self.node("literal", value))

    def value(self, piece, ty, value):
        def wide(name): return value if ty.name == name else self.node("cast", None, [value], {"type": Ty(name)})
        if piece == "describe" and not self.buffered:
            method = self.node("member", "describe", [self.name(self.names["Describe"].value)])
            return self.call(method, value, self.out())
        function, value = {
            "unsigned": (("decimal_u64", "append_u64"), wide("u64")),
            "signed": (("decimal_i64", "append_i64"), wide("i64")),
            "bool": (("boolean", "append_bool"), value),
            "f32": (("put_f32", "append_f32"), value),
            "f64": (("put_f64", "append_f64"), value),
            "str": (("text", "buffer.append"), self.node("call", None, [self.name("view"), value]) if self.buffered else value),
            "bytes": (("bytes", "buffer.append"), value),
            "text": (("owned_text", "buffer.append"), self.node("call", None, [self.names["as_bytes"], value]) if self.buffered else value),
            "describe": (("", "append"), value),
        }[piece]
        self.call(function[self.buffered], self.out(), value)

    def body(self, passes_on):
        """Each call is tried, but the last one is the result if passes_on: it fails with the enum of the function."""
        result = self.calls.pop() if passes_on and self.calls else None
        body = [self.node("expr", None, [self.node("prefix", "try", [call])]) for call in self.calls]
        return body if result is None else [*body, self.node("return", None, [result])]


_SCALARS = frozenset({"unsigned", "signed", "bool", "f32", "f64", "str"})


def _place(node):
    """The variable that a chain of fields starts from, or None for another expression."""
    while node.kind == "member": node = node.children[0]
    return node.value if node.kind == "name" else None


def _settled(node):
    """Whether node reads nothing but locals and literals, so that it has one value however late it is read."""
    if node.kind in {"binary", "cast"} or node.kind == "prefix" and node.value in {"-", "!", "~"}:
        return all(map(_settled, node.children))
    return node.kind == "literal" or node.kind == "name" and node.attrs.get("resolved", VOID).name != "ref"


def _writes(node):
    """Whether evaluating node may change a local, which takes a mut argument."""
    from crank_lang.frontend.error_handlers import nodes_of
    return any(part.kind == "prefix" and part.value == "mut" for part in nodes_of(node))


def _in_place(checker, call, names, buffered, texts, kinds, target, values):
    """The statements that a tried call can become, or None if an argument needs the call.

    A number, bool or str that a write could change, or that runs code, is read before the first one."""
    lent = _place(target.children[0])
    if lent is None: return None  # an index would be evaluated for each piece
    before, operands = [], []
    for index, ((piece, ty, _), value) in enumerate(zip(kinds, values)):
        root = _place(value)
        changed = any(_writes(later) for later in values[index + 1:])
        if piece not in _SCALARS:
            if root is None or root == lent or changed: return None
        elif value.kind != "literal" and changed or not _settled(value) or lent in checker.shared_roots(value):
            name = f"@write_{call.token.start}_{index}"
            before.append(Node("bind", value.token, name, [value], {"mutable": False, "type": None, "hidden": True}))
            value = Node("name", value.token, name)
        operands.append((piece, ty, value))
    chain = _Chain(call.token, names, buffered, target)
    chain.text(texts[0])
    for (piece, ty, value), text in zip(operands, texts[1:]):
        chain.value(piece, ty, value)
        chain.text(text)
    return before, chain


def splice(checker, body, index):
    """Put the chain in the place of body[index], a statement that was checked and tries the call last expanded.

    Returns the index of the last statement that took its place, or of the statement itself."""
    call, name, made, checker.format_chain = *checker.format_chain, None
    statement = body[index]
    tried = statement.children[0] if statement.kind == "expr" else None
    if made is None or tried is None or tried.kind != "prefix" or tried.value != "try" or tried.children[0] is not call: return index
    before, chain = made
    chain.token = tried.token
    lines = [*before, *chain.body(False)]
    if not lines: return index
    # The call was checked, so its function has done its work.
    function = checker.functions.pop(name)
    declared = checker.program.children  # which the checker walks at this moment
    del declared[next(at for at in range(len(declared) - 1, -1, -1) if declared[at] is function)]
    checker.instances = {instance for instance in checker.instances if instance[0] != name}
    sink, checker.index_sink = checker.index_sink, None
    try:
        for line in lines: checker.stmt(line)
    finally: checker.index_sink = sink
    body[index:index + 1] = lines
    return index + len(lines) - 1


def expand(checker, call):
    """Check a call of format.write and point it at a new function that makes the writes.

    Returns the type of the call when nothing may be declared, else None: the caller
    then checks the call as any other."""
    names, callee = call.attrs.pop("format_pieces"), call.children[0]
    if checker.index_sink is not None: checker.index_sink.reference(callee.token, callee.value, checker.functions[callee.value], None)
    arguments = call.children[1:]
    if len(arguments) < 2:
        checker.fail("E108", "format.write expects a target and a format", call, 'Write format.write(mut out, "line {}\\n", value).')
    target, line, *values = arguments
    sink, checker.index_sink = checker.index_sink, None  # the check of the call that is made reports each name
    try:
        buffered, out = _target(checker, target, names)
        texts, holes = pieces(_literal(checker, line))
        if len(values) != len(holes):
            count = lambda n, word: f"{n} {word}{'' if n == 1 else 's'}"
            place = holes[len(values)] if len(values) < len(holes) else values[len(holes)].token
            raise Fault("E341", f"The format has {count(len(holes), 'placeholder')} and the call {count(len(values), 'value')}", place,
                        "This {} has no value." if len(values) < len(holes) else "No {} is left for this value.")
        kinds = [_argument(checker, value, names) for value in values]
    finally: checker.index_sink = sink
    describes = buffered and any(piece == "describe" for piece, _, _ in kinds)
    function = names["append" if describes else "append_bool" if buffered else "text"].value
    result = checker.functions[function].attrs["return"]
    if getattr(checker, "return_candidates", None) is not None: return result
    chain = _Chain(call.token, names, buffered)
    parameters = [chain.node("param", "out", attrs={"type": out, "mutable": True, "comptime": False})]
    chain.text(texts[0])
    for index, ((piece, ty, readonly), text) in enumerate(zip(kinds, texts[1:])):
        attrs = {"type": ty, "mutable": False, "comptime": False}
        if readonly: attrs["readonly"] = True
        parameters.append(chain.node("param", f"a{index}", attrs=attrs))
        chain.value(piece, ty, chain.name(f"a{index}"))
        chain.text(text)
    passes_on = not describes or kinds[-1][0] == "describe" and not texts[-1]
    owner, attrs, given = checker.current, {"using": None, "constraints": []}, []
    symbolic = checker.generics | checker.integer_params
    if any(checker.mentions_unbound(ty, symbolic) for _, ty, _ in kinds):
        comptime = [clone_ast(p) for p in owner.attrs["params"] if p.attrs["comptime"]]
        parameters[:0] = comptime
        given = [chain.name(p.value) for p in comptime]
        attrs["constraints"] = clone_ast(owner.attrs.get("constraints", []))
        if owner.attrs.get("bounds"): attrs["bounds"] = {name: list(traits) for name, traits in owner.attrs["bounds"].items()}
    from crank_lang.frontend.closures import _function_name
    counts = checker.__dict__.setdefault("format_calls", {})
    counts[id(owner)] = number = counts.get(id(owner), 0) + 1
    place = f"test_{owner.token.line}" if owner.kind == "test" else owner.value
    name = _function_name(checker, f"{FUNCTION}{number}__{place}")
    checker.__dict__.setdefault("display_names", {})[name] = "format.write"
    made = Node("fn", copy(call.token), name, chain.body(passes_on), {"params": parameters, "return": result, "written_in_place": True, **attrs})
    checker.program.children.append(made)
    checker.functions[name] = made
    call.children = [chain.name(name), *given, target, *values]
    checker.rewritten = True
    checker.format_chain = call, name, _in_place(checker, call, names, buffered, texts, kinds, target, values)
    return None
