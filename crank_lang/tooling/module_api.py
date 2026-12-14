"""crank api: the declarations that other modules can use, in source order.

The text has no comments and no bodies. It also has the private types that an
exported declaration names, since importers depend on their layout. --json
prints the whole interface (crank_lang/semantics/module_interface.py), which
also has the bodies that importers compile themselves.
"""
import difflib
import json
from pathlib import Path
import sys

from crank_lang.frontend.frontend import Parser
from crank_lang.semantics.module_interface import Interface
from crank_lang.tooling.source_formatter import format_source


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


def api_text(source):
    """The exported declarations of a module that has no faults."""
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


def api(path, *, as_json=False, check=None):
    """Print the interface of one module, or compare it with the file check; return the exit status."""
    document = Interface(path).document()  # it also reports the faults of the module
    text = json.dumps(document, indent=1, sort_keys=True) + "\n" if as_json else api_text(Path(path).read_text())
    if check is None:
        sys.stdout.write(text)
        return 0
    difference = list(difflib.unified_diff(Path(check).read_text().splitlines(True), text.splitlines(True), check, str(path)))
    sys.stdout.writelines(difference)
    return 1 if difference else 0
