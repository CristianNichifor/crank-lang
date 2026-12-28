"""Omit explicit type arguments when both spellings lower to the same scalar call."""

from pathlib import Path
import re

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Fault, NUMBERS
from crank_lang.semantics.function_effects import compute_function_effects, effect_names


_SCALARS = NUMBERS | {"bool"}
_TYPE_ARGUMENT = re.compile(r"\([ \t]*(?:" + "|".join(sorted(_SCALARS)) + r")[ \t]*,")
_CLOSE = re.compile(r"[ \t]*\)")


def _candidate(program, source, start, end):
    """Use the unmodified syntax. Checking can insert inferred arguments."""
    for caller in program.children:
        if caller.kind != "fn" or any(p.attrs["comptime"] for p in caller.attrs["params"]):
            continue
        for call in nodes_of(caller):
            if call.kind != "call" or len(call.children) < 3:
                continue
            name, *args = call.children
            if any(arg.kind != "name" for arg in args) or args[0].value not in _SCALARS:
                continue
            if name.kind == "member" and name.children[0].kind == "name":
                base = name.children[0].token
                if base.start > start or source[base.end:name.token.start].strip(" \t") != ".":
                    continue
            elif name.kind != "name" or name.token.start > start:
                continue
            # Require the exact separators too. No parentheses around arguments,
            # comments or line breaks can be swallowed by the deletion.
            if source[name.token.end:call.token.end].strip(" \t") != "(":
                continue
            if source[call.token.end:args[0].token.start].strip(" \t"):
                continue
            if any(source[a.token.end:b.token.start].strip(" \t") != "," for a, b in zip(args, args[1:])):
                continue
            closing = _CLOSE.match(source, args[-1].token.end)
            if closing and end <= closing.end():
                return caller.value, call


def _type_arguments(analysis, path, call):
    """Match the checked declaration by source location, even across imports."""
    name, *args = call.children
    site = analysis.index.at(path, name.token.start)
    if site is None or site[:2] != (name.token.start, name.token.end) or site[3] is None:
        return None
    target = site[3]
    if target[0] not in analysis.sources or (name.kind == "member" and target[0] == path):
        return None
    matches = [fn for fn in analysis.declarations()
               if fn.kind == "fn" and fn.token.file == target[0] and fn.token.text == "fn"
               and analysis.index.site(fn.token, fn.value) == target]
    if len(matches) != 1:
        return None
    fn, = matches
    if any(fn.attrs.get(key) for key in ("foreign", "constraints", "using")):
        return None
    params = fn.attrs["params"]
    types = {p.value for p in params if p.attrs["comptime"] and p.attrs["type"].name == "Type"}
    count = len(types)
    if not count or count >= len(args) or len(params) != len(args):
        return None
    runtime = params[count:]
    if (any(p.attrs["comptime"] or p.attrs["mutable"] or p.attrs.get("readonly") for p in runtime)
            or not types <= {p.attrs["type"].name for p in runtime}
            or any(arg.value not in _SCALARS for arg in args[:count])):
        return None
    return target, args[count].token.start


def _evidence(analysis, path, caller, call, target):
    """A numbered instance name alone is not proof of the same specialization."""
    site = analysis.index.at(path, call.children[0].token.start)
    if site is None or site[3] != target:
        return None
    ir = analysis._lowered()
    if ir is None or caller not in ir.functions:
        return None
    calls = [node for node in nodes_of(ir.functions[caller])
             if node.kind == "call" and node.token.start == call.token.start and node.token.file == path]
    if len(calls) != 1 or "indirect" in calls[0].attrs:
        return None
    node, = calls
    name, args = ir.call_parts(node)
    fn = ir.functions.get(name)
    if (fn is None or not fn.attrs.get("specialization_identity")
            or analysis.index.site(fn.token, call.children[0].value) != target):
        return None
    result = node.attrs.get("resolved")
    params = fn.attrs["params"]
    if (result is None or result != fn.attrs["return"] or result.name not in _SCALARS | {"void"}
            or len(args) != len(params)):
        return None
    operands = []
    for arg, param in zip(args, params):
        ty = param.attrs["type"]
        if (arg.kind != "name" or "binding" not in arg.attrs
                or ty.name not in _SCALARS or arg.attrs.get("resolved") != ty):
            return None
        operands.append((arg.value, arg.attrs["binding"], ty))
    effects = compute_function_effects(ir, origins=False)
    if name not in effects or effect_names(effects[name]):
        return None
    return name, fn.attrs["specialization_identity"], operands, result, effects


def comptime_actions(server, params):
    from .lsp_server import LineIndex, path_from_uri

    selection = params.get("range")
    uri = params["textDocument"]["uri"]
    path = path_from_uri(uri)
    source = server.documents.get(path)
    if not selection or not source or ("comptime" not in source and "import" not in source):
        return []
    lines = LineIndex(source)
    start, end = (lines.offset(selection[key], server.encoding) for key in ("start", "end"))
    if start > end or server._range(lines, start, end) != selection:
        return []
    # Avoid copying the parsed module on unrelated cursor movements.
    line_start = source.rfind("\n", 0, start) + 1
    line_end = source.find("\n", start)
    if not _TYPE_ARGUMENT.search(source, line_start, line_end if line_end >= 0 else len(source)):
        return []
    try:
        candidate = _candidate(server.parse_cache.parse(Path(path), source), source, start, end)
        if candidate is None:
            return []
        caller, call = candidate
        original = server.analysis(path)
        # Request the whole program when the editor only has a module index.
        if original.sources.get(path) != source or any(original.grouped.values()) or original.program is None:
            return []
        arguments = _type_arguments(original, path, call)
        if arguments is None:
            return []
        target, finish = arguments
        before = _evidence(original, path, caller, call, target)
        if before is None:
            return []
        begin = call.token.end
        edited = source[:begin] + source[finish:]
        checked = server.analyse_overlay(path, {**server.documents, path: edited})
        if (checked is None or any(checked.grouped.values())
                or checked.sources != {**original.sources, path: edited}):
            return []
        if target[0] == path and target[1] >= finish:
            shift = finish - begin
            target = path, target[1] - shift, target[2] - shift
        if before != _evidence(checked, path, caller, call, target):
            return []
    except (Fault, RecursionError):
        return []
    edit = {"range": server._range(lines, begin, finish), "newText": ""}
    return [{"title": "Omit inferred comptime arguments", "kind": "refactor.rewrite",
             "edit": {"changes": {uri: [edit]}}}]
