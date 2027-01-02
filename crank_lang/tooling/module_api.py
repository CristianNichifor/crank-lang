"""crank api: the declarations that other modules can use, in source order.

The text has no comments of the source and no bodies. It also has the private
types that an exported declaration names, since importers depend on their layout.
What the compiler infers from a body is a comment below the declaration. --json
prints the whole interface (crank_lang/semantics/module_interface.py), which
also has the bodies that importers compile themselves. --contracts-only
projects public source declarations and adjacent documentation separately,
with the impl blocks whose trait and type importers can name.
"""
import difflib
import json
from pathlib import Path
import sys

from crank_lang.frontend.frontend import Parser
from crank_lang.semantics.function_effects import effect_names
from crank_lang.semantics.interface_facts import BORROW, EFFECTS, UNKNOWN
from crank_lang.semantics.module_interface import DECLARED, Interface
from crank_lang.tooling.source_formatter import format_source


SYSTEM = "system memory"


class _Declarations(Parser):
    """Notes the first and last token of each declaration of the file."""

    def __init__(self, source):
        super().__init__(source)
        self.spans, self._nested = [], False

    def decl(self):
        if self._nested: return super().decl()
        start, self._nested = self.pos, True
        try: node = super().decl()
        finally: self._nested = False
        self.spans.append((node, self.tokens[start:self.pos]))
        return node


def _without_bodies(tokens):
    """The tokens of one declaration, where a function keeps its signature alone.

    A default method of a trait keeps empty braces: an implementation may leave it out.
    """
    kept, at = [], 0
    in_trait = any(token.text == "trait" for token in tokens[:5])
    while at < len(tokens):
        signature = tokens[at].text == "fn" and at + 2 < len(tokens) and tokens[at + 1].kind == "id" and tokens[at + 2].text == "("
        kept.append(tokens[at]); at += 1
        if not signature: continue
        depth = 0
        while at < len(tokens):
            text = tokens[at].text
            # A method without a body ends where the next member starts.
            if not depth and (text in {"{", "}", ";"} or text == "type" or text == "fn" and tokens[at + 1].text != "("): break
            depth += (text in {"(", "["}) - (text in {")", "]"})
            kept.append(tokens[at]); at += 1
        if at == len(tokens) or tokens[at].text != "{": continue
        opened = at
        while True:
            depth += (tokens[at].text == "{") - (tokens[at].text == "}")
            at += 1
            if not depth: break
        if in_trait: kept += [tokens[opened], tokens[at - 1]]
    return kept


def _text(source, tokens):
    """The tokens as source lines, with the spaces that stand between them in source."""
    text, previous = "", None
    for token in tokens:
        if previous is not None:
            between = source[previous.end:token.start]
            if "\n" in between:
                line = source.rfind("\n", 0, token.start) + 1
                text += "\n" + " " * (len(source[line:token.start]) - len(source[line:token.start].lstrip()))
            elif between: text += " "
        text += token.text
        previous = token
    return text


def _function_notes(item):
    """The facts of a function that its caller has to know. --json has all of them."""
    borrow, effects = item.get(BORROW), item.get(EFFECTS)
    if borrow is None: return []
    if borrow == UNKNOWN: return [UNKNOWN]
    parameters = item[DECLARED]["attrs"]["params"]
    names = [parameter["value"] for parameter in parameters]
    lent = {index for index, parameter in enumerate(parameters) if parameter["attrs"]["mutable"] or parameter["attrs"].get("readonly")}

    def owners(roots, besides=None):
        """The parameters and allocators that roots name, without an argument that only moves."""
        found = {SYSTEM if root["kind"] == "system" else names[root["index"]] for root in roots
                 # An arena of the function itself has no parameter.
                 if root["kind"] == "system" or root["kind"] != "local" and root["index"] != besides and (besides is not None or root["kind"] != "input" or root["index"] in lent)}
        return sorted(found)

    notes = []
    def note(label, values):
        if values: notes.append(f"{label}{', '.join(values)}")
    note("result: view of ", [{"static": "static data", UNKNOWN: "unknown"}.get(origin) or names[origin] for origin in borrow["view_of"] or ()])
    note("result: memory of ", owners([root for held in borrow["result"] for root in held["roots"]]))
    note("result: id of ", sorted({names[held["parameter"]] for held in borrow["ids"]["result"]}))
    for index, name in enumerate(names):
        note(f"{name} keeps: ", owners([root for store in borrow["stores"] if store["parameter"] == index
                                        for held in store["from"] for root in held["roots"]], index))
        note(f"{name} keeps a view of: ", owners([root for store in borrow["borrow_stores"] if store["parameter"] == index for root in store["from"]], index))
    for held in borrow["ids"]["slab_of"]: notes.append(f"{names[held['parameter']]}: id of {names[held['slab']]}")
    note("ends the ids of: ", sorted({names[held["parameter"]] for held in borrow["ids"]["clears"]}))
    allocates = effects["allocates_from"]
    if any(root["kind"] == "local" for root in allocates) and not {"hosted", "native"}.isdisjoint(effects["constructs"]):
        allocates = [*allocates, {"kind": "system"}]  # which backs an arena of the function itself
    note("uses: ", [owner if owner == SYSTEM else f"memory of {owner}" for owner in owners(allocates)])
    return notes + _host_notes(effects, "")


def _host_notes(effects, prefix):
    notes = []
    if effects["host"]: notes.append(f"{prefix}reaches: {', '.join(effects['host'])}")
    if effects["host_through_arguments"]: notes.append(f"{prefix}reaches through an argument: {', '.join(effects['host_through_arguments'])}")
    return notes


def _type_notes(item):
    facts = item[DECLARED].get("facts")
    if facts is None: return []
    if facts == UNKNOWN: return [UNKNOWN]
    notes = ["owns memory"] if facts["owns"] else []
    if facts["must_consume"]: notes.append("must be consumed")
    if facts["holds"]: notes.append(f"holds: {', '.join(facts['holds'])}")
    if "included_data" in facts: notes.append(f"data through include: {', '.join(facts['included_data'])}")
    return notes + ([f"its Cleanup: {UNKNOWN}"] if item[EFFECTS] == UNKNOWN else _host_notes(item[EFFECTS], "its Cleanup "))


def _notes(node, interface):
    def function_notes(name):
        notes = _function_notes(interface.items[name])
        if interface.may_effects is None:
            return notes
        summary = interface.may_effects.get(name)
        if summary is None:
            return [*notes, "inferred effects: unavailable"]
        effects = ", ".join(effect_names(summary))
        return [*notes, f"inferred effects: {effects or 'none tracked'}"]

    if node.kind == "fn": return function_notes(node.value)
    if node.kind in {"type", "enum"}: return _type_notes(interface.items[node.value])
    if node.kind != "impl": return []
    return [f"{method.value.rsplit('__', 1)[-1]}: {note}" for method in node.children for note in function_notes(method.value)]


def api_text(source, interface=None):
    """The exported declarations of a module that has no faults, with the facts of interface."""
    source = format_source(source) or source
    parser = _Declarations(source)
    parser.program()
    shown, private, words = {}, {}, set()
    for at, (node, tokens) in enumerate(parser.spans):
        if node.kind in {"module", "import"}: continue
        tokens = _without_bodies(tokens)
        exported = tokens[0].text in {"pub", "export"}
        text = _text(source, tokens)
        # export and pub mean the same, except that only export gives a function to C.
        if exported and tokens[1].text == "fn": text = "pub" + text.removeprefix(tokens[0].text)
        if interface is not None and (exported or node.kind == "impl" or node.kind in {"type", "enum"} and node.value in interface.items):
            text = "\n    // ".join([text, *_notes(node, interface)])
        if exported or node.kind == "impl":
            shown[at] = text
            words.update(token.text for token in tokens if token.kind == "id")
        elif node.kind in {"type", "enum", "context", "type_alias", "const", "trait"}:
            private[at] = node.value, text, {token.text for token in tokens if token.kind == "id"}
    while named := [at for at, (name, _, _) in private.items() if name in words]:
        for at in named:
            _, shown[at], more = private.pop(at)
            words |= more
    return "".join(shown[at] + "\n" for at in sorted(shown))


_IMPL_SUBJECTS = {"type", "enum", "trait", "context", "type_alias"}


def _field_start(field, positions):
    i = positions[field.token.start]
    if "align" in field.attrs:
        i -= 4  # align ( integer-literal )
    if field.attrs.get("private"):
        i -= 1
    return i


def _contract_tokens(node, tokens):
    if node.kind in {"fn", "trait", "impl"}:
        return _without_bodies(tokens)
    if node.kind == "const":
        # Initializers can name private constants or contain large data tables.
        # A missing "=" must not end the _contracts generator with StopIteration.
        return tokens[:next((i for i, t in enumerate(tokens) if t.text == "="), len(tokens))]
    if (node.kind != "type" or node.attrs.get("distinct")
            or not any(field.attrs.get("private") for field in node.children)):
        return tokens

    # Fields need no separator. Use the parser's field positions to keep each
    # public field with its alignment and complete (possibly nested) type.
    positions = {t.start: i for i, t in enumerate(tokens)}
    starts = [_field_start(field, positions) for field in node.children]
    visible = tokens[:starts[0]]
    starts.append(len(tokens) - 1)
    for field, start, end in zip(node.children, starts, starts[1:]):
        if not field.attrs.get("private"):
            visible.extend(tokens[start:end])
    return visible + tokens[-1:]


def _leading_docs(token, docs):
    first = token.line
    while first - 1 in docs:
        first -= 1
    return [docs[line] for line in range(first, token.line)]


def _documented_members(node, tokens, docs):
    """Add comments only at retained member starts, never inside signatures or bodies."""
    if not docs or node.kind not in {"type", "enum", "trait", "impl"}:
        return tokens
    if node.kind == "type":
        positions = {t.start: i for i, t in enumerate(tokens)}
        starts = {tokens[_field_start(field, positions)].start for field in node.children
                  if field.kind == "field" and not field.attrs.get("private")}
    else:
        starts = {member.token.start for member in node.children}
        # Trait associated types are stored as names rather than child nodes.
        if node.kind == "trait":
            starts.update(t.start for t in tokens if t.text == "type")
    result = []
    for token in tokens:
        if result and result[-1].line < token.line and token.start in starts:
            result.extend(_leading_docs(token, docs))
        result.append(token)
    return result


def _contracts(source):
    """Project checked source independently of the compiler's interface hashes."""
    parser = _Declarations(source)
    parser.program()
    lines = source.split("\n")
    docs = {t.line: t for t in parser.lossless
            if t.kind == "comment" and t.text.startswith("///")
            and not lines[t.line - 1][:t.col - 1].strip()}
    def public(node, tokens):
        return tokens[0].text in {"pub", "export"} and not node.attrs.get("export_core")

    # An impl has no pub of its own: importers see it when every local name
    # of its header is public, as with a public type that is Equal or MustConsume.
    local = {node.value: public(node, tokens) for node, tokens in parser.spans
             if node.kind in _IMPL_SUBJECTS and isinstance(node.value, str)}
    for node, tokens in parser.spans:
        name = node.value
        if node.kind == "impl":
            end = next((i for i, t in enumerate(tokens) if i > 1 and t.text in {"{", "from"}), len(tokens))
            # The name after a dot belongs to the imported namespace, not to this file.
            named = [local[t.text] for i, t in enumerate(tokens[1:end], 1)
                     if t.kind == "id" and t.text in local and tokens[i - 1].text != "."]
            if not named or not all(named):
                continue
            # One line, also when the header is written on several.
            name = " ".join(_text(source, tokens[1:end]).split())
        elif not public(node, tokens):
            continue
        attached = _leading_docs(tokens[0], docs)
        visible = _documented_members(node, _contract_tokens(node, tokens), docs)
        yield dict(kind=node.kind, name=name,
                   docs="\n".join(t.text[3:].removeprefix(" ") for t in attached),
                   declaration=_text(source, visible))


def _contract_text(items):
    for item in items:
        if item["docs"]:
            for line in item["docs"].split("\n"):
                yield ("/// " + line).rstrip()
        yield item["declaration"]


def api(path, *, as_json=False, declared=False, check=None, target=None, effects=False, compare=None, label=None,
        contracts_only=False):
    """Print the interface of one module, or compare it with the file check; return the exit status.

    label is how the caller spelled the module when path is the file of a bundled name."""
    interface = Interface(path, target, include_may_effects=effects and not declared)
    if contracts_only:
        items = list(_contracts(Path(path).read_text()))
        if as_json:
            print(json.dumps(dict(format="crank.api-contracts.v1", module=interface.module, items=items),
                             indent=1, sort_keys=True))
        else:
            for line in _contract_text(items):
                print(line)
        return 0
    if compare is not None:
        from .api_compatibility import report
        old = Interface(compare, target, include_may_effects=effects and not declared)
        return report(compare, old, path, interface, declared, as_json)
    if as_json:
        document = interface.document(declared)
        if interface.may_effects is not None:
            document["inferred_effects"] = interface.may_effects
        text = json.dumps(document, indent=1, sort_keys=True) + "\n"
    else:
        text = api_text(Path(path).read_text(), None if declared else interface)
    if check is None:
        sys.stdout.write(text)
        return 0
    difference = list(difflib.unified_diff(Path(check).read_text().splitlines(True), text.splitlines(True), check, str(label or path)))
    sys.stdout.writelines(difference)
    return 1 if difference else 0
