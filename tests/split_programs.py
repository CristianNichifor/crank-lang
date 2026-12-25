"""Programs of one file, taken apart into two or three modules that import each other by name.

A module checked alone gets from its imports what its text names and what the compiler looks up by itself. Programs
that a person wrote in one file name no module at all, so taken apart they ask for much of the second kind.
"""
import hashlib
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault, lex

ROOT = Path(__file__).resolve().parents[1]
_WORD = re.compile(r"[A-Za-z_]\w*")
_NAMED = {"fn", "type", "enum", "const", "trait"}
_STARTS = _NAMED | {"error", "impl", "import", "test", "distinct", "keypolicy", "extern", "foreign", "pub", "export", "own", "comptime"}
_TEXT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*')


def declarations(source):
    """[(kind, name or None, text)] of the top level, or None for a form that this does not know."""
    starts, depth, line = [], 0, 0
    for token in lex(source)[0]:
        if token.kind == "eof" or not token.text: continue
        if depth == 0 and token.line != line and token.text in _STARTS: starts.append(token.start)
        if token.text in ("(", "[", "{"): depth += 1
        elif token.text in (")", "]", "}"): depth -= 1
        line = token.line
    found = []
    for start, end in zip(starts, [*starts[1:], len(source)]):
        text = source[start:end]
        words = _WORD.findall(_TEXT.sub("", text))
        kind = next((word for word in words if word in _STARTS - {"pub", "export", "own", "comptime", "distinct", "error"}), None)
        if kind is None or kind in {"extern", "foreign"}: return None
        found.append((kind, words[words.index(kind) + 1] if kind in _NAMED else None, text))
    return found


def _exported(kind, text):
    if kind in {"impl", "keypolicy"} or re.match(r"\s*(pub|export)\b", text): return text
    return "pub " + text.lstrip()


def apart(source, random, modules=2):
    """{file: text} with some declarations, and all that they use, in modules of their own; None if nothing can go."""
    try: found = declarations(source)
    except Fault: return None
    if found is None: return None
    imports = "".join(text for kind, _, text in found if kind == "import")
    body = [part for part in found if part[0] != "import"]
    named = {name: place for place, (_, name, _) in enumerate(body) if name}
    uses = [{named[word] for word in _WORD.findall(_TEXT.sub("", text)) if word in named} - {place} for place, (_, _, text) in enumerate(body)]
    unnamed = [place for place, (kind, _, _) in enumerate(body) if kind in {"impl", "keypolicy"}]

    def closed(chosen):
        """With what they use, and the impls of their types and traits."""
        while True:
            more = chosen.union(*(uses[place] for place in chosen), (place for place in unnamed if uses[place] & chosen))
            if more == chosen: return chosen
            chosen = more
    left, layers = set(range(len(body))), []
    for _ in range(modules - 1):
        candidates = [place for place in sorted(left) if body[place][1] not in {None, "main"} and body[place][0] != "test"]
        choices = [chosen for place in candidates if named.get("main") not in (chosen := closed({place})) and chosen < left]
        if not choices: break
        chosen = set().union(*random.sample(choices, random.randint(1, len(choices))))
        if chosen == left: chosen = choices[0]
        layers.append(left - chosen)
        left = chosen
    if not layers: return None
    layers.append(left)
    files, below = {}, {}
    for number in reversed(range(len(layers))):
        file = f"part{number}" if number else "main"
        text = "".join(_exported(kind, text) if number else text for place, (kind, _, text) in enumerate(body) if place in layers[number])
        words = set(_WORD.findall(_TEXT.sub("", text)))
        wanted = {}
        for name, holder in below.items():
            if name in words: wanted.setdefault(holder, []).append(name)
        files[file + ".crk"] = imports + "".join(f"import {holder}.{{{', '.join(names)}}}\n" for holder, names in wanted.items()) + text
        below |= {body[place][1]: file for place in sorted(layers[number]) if body[place][1]}
    return files


def corpus():
    """The programs of this repository that stand in one file, each text once."""
    seen, found = set(), []
    for folder in ("tests", "examples", "benchmarks", "selfhost"):
        for path in sorted((ROOT / folder).rglob("*.crk")):
            try: source = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError): continue
            digest = hashlib.sha256(source.encode()).digest()
            if digest in seen or len(source) > 30_000 or not re.search(r"^(?:export |pub )?fn main\b", source, re.M): continue
            if re.search(r"^import [a-z]", source, re.M): continue  # it has modules already
            seen.add(digest)
            found.append(path)
    return found
