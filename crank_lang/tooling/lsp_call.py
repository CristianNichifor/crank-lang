"""Offer checked edits to calls, local bindings and explicit ownership transfers."""

from pathlib import Path
import re

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, lex


_CLOSE = re.compile(r"[ \t]*\)")
# The checker's E110 for a mut operand that is not a place, such as mut view(x).
_NOT_A_PLACE = "Mutable access requires a variable, field, or element"

def _try_site(program, diagnostic):
    """E151 points to the statement. E103 points to the call's opening parenthesis."""
    token = diagnostic.token
    for node in nodes_of(program):
        if node.token.start != token.start or node.token.end != token.end:
            continue
        if diagnostic.code == "E151":
            if node.kind != "expr":
                continue
            node = node.children[0]
        if node.kind != "call":
            continue
        head = node.children[0]
        if head.kind == "member":
            head = head.children[0]
        if head.kind == "name" and head.token.kind == "id":
            return head.token.start
    return None


def _local_let(program, diagnostic, source, index, path):
    """Trace the written place to its checked declaration, even under shadowing."""
    if index is None:
        return None
    token = diagnostic.token
    for node in nodes_of(program):
        if node.kind != "assign" and not (node.kind == "prefix" and node.value == "mut"):
            continue
        place = node.children[0]
        if (place.token.start, place.token.end) != (token.start, token.end):
            continue
        while place.kind in ("index", "member"):
            place = place.children[0]
        if place.kind != "name" or diagnostic.hint != f"Declare '{place.value}' with mut instead of let.":
            return None
        name = place.token
        use = index.at(path, name.start)
        if not use or use[:2] != (name.start, name.end) or not use[3] or use[3][0] != path:
            return None
        _, start, end = use[3]
        if not any(n.kind == "bind" and n.value == place.value and n.attrs.get("mutable") is False
                   and (n.token.start, n.token.end) == (start, end) for n in nodes_of(program)):
            return None
        # The binding token is the name. Find the keyword without touching trivia.
        tokens, issues = lex(source[:start])
        if issues:
            return None
        previous = next((t for t in reversed(tokens) if t.kind not in ("space", "nl", "comment", "eof")), None)
        return previous if previous and previous.text == "let" else None
    return None


def _move_site(program, token):
    """Only direct arguments, initializers and returns have a simple owner operand."""
    for node in nodes_of(program):
        if node.kind == "call":
            operands = node.children[1:]
        elif node.kind == "return" or (node.kind == "bind" and node.token.kind == "id"
                                       and node.token.text == node.value):
            operands = node.children
        else:
            continue
        if any(arg.kind == "name" and arg.value == token.text and arg.token.start == token.start
               and arg.token.end == token.end for arg in operands):
            return True
    return False


def _storage_edit(program, token, source):
    """mut view(name) -> mut name. A mut []T parameter borrows the named storage itself."""
    for outer in nodes_of(program):
        if outer.kind != "call":
            continue
        for arg in outer.children[1:]:
            if arg.kind != "prefix" or arg.value != "mut" or len(arg.children) != 1:
                continue
            call = arg.children[0]
            if call.kind != "call" or (call.token.start, call.token.end) != (token.start, token.end):
                continue
            if len(call.children) != 2:
                return None
            head, place = call.children
            if (head.kind != "name" or head.value != "view" or place.kind != "name"
                    or place.token.kind != "id"):
                return None
            start, name = head.token.start, source[place.token.start:place.token.end]
            # Delete only "view(" and ")" around one written name. A comment, a line
            # break or any other operand between them is kept by declining.
            if (source[start:call.token.end] != "view(" or name != place.value
                    or source[call.token.end:place.token.start].strip(" \t")):
                return None
            closing = _CLOSE.match(source, place.token.end)
            if closing is None:
                return None
            return start, closing.end(), "Pass storage without view", name
    return None


def _function_edit(program, diagnostic, source):
    """A local function or a unique qualified call suggested by the checker."""
    token = diagnostic.token
    qualified = re.fullmatch(r"Write ((?:\w+\.)+)(\w+)\((mut )?(\w+)(, \.\.\.)?\)\.", diagnostic.hint or "")
    if qualified:
        namespace, name, mode, owner, rest = qualified.groups()
        target = namespace + name
    else:
        name = target = token.text
        mode = ""
        if diagnostic.code != "E295" or not any(node.kind == "fn" and node.value == name for node in program.children):
            return None
    for call in nodes_of(program):
        if call.kind != "call": continue
        member = call.children[0]
        site = call if diagnostic.code == "E228" else member
        if member.kind != "member" or member.value != name or site.token.start != token.start:
            continue
        receiver = member.children[0]
        if receiver.kind != "name" or receiver.token.kind != "id": return None
        start, end = receiver.token.start, call.token.end
        # Replace only a contiguous prefix. Keep the arguments, comments
        # inside the parentheses, and the closing delimiter in place.
        if source[start:end] != f"{receiver.value}.{name}(": return None
        comma = ", " if len(call.children) > 1 else ""
        if qualified and (owner != receiver.value or bool(rest) != bool(comma)):
            return None
        return start, end, f"Call {target} as a function", f"{target}({mode or ''}{receiver.value}{comma}"
    return None


def _argument_edit(program, diagnostic, source, analysis, path, remove, intrinsic):
    token = diagnostic.token
    def arguments():
        for call in nodes_of(program):
            if call.kind != "call":
                continue
            head = call.children[0]
            if not intrinsic:
                yield from call.children[1:]
            elif head.kind == "name" and head.value == intrinsic and len(call.children) > 1:
                yield call.children[1]

    arg = next((a for a in arguments() if a.token.start == token.start and a.token.end == token.end), None)
    if arg is None:
        return None
    if diagnostic.code in ("E103", "E360"):
        if arg.kind != "name":
            return None
        title, end = "Wrap argument in view", token.end
        replacement = f"view({source[token.start:end]})"
    elif remove:
        if (arg.kind != "prefix" or arg.value != "mut" or arg.children[0].kind != "name"
                or analysis.index is None or not analysis.index.removable_mut.get((path, token.start))):
            return None
        end = arg.children[0].token.start
        gap = source[token.end:end]
        if not gap or gap.strip(" \t"):
            return None
        title, replacement = "Remove mut from argument", ""
    else:
        if arg.kind != "name":
            return None
        title, replacement, end = "Add mut to argument", "mut ", token.start
    return token.start, end, title, replacement


def call_actions(server, params):
    from .lsp_server import path_from_uri

    requested = [d for d in (params.get("context") or {}).get("diagnostics", ())
                 if d.get("source") == "crank" and d.get("code") in ("E110", "E111", "E103", "E360", "E151", "E160", "E228", "E295")]
    if not requested:
        return []
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not source:
        return []
    analysis = server.analysis(path)
    found = analysis.grouped.get(path, ())
    if analysis.sources.get(path) != source or len(found) != 1:
        return []
    diagnostic = found[0]
    remove = propagate = storage = False
    intrinsic = None
    if diagnostic.code == "E110":
        # A string literal has the same message with a hint: its bytes stay read-only.
        storage = diagnostic.message == _NOT_A_PLACE and not diagnostic.hint
        if not storage and not diagnostic.message.startswith("Cannot mutate immutable binding "):
            return []
    elif diagnostic.code == "E111":
        if diagnostic.message.startswith("Parameter "):
            remove = diagnostic.message.endswith(" does not accept an explicit mut argument")
            if not remove and not diagnostic.message.endswith(" requires an explicit mut argument"):
                return []
        else:
            # Aliases and other operations also report E111.
            match = re.fullmatch(r"(\w+(?:\.\w+)?) requires an explicit mut (?:buffer|ByteBuilder|slab|Arena) argument",
                                 diagnostic.message)
            if not match or not diagnostic.hint:
                return []
            intrinsic = match.group(1)
    elif diagnostic.code == "E228":
        if not diagnostic.message.startswith("A trait method is called through its trait: "):
            return []
    elif diagnostic.code == "E295":
        if diagnostic.message != f"{diagnostic.token.text} is not called on a value":
            return []
    elif diagnostic.code == "E160":
        # E160 also covers invalid transfers and subsequent uses of moved owners.
        name = diagnostic.token.text
        if diagnostic.message != f"Moving {name!r} requires 'move {name}'":
            return []
    elif diagnostic.code == "E151":
        if diagnostic.message != "Unhandled error union":
            return []
        propagate = True
    elif diagnostic.code == "E103":
        hint = diagnostic.hint or ""
        propagate = (hint == "Use try or catch to handle this error union."
                     or hint.startswith("Write return try "))
        if not propagate and diagnostic.message != "Expected []u8, found str":
            return []
    elif diagnostic.code == "E360":
        # Only infer a type by making a slice argument explicit. Other
        # undetermined parameters need a type or an annotation from the user.
        if "which does not match []" not in (diagnostic.hint or ""):
            return []
    else:
        return []
    lines = server.lines_of(analysis, path)
    current = server._diagnostic(lines, diagnostic, analysis)
    if not any(d.get("code") == diagnostic.code and d.get("range") == current["range"]
               and d.get("message") == current["message"]
               for d in requested):
        return []
    token = diagnostic.token
    selection = params.get("range")
    if selection is not None:
        start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
        if not token.start <= start <= end <= token.end or server._range(lines, start, end) != selection:
            return []
    # Check the original syntax, before specialization or lowering rewrites arguments.
    try:
        program = server.parse_cache.parse(Path(path), source)
        if storage:
            candidate = _storage_edit(program, token, source)
            if candidate is None:
                return []
            start, end, title, replacement = candidate
        elif diagnostic.code == "E110":
            keyword = _local_let(program, diagnostic, source, analysis.index, path)
            if keyword is None:
                return []
            start, end = keyword.start, keyword.end
            title, replacement = "Make local binding mutable", "mut"
        elif diagnostic.code == "E160":
            if not _move_site(program, token):
                return []
            start = end = token.start
            title, replacement = "Transfer ownership with move", "move "
        elif diagnostic.code in ("E228", "E295"):
            candidate = _function_edit(program, diagnostic, source)
            if candidate is None:
                return []
            start, end, title, replacement = candidate
        elif propagate:
            start = _try_site(program, diagnostic)
            if start is None:
                return []
            title, replacement, end = "Propagate call error with try", "try ", start
        else:
            candidate = _argument_edit(program, diagnostic, source, analysis, path, remove, intrinsic)
            if candidate is None:
                return []
            start, end, title, replacement = candidate
    except (Fault, RecursionError):
        return []
    edited = source[:start] + replacement + source[end:]
    checked = server.analyse_overlay(path, {**server.documents, path: edited})
    if checked is None or any(checked.grouped.values()):
        return []
    if diagnostic.code in ("E228", "E295"):
        if "." not in replacement:
            resolved = checked.index.at(path, start)
            if not resolved or not resolved[3] or resolved[3][0] != path or resolved[3] not in checked.index.functions:
                return []
        if checked.sources != {**analysis.sources, path: edited}:
            return []
    if (storage or intrinsic) and checked.sources != {**analysis.sources, path: edited}:
        return []
    edit ={"range": server._range(lines, start, end), "newText": replacement}
    return [{"title": title, "kind": "quickfix", "diagnostics": [current],
             "edit": {"changes": {uri: [edit]}}}]
