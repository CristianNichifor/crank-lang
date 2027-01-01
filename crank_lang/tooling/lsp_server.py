"""Language server over stdio: diagnostics, definition, hover, symbols, formatting.

Run: python3 crank lsp

Each edit rechecks the document and its open importers as entry modules with
the real ModuleLoader and Checker. An entry under edit also has a ModuleStore,
which checks only the modules that the edit can reach. When it knows the answer,
that is published, and the symbol index is made when the client is idle or
asks for something that needs it (lsp_store): from one part per module, of
which an edit renews one (lsp_index), or by the ordinary analysis where an
answer does not follow from the parts, such as the effects of a function or a
rename. A save has the ordinary analysis check the store. Open buffers overlay the files on disk, and
one process-local ParseCache reuses parse trees of modules whose text did not
change, so an edit re-parses only the edited module.

References and rename also check, as entries, the unopened .crk files under
the client's workspace folder (or the nearest crank.toml root) that spell
the name; those analyses are cached by text and never published.

Definition and hover come from the checker itself: a SymbolIndex is attached
as the checker's index sink and records, for every name the checker resolves,
the binding or function declaration it resolved to and its type. Nothing is
matched by spelling across the file except the top-level type fallback below.

Messages are read ahead by a thread. An edit that another edit or a save
already follows is not checked by itself, so only the newest text is. A request
between two edits is answered in its place, from the text it was sent for.

SemanticSession is not used here: it stores only successful lowered IR and
reports only the first diagnostic, while an editor needs every checker
diagnostic. Function hover and signature help request lowered effects lazily.

Positions are offsets into Python strings (code points) internally and are
converted at the protocol edge to the negotiated encoding: UTF-16 (the LSP
default) unless the client offers UTF-32 or UTF-8.
"""
from __future__ import annotations

from collections import deque
import gc
import json
import os
from pathlib import Path
import re
import sys
import threading
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.lockfile import bytes_digest, check_pinned
from crank_lang.frontend.modules import SOURCE_SUFFIX, ModuleLoader, builtin_module_name, named_collections, resolve_import
from crank_lang.frontend.target_files import file_target, other_files
from crank_lang.tooling.lsp_freshness import stale_entries, track_inputs
from crank_lang.tooling.lsp_store import MAX_STORES, Analyses, EditorParseCache, Later, NeedsWhole, Stores, Superseded

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SUGGESTION = re.compile(r"Did you mean '?([A-Za-z_][A-Za-z0-9_]*)'?\?")
_IMPORT_LIST = re.compile(r"^import\s+([\w.]+)\.\{([^}]*)\}", re.MULTILINE)
_QUALIFIED_IMPORT = re.compile(r'^\s*import\s+"([A-Za-z_]\w*):([A-Za-z_]\w*(?:/[A-Za-z_]\w*)*)"(?:\s+as\s+([A-Za-z_]\w*))?',
                               re.MULTILINE)
_CALLEE = re.compile(r"(?:\b([A-Za-z_]\w*)\s*\.\s*)?\b([A-Za-z_]\w*)$")
_NUMBERED = re.compile(r"(?<![A-Za-z0-9])m\d+__|@(?:template|constant|data)_\d+|__for_mut_\d+")
_RENAMED = re.compile(r"(?:m\d+__|@template_\d+_)(.*)")
_DECLARATION_KINDS = frozenset({"fn", "type", "enum", "context", "foreign_allocator", "trait"})
# LSP SymbolKind values.
_SYMBOL_KINDS = {"fn": 12, "type": 23, "enum": 10, "context": 23, "foreign_allocator": 13, "trait": 11}
_FIELD_KIND, _ENUM_MEMBER_KIND = 8, 22
# LSP CompletionItemKind values.
_COMPLETION_KINDS = {"fn": 3, "type": 22, "enum": 13, "context": 22, "foreign_allocator": 6, "trait": 8}
_VARIABLE_COMPLETION = 6
# Most project files references checks as entries when they are not open.
# Saved files that decide what a program may read, call and link.
_PROJECT_FILES = {"crank.toml", "crank.lock", "c-inputs.toml"}
_WORKSPACE_FILE_LIMIT = 512
_SEMANTIC_TOKEN_TYPES = ["function", "variable", "property", "type", "enum", "enumMember"]


def path_from_uri(uri):
    parsed = urlparse(uri)
    path = parsed.path
    if os.name == "nt":
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path = f"//{parsed.netloc}{path}"
        else:
            # Some editors percent-encode the colon of the drive letter.
            path = re.sub(r"^/([A-Za-z])%3[aA](?=/|$)", r"/\1:", path)
        path = url2pathname(path)
    else:
        path = unquote(path)
    return str(Path(path).resolve())


def uri_from_path(path):
    return Path(path).as_uri()


def short_name(name):
    """The source spelling of a possibly module-renamed name."""
    if "__" not in name and "@template_" not in name:
        return name
    match = _RENAMED.fullmatch(name)
    return match.group(1) if match else name


def _units(text, encoding):
    if encoding == "utf-32":
        return len(text)
    if encoding == "utf-8":
        return len(text.encode("utf-8"))
    return len(text) + sum(1 for c in text if ord(c) > 0xFFFF)


class LineIndex:
    """Map between code point offsets and LSP positions in one source text."""

    def __init__(self, source):
        self.source = source
        self.starts = [0]
        for found in re.finditer("\n", source):
            self.starts.append(found.end())

    def line_text(self, line):
        start = self.starts[line]
        end = self.starts[line + 1] - 1 if line + 1 < len(self.starts) else len(self.source)
        return self.source[start:end]

    def position(self, offset, encoding):
        offset = max(0, min(offset, len(self.source)))
        line = _bisect(self.starts, offset)
        prefix = self.source[self.starts[line]:offset]
        return {"line": line, "character": _units(prefix, encoding)}

    def position_of(self, line, column, encoding):
        """Position of a 0-based line and code point column."""
        if line >= len(self.starts):
            return {"line": line, "character": column}
        return {"line": line, "character": _units(self.line_text(line)[:column], encoding)}

    def offset(self, position, encoding):
        line = position["line"]
        if line >= len(self.starts):
            return len(self.source)
        text = self.line_text(line)
        wanted, used = position["character"], 0
        for index, c in enumerate(text):
            if used >= wanted:
                return self.starts[line] + index
            used += _units(c, encoding)
        return self.starts[line] + len(text)


def _bisect(starts, offset):
    low, high = 0, len(starts) - 1
    while low < high:
        middle = (low + high + 1) // 2
        if starts[middle] <= offset:
            low = middle
        else:
            high = middle - 1
    return low


def name_span(source, start, name, stop=None):
    """Span of name at or after start on the same line, before stop."""
    short = short_name(name)
    if stop is None:
        stop = len(source)
    # A resolved identifier usually starts exactly at its token. Only
    # search the rest of the line for declarations and generated names.
    end = start + len(short)
    if (short and "\n" not in short and start >= 0 and end <= stop and source.startswith(short, start)
            and not _is_word(source, start - 1) and (end == stop or not _is_word(source, end))):
        return start, end
    line_end = source.find("\n", start, stop)
    if line_end < 0:
        line_end = stop
    spellings = (short, short.rsplit("__", 1)[-1]) if "__" in short else (short,)
    for spelling in spellings:
        if not spelling:
            continue
        at = source.find(spelling, start, line_end)
        while at >= 0:
            end = at + len(spelling)
            if not _is_word(source, at - 1) and (end == stop or not _is_word(source, end)):
                return at, end
            at = source.find(spelling, at + 1, line_end)
    return None


def _is_word(source, index):
    return 0 <= index < len(source) and (source[index].isalnum() or source[index] == "_")


_IDENTIFIER_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _identifier_at(source, offset):
    """Span of the identifier that holds offset or ends at it, as a scan of all identifiers from the start finds it."""
    if not 0 <= offset <= len(source):
        return None
    low = offset
    while low > 0 and source[low - 1] in _IDENTIFIER_CHARS:
        low -= 1
    # Leading digits belong to no identifier. The first other character of
    # the run starts the one identifier in it.
    found = _IDENTIFIER.search(source, low)
    if found is None or found.start() > offset:
        return None
    return found.span()


class _UnchangedText:
    """Map old name spans before and after the part of a buffer that changed."""

    def __init__(self, old, current):
        self.old, self.current = old, current
        self.prefix = len(os.path.commonprefix((old, current)))
        suffix = len(os.path.commonprefix((old[self.prefix:][::-1], current[self.prefix:][::-1])))
        self.old_tail, self.current_tail = len(old) - suffix, len(current) - suffix

    def old_offset(self, offset):
        if offset < self.prefix:
            return offset
        if self.current_tail <= offset:
            return offset - self.current_tail + self.old_tail
        return None

    def name(self, start, end):
        if end > self.prefix:
            if start < self.old_tail:
                return None
            delta = self.current_tail - self.old_tail
            start, end = start + delta, end + delta
        if _is_word(self.current, start - 1) or _is_word(self.current, end):
            return None
        return start, end


def spell(ty):
    """A type as the source spells it, without module-renaming prefixes.

    The record behind a variant's named fields (Shape@Rect) shows as Shape.Rect.
    """
    text = str(ty)
    if "__" in text or "@template_" in text:
        text = re.sub(r"\bm\d+__|@template_\d+_", "", text)
    return re.sub(r"(?<=\w)@(?=\w)", ".", text) if "@" in text else text


def _parameter_label(param):
    prefix = "comptime " if param.attrs.get("comptime") else ""
    if param.attrs.get("dyn_trait"):
        mode = "mut" if param.attrs.get("dyn_mut") else "ref"
        return f"{param.value}: {mode} dyn {spell(param.attrs['dyn_trait'])}"
    mode = "mut " if param.attrs.get("mutable") else "ref " if param.attrs.get("readonly") else ""
    return f"{prefix}{param.value}: {mode}{spell(param.attrs.get('type'))}"


def _parameters_and_result(declaration):
    params = ", ".join(_parameter_label(p) for p in declaration.attrs.get("params", ()))
    result = declaration.attrs.get("return")
    if result is None or str(result) == "void":
        return f"({params})"
    label = spell(result)
    if declaration.attrs.get("mut_result"):
        label = label.replace("ref ", "mut ", 1)
    elif declaration.attrs.get("mut_return"):
        label = "mut " + label
    return f"({params}) -> {label}"


def signature(declaration):
    return f"fn {short_name(declaration.attrs.get('display_name', declaration.value))}{_parameters_and_result(declaration)}"


def _call_context(source, offset):
    """Return the callee end, argument list start and zero-based argument index."""
    from crank_lang.frontend.frontend import lex

    # Crank literals and comments end on their line. Lex only as far back as
    # needed, so a keystroke near the end of a large file stays inexpensive.
    depth = commas = 0
    end = offset
    while end > 0:
        start = source.rfind("\n", 0, end) + 1
        tokens, _ = lex(source[start:end])
        for token in reversed(tokens):
            if token.kind != "op":
                continue
            if token.text in (")", "]", "}"):
                depth += 1
            elif token.text in ("(", "[", "{"):
                if depth == 0:
                    if token.text != "(":
                        return None
                    name_end = start + token.start
                    while name_end and source[name_end - 1].isspace():
                        name_end -= 1
                    return name_end, start + token.end, commas
                depth -= 1
            elif token.text == "," and depth == 0:
                commas += 1
            elif token.text == ";" and depth == 0:
                return None
        end = start - 1
    return None


def _omitted_comptime(source, start, label, parameters):
    """Crank calls supply all leading comptime arguments or none (G1.1)."""
    leading = []
    for parameter in parameters:
        left, right = parameter["label"]
        if not label.startswith("comptime ", left):
            break
        leading.append(label[left:right])
    if not leading:
        return 0

    from crank_lang.frontend.frontend import lex

    runtime = len(parameters) - len(leading)
    count = depth = 0
    omitted = 0
    new_argument = True
    while start < len(source):
        end = source.find("\n", start)
        if end < 0:
            end = len(source)
        tokens, _ = lex(source[start:end])
        for token in tokens:
            if token.kind in {"space", "nl", "comment", "eof"}:
                continue
            if depth == 0:
                if token.text == ")":
                    return len(leading) if count == runtime else 0
                if token.text in ("}", "]", ";"):
                    return omitted
                if token.text == ",":
                    new_argument = True
                    continue
                if new_argument:
                    # Even before ')' some arguments cannot be comptime.
                    # An identifier alone may still name a type or a value.
                    if count < len(leading) and (
                            token.text in ("mut", "ref", "move") or
                            (leading[count].endswith(": Type") and token.kind in {"number", "string"})):
                        omitted = len(leading)
                    count += 1
                    new_argument = False
                    if count > runtime:
                        return 0
            if token.text in ("(", "[", "{"):
                depth += 1
            elif token.text in (")", "]", "}"):
                depth -= 1
        start = end + 1
    return omitted


def _outline(declaration):
    """A one-line summary of a type or enum declaration for hover."""
    name = short_name(declaration.attrs.get("display_name", declaration.value))
    if declaration.kind == "type":
        members = [f"{field.value}: {spell(field.attrs.get('type'))}" for field in declaration.children]
    elif declaration.kind == "enum":
        # An include keeps its place until the check copies the variants, which a fault can prevent.
        members = [f"include {spell(variant.attrs['type'])}" if variant.kind == "include"
                   else f"{variant.value} {{ {variant.attrs['named_fields']} }}" if "named_fields" in variant.attrs
                   else variant.value + ("" if str(variant.attrs.get("type", "void")) == "void"
                                         else f"({spell(variant.attrs.get('type'))})") for variant in declaration.children]
    else:
        return f"{declaration.kind} {name}"
    return f"{declaration.kind} {name} {{ {', '.join(members)} }}"


def _project_files(root):
    """The first _WORKSPACE_FILE_LIMIT .crk files under root in path order, pruning hidden directories."""
    import os
    files = []
    for folder, directories, names in os.walk(root):
        directories[:] = sorted(d for d in directories if not d.startswith("."))
        files.extend(Path(folder) / name for name in sorted(names) if name.endswith(SOURCE_SUFFIX))
        if len(files) >= _WORKSPACE_FILE_LIMIT:
            break
    return files[:_WORKSPACE_FILE_LIMIT]


def _brace_pairs(source):
    """(open, close) offsets of every matched brace pair, from the lexer so strings and comments do not count."""
    from crank_lang.frontend.frontend import lex
    try:
        tokens, _ = lex(source)
    except (Fault, RecursionError):
        return []
    stack, pairs = [], []
    for token in tokens:
        if token.text == "{":
            stack.append(token.start)
        elif token.text == "}" and stack:
            pairs.append((stack.pop(), token.start))
    return pairs


_GAP = r"(?>(?:\s|//[^\n]*)*)"
# From the end of one pattern of an arm over the further ones, as in ", E.B { x, y: _ }, E.C(x) {", to the brace of the body.
_ARM_BODY = re.compile(rf"(?:{_GAP},{_GAP}[\w.]+(?:\([^(){{}}]*\)\.\w+)?(?:{_GAP}(?:\([^(){{}}]*\)|\{{[^{{}}]*\}}))?)*{_GAP}\{{")


def _binding_scope_end(source, blocks, start, end):
    """Offset of the closing brace that ends the scope of the binding spelled at source[start:end].

    A loop variable (`for x in`) and a match-arm payload (`Variant(x) {`)
    and a match-arm field (`Variant { x } {`) belong to the block that
    follows them, behind the further patterns of the arm; any other binding to
    the innermost block around it, where the braces of a `let Type { x } =`
    pattern do not count. An unclosed scope runs to the end of source.
    """
    line_start = source.rfind("\n", 0, start) + 1
    header = source[line_start:start].split()
    payload = re.compile(r"\s*\)").match(source, end)
    body = payload and _ARM_BODY.match(source, payload.end())
    if body: return next((close for opening, close in blocks if opening == body.end() - 1), len(source))
    if header[-2:] == ["for", "mut"] or header[-1:] == ["for"]:
        following = [pair for pair in blocks if pair[0] > end]
        return min(following)[1] if following else len(source)
    around = [pair for pair in blocks if pair[0] < start < pair[1]]
    pattern = max(around, default=None)
    if pattern is not None:
        # A block that declares a local has a "=", and a field pattern has none.
        body = "=" not in source[pattern[0]:pattern[1]] and _ARM_BODY.match(source, pattern[1] + 1)
        if body: return next((close for opening, close in blocks if opening == body.end() - 1), len(source))
        after = source[pattern[1] + 1:pattern[1] + 64].lstrip(" \t")
        if after.startswith("=") and not after.startswith("=="): around.remove(pattern)
    return max(around)[1] if around else len(source)


def _collection_module(importer, collection, module_path):
    """The file `import "collection:module_path"` loads, or None for an unknown collection."""
    from crank_lang.frontend import modules
    roots = getattr(modules, "COLLECTION_ROOTS", None)
    if roots is not None and hasattr(modules, "named_collections"):
        try:
            if collection not in roots:
                roots = {**roots, **modules.named_collections(importer)}
        except ValueError:
            return None
    else:
        roots = {"base": modules.BUNDLED_CORE, "core": modules.BUNDLED_CORE}
    root = modules.bundled_root(collection, module_path) or roots.get(collection)
    if root is None: return None
    from crank_lang.frontend.target_files import file_target, select_file
    try: return select_file(Path(root).joinpath(*module_path.split("/")).with_suffix(SOURCE_SUFFIX), file_target(importer) or "native")
    except Fault: return None


class SymbolIndex:
    """Checker index sink: every resolved name with its declaration site and type."""

    stop = None  # says whether the analysis is not needed any more

    def __init__(self, sources):
        self.sources = sources
        self.occurrences = {}        # resolved path -> [(start, end, hover, target)]
        self.field_sites = set()     # declaration sites of record fields
        self.variant_sites = set()   # declaration sites of enum variants
        self.shorthand = set()       # spans of record fields written "name" for "name: name"
        self.closures = {}           # span of the fn of a closure literal -> its whole signature
        self.functions = {}          # concrete function declaration site -> checked name
        self.removable_mut = {}      # (file, mut offset) -> resolved parameter takes a scalar or slice
        self.incomplete_matches = {}  # (file, match offset) -> anchor, enum and uncovered variants
        self._resolved = {}
        self._after_colon = {}       # resolved path -> token offsets after a colon

    def _file(self, token):
        if token is None or not token.file:
            return None
        file = self._resolved.get(token.file)
        if file is None:
            # Source keys have already been resolved by discovery. Each
            # module has its own sink, so avoid walking the same directory
            # tree again for every declaration in an imported file.
            file = self._resolved[token.file] = (token.file if token.file in self.sources
                                                  else str(Path(token.file).resolve()))
        return file

    def declared(self, program): pass
    def bodies(self): pass

    def excess_mut(self, token, function, param):
        """A plain read must not consume an owner or hide an explicit ref."""
        from crank_lang.frontend.frontend import NUMBERS, is_token

        ty = param.attrs["type"]
        scalar = (ty.name in NUMBERS or ty.name == "bool") and not is_token(ty)
        slice_param = ty.name == "slice" and ty.elem is not None
        eligible = (not function.attrs.get("foreign") and not function.attrs.get("base_atomic")
                    and not param.attrs.get("readonly") and (scalar or slice_param))
        site = self._file(token), token.start
        # A source argument may be checked in more than one specialization.
        self.removable_mut[site] = eligible and self.removable_mut.get(site, True)

    def missing_arms(self, node, declaration, missing):
        """Keep checked patterns in declaration order. Inner matches can be synthetic."""
        from crank_lang.frontend.frontend import VOID
        if node.token.text != "match" or node.attrs.get("pattern_path"):
            return
        arms = node.attrs["arms"]
        anchor = arms[0].token.start if arms else None
        variants = [(v.value, v.attrs["type"] != VOID) for v in declaration.children if v.value in missing]
        self.incomplete_matches[self._file(node.token), node.token.start] = anchor, short_name(declaration.value), variants

    def missing_rest(self, node, first):
        """A match on text without its wildcard arm: E702."""
        self.incomplete_matches[self._file(node.token), node.token.start] = first.start, None, None

    def site(self, token, name):
        if self.stop is not None and self.stop(): raise Superseded
        file = self._file(token)
        source = self.sources.get(file) if file else None
        if source is None:
            return None
        span = name_span(source, token.start, name)
        return None if span is None else (file, span[0], span[1])

    def add(self, where, hover, target):
        if where is not None:
            self.occurrences.setdefault(where[0], []).append((where[1], where[2], hover, target))

    def closure(self, literal):
        """The whole signature of a literal, shown on its fn; its source may leave the types out."""
        where = self.site(literal.token, "fn")
        if where is None: return
        captures = ", ".join(f"{c.attrs['mode']} {c.value}" for c in literal.attrs["captures"])
        head = f"fn [{captures}]" if captures else "fn "
        self.closures.setdefault(where, head + _parameters_and_result(literal))

    def definition(self, token, name, ty):
        where = self.site(token, name)
        label = spell(ty)
        # The definition callback has only the token and the underlying ref type.
        if where and ty.name == "ref" and re.compile(r"\s*=\s*mut\b").match(self.sources[where[0]], where[2]):
            label = f"mut {spell(ty.elem)}"
        self.add(where, f"{short_name(name)}: {label}", where)

    _body_hovers = None
    _targets = None

    def _target(self, token, name):
        """Resolve a repeated declaration span once per captured module check."""
        cache = self._targets
        if cache is None or token is None or not token.file:
            return self.site(token, name)
        # Spans depend on the checked spelling as well as the token. Each
        # individual use still goes through site() for its own location.
        key = token.file, token.start, name
        target = cache.get(key)
        if target is None:
            target = self.site(token, name)
            if target is not None: cache[key] = target
        elif self.stop is not None and self.stop():
            raise Superseded
        return target

    def _declaration_hover(self, declaration, render):
        """Share signature and outline strings only during a module's body check."""
        cache = self._body_hovers
        if cache is None: return render(declaration)
        # A specialization can have the same source span but different
        # fields. Keep its actual node alive until the check finishes.
        key = id(declaration), render
        held = cache.get(key)
        if held is None:
            held = cache[key] = declaration, render(declaration)
        return held[1]

    def reference(self, token, name, declaration, ty):
        where = self.site(token, name)
        target = None if declaration is None else self._target(declaration.token, name)
        if declaration is not None and declaration.kind in {"type", "enum"}:
            hover = self._declaration_hover(declaration, _outline)
        elif declaration is not None and ty is None:
            hover = self._declaration_hover(declaration, signature)
        elif declaration is not None and declaration.attrs.get("writable_result") and ty.name == "ref":
            hover = f"{short_name(name)}: mut {spell(ty.elem)}"
        else:
            hover = f"{short_name(name)}: {spell(ty)}"
        self.add(where, hover, target)

    def annotation(self, token, name, declarations):
        """Type names written in the annotation after a binding name, resolved by the checker."""
        where = self.site(token, name) if declarations else None
        if where is None:
            return
        file, _, end = where
        source = self.sources[file]
        colon = end
        while colon < len(source) and source[colon] in " \t":
            colon += 1
        if not source.startswith(":", colon):
            return
        stop = colon + 1
        depth = 0
        while stop < len(source) and source[stop] != "\n":
            c = source[stop]
            if c in "([":
                depth += 1
            elif c in ")]":
                if depth == 0:
                    break
                depth -= 1
            elif c in ",={}" and depth == 0:
                break
            stop += 1
        for declaration in declarations:
            spelling = short_name(declaration.attrs.get("display_name", declaration.value))
            target = self._target(declaration.token, declaration.value)
            span = name_span(source, colon, spelling, stop)
            if span is not None and target is not None:
                self.add((file, span[0], span[1]), self._declaration_hover(declaration, _outline), target)

    def return_annotation(self, token, name, declarations):
        """Type names after "->" in a function header, resolved by the checker."""
        where = self.site(token, name) if declarations else None
        if where is None:
            return
        file, _, end = where
        source = self.sources[file]
        line_end = source.find("\n", end)
        line_end = len(source) if line_end < 0 else line_end
        arrow = source.find("->", end, line_end)
        if arrow < 0:
            return
        brace = source.find("{", arrow, line_end)
        stop = line_end if brace < 0 else brace
        for declaration in declarations:
            spelling = short_name(declaration.attrs.get("display_name", declaration.value))
            target = self._target(declaration.token, declaration.value)
            span = name_span(source, arrow, spelling, stop)
            if span is not None and target is not None:
                self.add((file, span[0], span[1]), self._declaration_hover(declaration, _outline), target)

    def _after_field_colon(self, file, source, start):
        """Does a field value follow an explicit colon, ignoring trivia?"""
        if file in self._after_colon:
            return start in self._after_colon[file]
        if start < 0 or start > len(source):
            return False
        before = start - 1
        while before >= 0 and source[before] in " \t\r\n":
            before -= 1
        if before < 0:
            return False
        # A comment cannot precede a real token on the same line. When
        # crossing a newline, check the last nonempty line for "//".
        if (source.find("\n", before, start) < 0 or
                source.find("//", source.rfind("\n", 0, before) + 1, before + 1) < 0):
            return source[before] == ":"
        # A previous line may end with a comment containing punctuation.
        # Let the lexer disambiguate and share the answer for this file.
        from crank_lang.frontend.frontend import lex
        code = [t for t in lex(source)[0] if t.kind not in {"space", "nl", "comment"}]
        self._after_colon[file] = {t.start for previous, t in zip(code, code[1:]) if previous.text == ":"}
        return start in self._after_colon[file]

    def initializer(self, token, name, field, ty, value):
        """A field name inside a record construction starting at token: "name:", or the value token itself in the shorthand."""
        file = self._file(token)
        source = self.sources.get(file) if file else None
        if source is None:
            return
        if value.text == name and not self._after_field_colon(file, source, value.start):
            where = (file, value.start, value.end)
            self.shorthand.add(where)
            self.add(where, f"{name}: {spell(ty)}", self._target(field.token, name))
            return
        start = self._initializer_label(source, token.start, value.start, name)
        if start is not None:
            where = (file, start, start + len(name))
            self.add(where, f"{name}: {spell(ty)}", self._target(field.token, name))

    @staticmethod
    def _adjacent_label(source, start, end, name):
        """Match a field name and colon immediately before a value or pattern binding."""
        if end > len(source): return None
        while end > start and source[end - 1].isspace(): end -= 1
        if end <= start or source[end - 1] != ":": return None
        end -= 1
        while end > start and source[end - 1].isspace(): end -= 1
        label = end - len(name)
        if (label >= start and source.startswith(name, label)
                and (label == start or not _is_word(source, label - 1))):
            return label
        return None

    @staticmethod
    def _initializer_label(source, start, end, name):
        """Locate the label before its value, excluding trivia and nested records."""
        if end <= start: return None
        # A same-line label immediately before a real value token cannot
        # be in a comment. A value's token may also be an operator inside
        # its expression, so keep the full search for non-adjacent labels.
        label = SymbolIndex._adjacent_label(source, start, end, name)
        if label is not None and source.find("\n", label, end) < 0:
            return label
        found = re.compile(r"\b" + re.escape(name) + r"\s*:(?!:)").search(source, start, end)
        # An earlier lookalike leaves the real field still to come. A
        # comment can also separate the real name from its colon, leaving
        # the first match in a *later* comment. Keep plain fields cheap.
        if found is not None and source.find(name, found.end(), end) < 0:
            line = source.rfind("\n", start, found.start()) + 1
            if source.find("//", max(start, line), found.start()) < 0:
                return found.start()
        from crank_lang.frontend.frontend import lex
        depth, previous = 0, None
        for part in lex(source[start:end])[0]:
            if part.kind in ("space", "nl", "comment"): continue
            if part.text == "{": depth += 1
            elif part.text == "}": depth -= 1
            elif depth == 1 and part.text == ":" and previous is not None and previous.text == name:
                return start + previous.start
            previous = part
        return None

    def pattern_field(self, token, name, field, ty):
        """A field name of a field pattern: "name: binding", or the binding itself in the shorthand."""
        file = self._file(token)
        source = self.sources.get(file) if file else None
        if source is None:
            return
        start = self._adjacent_label(source, max(token.start - 4096, 0), token.start, name)
        if start is None: start = token.start
        self.add((file, start, start + len(name)), f"{name}: {spell(ty)}", self._target(field.token, name))

    def at(self, file, offset):
        best = None
        for start, end, hover, target in self.occurrences.get(file, ()):
            if start <= offset <= end and (best is None or end - start < best[1] - best[0]):
                best = (start, end, hover, target)
        return best

    def uses(self, declaring_file=None):
        """(file, occurrences). An index may skip files with no sites targeting declaring_file."""
        return self.occurrences.items()

    def listed(self, file):
        """The occurrences in a file, in the order of the check."""
        return self.occurrences.get(file, ())

    def closure_at(self, file, offset):
        return next(((start, end, text, None) for (held, start, end), text in self.closures.items() if held == file and start <= offset <= end), None)


def _rename_edits(spans, shorthand, target_is_field, new_name, old_name):
    """span -> (replacement, offset of the new name in it).

    A shorthand field names the field and the variable at once, so renaming one
    of them writes both: "name" becomes "name: new" or "new: name".
    """
    expanded = (f"{new_name}: {old_name}", 0) if target_is_field else (f"{old_name}: {new_name}", len(old_name) + 2)
    return {span: expanded if span in shorthand else (new_name, 0) for span in spans}


def _same_resolution(before, index, edits, target, new_length):
    """True when, after the edits, exactly those resolve to the renamed site and every other name to its old one.

    The second part matters for a shorthand field pattern: its field name is also
    a binding, so a use of the old name could fall through to an outer variable.
    """
    shifted = {}
    for (file, start, end), (text, _) in edits.items():
        shifted.setdefault(file, []).append((start, len(text) - (end - start)))

    def moved(file, offset):
        return offset + sum(delta for start, delta in shifted.get(file, ()) if start < offset)

    expected = {(file, moved(file, start) + at, moved(file, start) + at + new_length) for (file, start, _), (_, at) in edits.items()}
    new_target = (target[0], moved(target[0], target[1]), moved(target[0], target[1]) + new_length)
    resolved = {(file, start, end) for file, items in index.occurrences.items()
                for start, end, _, site in items if site == new_target}
    at_spans = {(file, start, end) for file, items in index.occurrences.items()
                for start, end, _, _ in items if (file, start, end) in expected}
    if resolved != expected or at_spans != expected: return False

    def others(items_by_file, place):
        return {(*place(file, start, end, site == target), site and place(*site)) for file, items in items_by_file.items()
                for start, end, _, site in items}

    def shift(file, start, end, renamed=True):
        """Where a use or a site lies after the edits; the name an expanded shorthand keeps is not renamed."""
        text, at = edits.get((file, start, end), ("", 0))
        length = new_length if text or (file, start, end) == target else end - start
        if len(text) > new_length:
            if renamed: start_at = at
            else: start_at, length = (0 if at else new_length + 2), end - start
        else: start_at = 0
        begin = moved(file, start) + start_at
        return file, begin, begin + length
    kept = {use for use in others(before.occurrences, shift) if use[:3] not in expected}
    return kept == {use for use in others(index.occurrences, lambda file, start, end, _=True: (file, start, end)) if use[:3] not in expected}


# These need the text of a document at most, or check it themselves.
_WITHOUT_A_CHECK = frozenset({"textDocument/didChange", "textDocument/didSave", "textDocument/formatting",
                              "textDocument/foldingRange"})
_CHANGES = frozenset({"textDocument/didOpen", "textDocument/didChange", "textDocument/didClose",
                      "workspace/didChangeWatchedFiles", "shutdown", "exit"})
_REQUEST_CANCELLED = -32800
_COLLECT_AFTER = 4  # checks and analyses that a busy session may do without a collection
_REST = 0.3         # seconds without a message
_COLLECT_LATEST = 16  # hard bound within a request or a navigation pair
_NAVIGATION_PEER = {"textDocument/definition": "textDocument/references",
                    "textDocument/references": "textDocument/definition"}


class OverlayLoader(ModuleLoader):
    # Watcher-free freshness needs the bytes actually read, even for
    # local selective imports or a source that fails decoding.
    _digest_all_sources = True

    def __init__(self, overlay, parse_cache, *, item_docs=False, digests=None, stop=None):
        super().__init__(parse_cache=parse_cache, item_docs=item_docs)
        self.overlay, self.digests, self.stop = overlay, digests, stop

    def source_exists(self, path):
        return str(path) in self.overlay or super().source_exists(path)

    def open_inputs(self):
        """Discovery inputs for reusing a checked importer when a dependency opens."""
        if not self.imports or self.target_files or self.c_inputs or self.item_docs is not None:
            return None
        # Discovery already checked pins against the original bytes. Plain
        # files without a digest had no line endings translated on read.
        digests = tuple((path, self.byte_digests.get(path) or bytes_digest(text.encode("utf-8")))
                        for path, text in self.sources.items())
        edges = tuple((source, spelling, target) for source, spelling, target, _ in self.imports)
        return self.target, edges, digests, self.collection_table(), self.permissions, self.lock_sha256, self.transitive

    def read_source(self, path):
        if self.stop is not None and self.stop(): raise Superseded
        text = self.overlay.get(str(path))
        if text is None:
            try:
                return super().read_source(path)
            except UnicodeDecodeError as error:
                from crank_lang.frontend.frontend import Parser
                at = next((token for _, _, target, token in reversed(self.imports)
                           if target == path), None)
                if at is None: at = Parser("", file=str(self._entry or path)).t
                encoding = error.encoding.upper()
                raise Fault("E001", f"Cannot decode {path.name} as {encoding}", at) from None
        if self.digests is not None:
            self.byte_digests[str(path)] = self.digests[str(path)]
            return text
        # A pinned import must match the bytes we analyse. Without this
        # digest the lock checker falls back to the saved file on disk.
        self.byte_digests[str(path)] = bytes_digest(text.encode("utf-8"))
        return text


class Analysis:
    def __init__(self, sources, program, index, grouped, *, checker=None, ir=None, doc_issues=(),
                 refused=None, collections=(), resolution=None, pin_inputs=None, open_inputs=None, transitive=False,
                 digests=None):
        self.sources = sources        # resolved path -> analysed text
        self.digests = digests        # original source bytes hashed during discovery, as on Later
        self.program = program        # resolved module tree, or None after a fault
        self.index = index            # SymbolIndex
        self.grouped = grouped        # resolved path -> [checker diagnostics]
        self.doc_issues = doc_issues  # checked-documentation diagnostics for the entry
        self.collections = collections  # resolved collection roots observed by discovery
        self.transitive = transitive
        self.resolution = resolution    # target and import choices for workspace scan reuse
        self.open_inputs = open_inputs
        self.pin_inputs = pin_inputs    # inputs for checking pins against current bytes

        self._line_indexes = {}       # built on demand for this analysis's source texts
        self._last_lookup = None
        self._checker, self._ir = checker, ir
        self._refused = refused       # told of a fault that only lowering finds, if this was not lowered to look for one
        self._bounds = None
        self._effects = None if checker is not None or ir is not None else {}

    @property
    def loaded(self):
        """Whether the modules could be put together."""
        return self.program is not None

    def declarations(self):
        """The top-level declarations of all modules. Their bodies may be missing."""
        return self.program.children

    def _lowered(self):
        if self._checker is not None:
            from crank_lang.ir.ir import lower
            checker, self._checker = self._checker, None
            try:
                self._ir = lower(checker)
            except Fault as fault:
                if self._refused is not None: self._refused(self, fault)
                return None
            except RecursionError:
                return None
            finally:
                self._refused = None
        return self._ir

    def retained_check(self, path, line, column):
        if self._bounds is None:
            self._bounds = {}
            ir = self._lowered()
            if ir is not None:
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.tooling.bounds_report import _sites
                try:
                    self._bounds, _, _ = _sites(CBackend(ir))
                except (Fault, RecursionError):
                    pass
        return self._bounds.get((path, line, column))

    def effect_documentation(self, site):
        name = self.index.functions.get(site)
        if name is None:
            return None
        if self._effects is None:
            from crank_lang.semantics.function_effects import compute_function_effects
            ir = self._lowered()
            try:
                self._effects = compute_function_effects(ir, origins=False) if ir is not None else {}
            except (Fault, RecursionError):
                self._effects = {}  # The ordinary signature is still available.
        summary = self._effects.get(name)
        if summary is None:
            return None
        from crank_lang.semantics.function_effects import effect_names
        names = ", ".join(effect_names(summary)) or "none tracked"
        return f"Inferred effects: {names}"

    def occurrence(self, path, offset):
        # Definition and references often arrive together. Keep only the
        # last cursor lookup, scoped to this analysis and its fixed index.
        last = self._last_lookup
        if last is None or last[0] != path or last[1] != offset:
            last = self._last_lookup = path, offset, self.index.at(path, offset)
        return last[2]

    def line_index(self, path):
        lines = self._line_indexes.get(path)
        if lines is None and path in self.sources:
            lines = self._line_indexes[path] = LineIndex(self.sources[path])
        return lines


class Server:
    def __init__(self, output, *, stores=MAX_STORES):
        self.output = output
        self.documents = {}          # resolved path -> buffer text
        self.entry_inputs = {}  # disk and overlay inputs of each published entry
        self.saved_entries = set()  # repeat save-level checks until this buffer changes or closes
        self.transitive_entries = {}  # open entries that consult dependency manifests
        self.parse_cache = EditorParseCache()
        self.published = {}          # entry path -> diagnostics by target path
        self.analyses = Analyses()   # entry path -> Analysis
        self.last_good = Analyses()  # entry path -> last Analysis that parsed
        self.stores = Stores(stores, parse_cache=self.parse_cache)
        self.initial_store = True    # allow checked project entries to open before the first edit
        # One repeatedly affected unopened importer, separate from edited entries.
        from crank_lang.tooling.lsp_index import ReferenceStore
        self.reference_stores = Stores(min(1, stores), ReferenceStore, parse_cache=self.parse_cache)
        self.navigated_import = None  # most recent cross-document references request
        self.superseded = None       # says whether the analysis under way is not needed any more
        self.uncollected = 0         # checks and analyses since the last full collection
        self.young_at = 0            # last generation-zero pass, in checks since that same collection
        self.deferred_young = False  # one same-document follow-up before the first young pass
        self.navigation_peer = None  # after an edit, at most one lookup of each kind
        self.reopen_due = False  # collect after one resident import open and its first navigation pair
        self.collection_due = False  # one queued lookup may answer first if it needs no further analysis
        self.encoding = "utf-16"
        self.check_item_docs = False
        self.related_information = False
        self.syntax_diagnostics = False  # opt-in, separate from published project diagnostics
        self.open_followup = lambda uri: None
        self.shutdown_requested = False
        self.workspace_roots = []    # resolved folders the client opened, from initialize
        self.scanned = {}            # path of an unopened workspace file -> Analysis of it as an entry
        self.unchecked = {}          # edited paths whose check waits for the edit or the save that follows
        self.last_edited = None
        self.before_edit = None      # scheduling hint only, no previous buffer retained
        self.edit_waiting = lambda: False  # whether the client has sent another edit or save already

    def send(self, message):
        data = json.dumps(message, separators=(",", ":")).encode("utf-8")
        self.output.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        self.output.flush()

    def analyse(self, path, *, remember=True, check_ownership=False, opening=False):
        analysis = self._analyse(path, self.documents, remember=remember, check_ownership=check_ownership, opening=opening)
        if remember:
            self.analyses[path] = analysis
            self._remember_graph(path, analysis.transitive, analysis.collections)
            if analysis.loaded:
                self.last_good[path] = analysis
        return analysis

    def collect(self):
        self.collection_due, self.uncollected, self.young_at, self.navigation_peer = False, 0, 0, None
        self.deferred_young = False
        self.reopen_due = False
        self.before_edit = None
        gc.collect()

    def count_garbage(self):
        """A session collects between its messages (run), but one that analyses a whole workspace may not wait for that."""
        if self.collection_due or (self.uncollected >= _COLLECT_LATEST and not gc.isenabled()):
            self.collect()
        self.uncollected += 1

    def _finish(self, later):
        """The Analysis of the texts that a store checked.

        The store looked for what only lowering finds, so that waits until a hover needs the lowered program. A saved text
        is lowered here all the same if [permissions] limits it: what the store said about them is then checked again."""
        def refused(analysis, fault):
            analysis.grouped = self._by_file(later.path, fault.diagnostics)
            self._put_right(later, analysis)
        analysis = self._analyse(later.path, later.texts, digests=later.digests, stop=self.superseded, check_ownership=later.ownership,
                                 refused=None if later.audit or any(later.grouped.values()) else refused)
        self._put_right(later, analysis)
        return analysis

    def _put_right(self, later, analysis):
        """Publish what an analysis found if the store said something else about the state that still holds."""
        if analysis.grouped != later.grouped and self.analyses.unfinished(later.path) is later:
            # The store was wrong. That is a fault of the compiler, and must not hide one of the program.
            targets = {}
            self._remember_diagnostics(later.path, analysis, targets)
            self._publish_targets(targets)

    @staticmethod
    def _by_file(path, found):
        grouped = {path: []}
        for diagnostic in found:
            grouped.setdefault(str(Path(diagnostic.token.file).resolve()) if diagnostic.token.file else path, []).append(diagnostic)
        return grouped

    def _same_open_importer(self, path, texts, digests, stop):
        """Rediscover a checked graph without copying and rewriting every function body."""
        previous = self.analyses.unfinished(path)
        if not isinstance(previous, Analysis) or previous.open_inputs is None:
            return None
        # A normalized overlay can match the decoded disk text but not
        # its bytes. Skip speculative discovery on either known mismatch.
        for file, digest in previous.open_inputs[2]:
            if file not in texts: continue
            if texts[file] != previous.sources[file]: return None
            current = digests[file] if digests is not None else bytes_digest(texts[file].encode("utf-8"))
            if current != digest: return None
        from crank_lang.tooling.lsp_store import DiscoveryCache
        loader = OverlayLoader(texts, DiscoveryCache(self.parse_cache, previous.sources), digests=digests, stop=stop)
        try:
            loader.discover(path)
        except (Fault, OSError, RecursionError, ValueError):
            return None
        # Compare decoded text as well as bytes: a disk read can normalize
        # CRLF while a newly opened buffer preserves those same bytes.
        return previous if previous.sources == loader.sources and previous.open_inputs == loader.open_inputs() else None

    def _analyse(self, path, texts, *, remember=True, check_ownership=False, digests=None, stop=None, refused=None,
                 scan_workspace=False, opening=False, required_source=None, scan_sources=None):
        """refused: called if a later lowering finds a fault of the permissions. Without it they are checked here."""
        self.count_garbage()
        reuse = opening and remember and not check_ownership and self.stores.limit and not self.check_item_docs
        if reuse:
            previous = self._same_open_importer(path, texts, digests, stop)
            if previous is not None: return previous
        # A dependency of the open entry may spell the queried name but
        # import an entirely different declaration. Rediscover its actual
        # graph with the same header copies used for opening importers.
        # Only a negative answer is useful. A real importer or a target
        # family must always reach the checker with complete bodies.
        preview = None
        if scan_workspace and required_source is not None and scan_sources is not None:
            from crank_lang.tooling.lsp_store import DiscoveryCache
            loader = OverlayLoader(texts, DiscoveryCache(self.parse_cache, scan_sources), digests=digests, stop=stop)
            try:
                candidate = loader.discover(path)
                resolved = {str(Path(p).resolve()): source for p, source in loader.sources.items()}
                if required_source not in resolved and not loader.target_files:
                    preview = candidate, resolved
            except (Fault, OSError, RecursionError, ValueError):
                pass
        if preview is None:
            loader = OverlayLoader(texts, self.parse_cache, item_docs=remember and self.check_item_docs, digests=digests, stop=stop)
        sources = {}
        index = SymbolIndex(sources)
        index.stop = stop
        program, found = None, []
        checker = ir = open_inputs = None
        discovery_only = False
        try:
            if preview is None:
                program = loader.discover(path)
                if reuse: open_inputs = loader.open_inputs()
                sources.update({str(Path(p).resolve()): text for p, text in loader.sources.items()})
            else:
                program, resolved = preview
                sources.update(resolved)
            # A spelling match alone does not make this file an importer.
            # Discovery has read the transitive sources. Keep the ordinary
            # path for target families, which add sibling sources below.
            discovery_only = (scan_workspace and required_source is not None
                              and required_source not in sources and not loader.target_files)
            if not discovery_only:
                # Each analysis owns a fresh parse or a private copy from the
                # cache. Refactorings read the original bodies, and the checker
                # rewrites its own bodies. Both only read the source positions.
                checker, found = loader.check(program, index_sink=index, _share_source_tokens=True)
                if (check_ownership or loader.permissions is not None and refused is None) and not found:
                    from crank_lang.ir.ir import lower
                    ir = lower(checker)  # Ownership and permissions run on the lowered program.
        except Fault as fault:
            found = fault.diagnostics
        except RecursionError:
            if check_ownership:
                program = None  # Decline edits when the check could not finish.
            checker = None
            found = []
        if program is None:  # Discovery may have failed after reading some sources.
            sources.update({str(Path(p).resolve()): text for p, text in loader.sources.items()})
        for files in loader.target_files.values():  # E299 can stand in a file for another target
            sources.update({str(Path(p).resolve()): text for p, text in files.items()})
        if program is not None and not discovery_only:
            self._index_declarations(program, index)
            self._index_imports(program, index)
        doc_issues = ()
        if checker is not None and not found and loader.item_docs is not None:
            from crank_lang.tooling.item_docs import overlay_diagnostics
            doc_issues = overlay_diagnostics(path, sources[path], loader, program, checker)
        if found or checker is None:
            checker = ir = open_inputs = None
        elif not remember:
            # Checked edits can compare their lowered calls before discarding
            # the overlay. Workspace scans still retain no lowering state.
            checker = open_inputs = None
            if not check_ownership:
                ir = None
        index.stop = None
        resolution = pin_inputs = None
        collections = loader.collection_table()
        if scan_workspace and program is not None:
            imports = tuple(dict.fromkeys((importer, spelling, target)
                                          for importer, spelling, target, _ in loader.imports))
            siblings = tuple((path, tuple(file.resolve() for file in others))
                             for path, others in loader.target_files.items())
            resolution = loader.target, imports, siblings
            if collections:
                tokens = {target: at for _, _, target, at in reversed(loader.imports)}
                interfaces = {file: (source, tokens.get(loader.real(selected), program.token))
                              for selected, others in loader.target_files.items()
                              for file, source in others.items()}
                pin_inputs = tuple(loader.imports), interfaces
        if discovery_only:
            # Keep the resolution proof, without retaining an unchecked tree.
            program = None
        return Analysis(sources, program, index, self._by_file(path, found), checker=checker if ir is None else None,
                        ir=ir, doc_issues=doc_issues, refused=refused if loader.permissions is not None else None,
                        collections=collections, resolution=resolution, pin_inputs=pin_inputs, open_inputs=open_inputs,
                        transitive=loader.transitive, digests=loader.byte_digests if remember else None)

    @staticmethod
    def _index_declarations(program, index):
        """Top-level declaration names point at themselves, so they hover and find references."""
        for node in program.children:
            if node.kind not in _DECLARATION_KINDS or not node.value:
                continue
            site = index.site(node.token, node.value)
            if site is not None:
                hover = signature(node) if node.kind == "fn" else _outline(node)
                index.add(site, hover, site)
                if (node.kind == "fn" and not node.attrs.get("foreign")
                        and not any(param.attrs.get("comptime") for param in node.attrs["params"])):
                    index.functions[site] = node.value
            if node.kind == "enum" and site is not None:
                for variant in node.children:
                    variant_site = index.site(variant.token, variant.value) if variant.value else None
                    if variant_site is not None:
                        index.variant_sites.add(variant_site)
                        fields = f" {{ {variant.attrs['named_fields']} }}" if "named_fields" in variant.attrs else ""
                        index.add(variant_site, f"{short_name(node.value)}.{variant.value}{fields}", variant_site)
            if node.kind == "type" and (site is not None or node.attrs.get("variant_record")):
                for field in node.children:
                    field_site = index.site(field.token, field.value) if field.value else None
                    if field_site is not None:
                        index.field_sites.add(field_site)
                        index.add(field_site, f"{field.value}: {spell(field.attrs.get('type'))}", field_site)

    @staticmethod
    def _index_imports(program, index):
        # Qualified imports need no second pass over declarations. Only
        # materialize the lookup at the first selected import in this graph.
        named = None

        def lookup(sink):
            nonlocal named
            if named is None:
                named = Server._importable(program.children, sink)
            return named

        # Many files can select the same declaration. Its site and hover
        # belong to this one program, so nothing outlives the analysis.
        selected = {}
        for file in index.sources:
            Server._index_import_lists(file, lookup, index, selected)

    @staticmethod
    def _importable(nodes, index):
        """The spelling of a declaration -> (file, declaration), in the order of the program."""
        declarations = {}
        for node in nodes:
            if node.kind in _DECLARATION_KINDS and node.value and node.token.file:
                file = index._file(node.token)
                declarations.setdefault(short_name(node.attrs.get("display_name", node.value)), []).append((file, node))
        return declarations

    @staticmethod
    def _index_import_lists(file, lookup, index, selected=None):
        """Names in the import lists of a file refer to the declaration in the imported module's file.

        selected: (module, name) -> (hover, site) or None, shared by the files of one program."""
        source = index.sources[file]
        # Every import list spells ".{". Most files have none, and need no
        # anchored scan of all their lines to say so.
        if ".{" not in source: return
        if selected is None: selected = {}
        # Many modules can declare one spelling. The path of a declaring file
        # is taken apart once for the names of this file, and dropped with it.
        stems = {}

        def stem(declared):
            found = stems.get(declared)
            if found is None:
                found = stems[declared] = Path(declared).as_posix().rpartition(".")[0]
            return found

        for listed in _IMPORT_LIST.finditer(source):
            declarations = lookup(index)
            module_file = "/" + listed.group(1).replace(".", "/")
            for name in _IDENTIFIER.finditer(listed.group(2)):
                key = module_file, name.group()
                if key in selected:
                    # index.site() would have asked this for a new name.
                    if index.stop is not None and index.stop(): raise Superseded
                else:
                    node = next((node for declared, node in declarations.get(name.group(), ())
                                 if stem(declared).endswith(module_file)), None)
                    site = None if node is None else index.site(node.token, node.value)
                    selected[key] = None if site is None else (
                        signature(node) if node.kind == "fn" else _outline(node), site)
                found = selected[key]
                if found is None:
                    continue
                hover, site = found
                start = listed.start(2) + name.start()
                index.add((file, start, start + len(name.group())), hover, site)

    def analysis(self, path):
        return self.analyses.get(path) or self.analyse(path)

    def lines_of(self, analysis, path):
        lines = analysis.line_index(path)
        return LineIndex(self.text_of(path)) if lines is None else lines

    def _diagnostic(self, lines, diagnostic, analysis=None):
        token = diagnostic.token
        line, column = max(token.line - 1, 0), max(token.col - 1, 0)
        width = max(len(token.text), 1)
        message = diagnostic.message + (f"\nhelp: {diagnostic.hint}" if diagnostic.hint else "")
        item = {"range": {"start": lines.position_of(line, column, self.encoding),
                          "end": lines.position_of(line, column + width, self.encoding)},
                "severity": 1, "code": diagnostic.code, "source": "crank", "message": message}
        for note, site in diagnostic.notes:
            file = str(Path(site.file).resolve()) if site.file else None
            if self.related_information and analysis and file in analysis.sources:
                location = self._location(analysis, file, site.start, site.end)
                item.setdefault("relatedInformation", []).append({"location": location, "message": note})
            else:
                item["message"] += f"\n{site.file}:{site.line}:{site.col} {note}"
        suggestion = _SUGGESTION.search(diagnostic.hint or "")
        if suggestion and diagnostic.code != "E107":
            item["data"] = {"replacement": short_name(suggestion.group(1))}
        return item

    def _doc_diagnostic(self, lines, issue):
        start = lines.starts[issue["line"] - 1] + issue["column"] - 1
        item = {"range": self._range(lines, start, start + issue["length"]),
                "severity": 1, "code": issue["code"], "source": "crank", "message": issue["message"]}
        if issue.get("hint"):
            item["message"] += f"\nhelp: {issue['hint']}"
        if "replacement" in issue:
            item["data"] = {"replacement": issue["replacement"]}
        return item

    def _opening_importer(self, path):
        """Borrow a resident project's checked dependencies, including after a close."""
        # Leave every active store in place. SiblingStore re-reads current
        # inputs and validates permissions, pins and module slots before use.
        if len(self.stores.held) >= self.stores.limit or path in self.stores.held:
            return None
        from crank_lang.tooling.lsp_index import OpeningStore
        file = Path(path)
        for store, _ in reversed(self.stores.held.values()):
            if (isinstance(store, OpeningStore) and store.modules_checked and file.parent == store.entry.parent
                    and file in store.modules and store.modules[file].reach
                    and store.sources.get(file) == self.documents[path]):
                return store
        return None

    @track_inputs
    def _update_diagnostics(self, path, targets, *, saved=False, can_start_store=None, opening=False, first_factory=None):
        # The documentation of items is checked with the symbols of the full analysis.
        checked = None
        if not self.check_item_docs:
            # A later project may borrow an open project's bundled checks.
            # Never evict an active entry to speculate on another opening.
            initial = False
            if (opening and self.initial_store and len(self.stores.held) < self.stores.limit
                    and path not in self.stores.held and Path(path).name == "main.crk"
                    and any(m[1] == "core" for m in _QUALIFIED_IMPORT.finditer(self.documents[path]))
                    and Path(path).with_name("crank.toml").is_file()):
                from crank_lang.tooling.lsp_index import OpeningStore
                if self.stores.refresh == 1 and len(self.documents) == 1:
                    initial, first_factory = True, OpeningStore
                    if self.syntax_diagnostics:
                        self.parse_cache.offer_opening(path)
                else:
                    from functools import partial
                    project = next((store for store, _ in reversed(self.stores.held.values())
                                    if isinstance(store, OpeningStore) and store.modules_checked
                                    and Path(path) not in store.modules), None)
                    if project is not None:
                        initial, first_factory = True, partial(OpeningStore, bundled_donor=project)
            importer = self._opening_importer(path) if opening and self.initial_store else None
            if importer is not None:
                # Promote the file to entry zero. Its own tests and permissions
                # are checked again, and the store validates each dependency.
                from functools import partial
                from crank_lang.tooling.lsp_index import FirstEditStore
                first_factory = partial(FirstEditStore, sibling=importer)
                initial = True
            make = initial or (can_start_store is not None and path not in self.stores.held and can_start_store())
            checked = self.stores.check(path, self.documents, make, saved, first_factory=first_factory)
            if initial and (checked is None or checked[0].diagnostics):
                # Answer faults from the ordinary analysis and avoid retrying
                # a refused graph when the next dependency opens.
                discarded = self.stores.held.pop(path, None)
                if discarded is not None:
                    self.parse_cache.take_unchecked(discarded[0])
                checked = None
        if checked is not None:
            self.count_garbage()
            later = self.analyses[path] = Later(path, *checked, self._finish, saved)
            store = later.store
            table = store.source_collections() if store.transitive else ()
            self._remember_graph(path, store.transitive, table)
            if importer is not None and later.store.index is None:
                from weakref import ref
                later.store.opening_importer = ref(importer)
            later.checks = self.count_garbage
            later.stop = lambda: self.superseded is not None and self.superseded()
            if later.loaded: self.last_good[path] = later
            self._remember_diagnostics(path, Analysis(later.sources, None, None, later.grouped), targets)
            return
        if opening:
            analysis = self.analyse(path, opening=True)
        else:
            analysis = self.analyse(path, check_ownership=True) if saved else self.analyse(path)
        self._remember_diagnostics(path, analysis, targets)

    def _preview_open(self, path, document):
        """Report only the current buffer's syntax. Never replace an entry's diagnostics."""
        diagnostics = []
        try:
            self.parse_cache.preflight(Path(path), document["text"])
        except Fault as fault:
            lines = LineIndex(document["text"])
            diagnostics = [self._diagnostic(lines, d) for d in fault.diagnostics]
        except RecursionError:
            # Leave unusually deep inputs to the ordinary check. An empty
            # preview would incorrectly claim the parse succeeded.
            return
        self.send({"jsonrpc": "2.0", "method": "crank/syntaxDiagnostics",
                   "params": {"uri": document["uri"], "version": document.get("version"),
                              "diagnostics": diagnostics}})

    def _parses(self, path):
        """Whether the buffer of path has no fault that its own text shows. The tree stays in the cache for the analysis."""
        if path not in self.documents: return True
        try: self.parse_cache.preflight(Path(path), self.documents[path])
        except (Fault, RecursionError): return False
        return True

    def _remember_diagnostics(self, path, analysis, targets):
        grouped = {target: [self._diagnostic(self.lines_of(analysis, target), d, analysis) for d in items]
                   for target, items in analysis.grouped.items()}
        if analysis.doc_issues:
            lines = self.lines_of(analysis, path)
            grouped[path].extend(self._doc_diagnostic(lines, issue) for issue in analysis.doc_issues)
        targets.update(dict.fromkeys(grouped))
        targets.update(dict.fromkeys(self.published.get(path, ())))
        self.published[path] = grouped

    def _publish_targets(self, targets):
        # LSP replaces all diagnostics for a URI. Combine open entries only
        # after refreshing every importer, including ones that dropped a file.
        for target in targets:
            items = [item for grouped in self.published.values() for item in grouped.get(target, ())]
            if len(items) > 1:
                items = list({json.dumps(item, sort_keys=True): item for item in items}.values())
            self.send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
                       "params": {"uri": uri_from_path(target), "diagnostics": items}})

    def text_of(self, path):
        text = self.documents.get(path)
        return Path(path).read_text() if text is None else text

    def _location(self, analysis, file, start, end):
        return self._site(uri_from_path(file), self.lines_of(analysis, file), start, end)

    def _site(self, uri, lines, start, end):
        return {"uri": uri, "range": {"start": lines.position(start, self.encoding),
                                      "end": lines.position(end, self.encoding)}}

    def _occurrence(self, params, path=None):
        if path is None: path = path_from_uri(params["textDocument"]["uri"])
        analysis = self.analysis(path)
        offset = self.lines_of(analysis, path).offset(params["position"], self.encoding)
        return path, analysis, offset, analysis.occurrence(path, offset)

    def _before_the_fault(self, path, offset):
        """Find a previously resolved name that is still at this position."""
        good = self.last_good.get(path)
        if good is None or path not in good.sources: return None
        unchanged = _UnchangedText(good.sources[path], self.text_of(path))
        place = unchanged.old_offset(offset)
        found = None if place is None else good.index.at(path, place)
        if found is None or unchanged.name(*found[:2]) is None: return None
        return good, found, unchanged

    def definition(self, params):
        path = path_from_uri(params["textDocument"]["uri"])
        pending = self.analyses.unfinished(path)
        if isinstance(pending, Later):
            target = pending.entry_definition(params["position"], self.encoding)
            if target is not None:
                return [self._location(Analysis(pending.sources, None, None, pending.grouped), *target)]
        path, analysis, offset, found = self._occurrence(params, path)
        if not analysis.loaded:
            if (before := self._before_the_fault(path, offset)) is None or before[1][3] is None: return None
            good, (*_, (file, start, end)), unchanged = before
            if file != path: return [self._location(good, file, start, end)]
            span = unchanged.name(start, end)
            return None if span is None else [self._location(analysis, path, *span)]
        if found is not None and found[3] is not None:
            return [self._location(analysis, *found[3])]
        return self._declaration_fallback(path, analysis, offset)

    def _declaration_fallback(self, path, analysis, offset):
        site = self._type_site(path, analysis, offset)
        return None if site is None else [self._location(analysis, *site[0])]

    def _type_site(self, path, analysis, offset):
        """Declaration site of the type name under the cursor, and the name's span.

        Type names in annotations are not checker references, so they resolve
        against the top-level declarations by name.
        """
        source = analysis.sources.get(path) or self.text_of(path)
        span = _identifier_at(source, offset)
        if span is None or not analysis.loaded:
            return None
        word = source[span[0]:span[1]]
        found = []
        for node in analysis.declarations():
            if node.kind in _DECLARATION_KINDS and node.kind != "fn" and short_name(node.value) == word:
                site = analysis.index.site(node.token, node.value)
                if site is not None:
                    found.append(site)
        found.sort(key=lambda site: site[0] != path)
        return (found[0], span) if found else None

    def references(self, params, *, scan_workspace=True):
        path, analysis, _, found = self._occurrence(params)
        if found is None or found[3] is None:
            return None
        target = found[3]
        include = (params.get("context") or {}).get("includeDeclaration", True)
        name = (analysis.sources.get(target[0]) or "")[target[1]:target[2]]
        found = {}
        for other in [*self._consistent_analyses(analysis, target[0]),
                      *(other for _, other in (self._workspace_analyses(analysis, target[0], name, references_from=path)
                                               if scan_workspace else ()))]:
            for file, items in other.index.uses(target[0]):
                for start, end, _, site in items:
                    if site == target and (include or (file, start, end) != target):
                        found.setdefault((file, start, end), other)
        if scan_workspace and target[0] != path:
            self.navigated_import = path, target[0]
        # A file can have many matches, sometimes contributed by different
        # entries. Share the URI, but use each entry's own source positions.
        locations, previous = [], None
        for span in sorted(found):
            file, start, end = span
            owner = found[span]
            if file != previous:
                previous, uri = file, uri_from_path(file)
            locations.append(self._site(uri, self.lines_of(owner, file), start, end))
        return locations

    def _consistent_analyses(self, analysis, declaring_file):
        """This analysis and every other entry's that analysed the declaring file with the same text.

        Opening a module that others import makes it its own entry; its
        importers' analyses hold the uses outside it.
        """
        return [analysis, *(other for _, other in self._other_entries(analysis, declaring_file))]

    def _other_entries(self, analysis, declaring_file):
        text, found = analysis.sources.get(declaring_file), []
        for entry in self.analyses:
            # The texts are known before the analysis is finished, and most entries have nothing to add.
            if self.analyses.unfinished(entry).sources.get(declaring_file) != text: continue
            other = self.analyses[entry]
            if other.loaded and other is not analysis: found.append((entry, other))
        return found

    def _workspace_root(self, file):
        """The client folder holding file, else the nearest crank.toml directory, else file's folder."""
        resolved = Path(file)
        for root in self.workspace_roots:
            if root == resolved.parent or root in resolved.parents:
                return root
        for folder in resolved.parents:
            if (folder / "crank.toml").is_file():
                return folder
        return resolved.parent

    def _importer_references(self, path, *, sibling=None):
        """Recheck a closed importer without publishing it as an open document."""
        stores = self.reference_stores
        factory = None
        if sibling is not None:
            from functools import partial
            from crank_lang.tooling.lsp_index import SiblingReferenceStore
            factory = partial(SiblingReferenceStore, sibling=sibling)
        checked = stores.check(path, self.documents, make=True, ownership=False, stop=self.superseded,
                               first_factory=factory)
        if checked is None or checked[0].diagnostics:
            stores.held.pop(path, None)
            return None

        def ordinary(_):
            return self._analyse(path, self.documents, remember=False, scan_workspace=True)

        later = Later(path, *checked, ordinary, False)
        later.checks = self.count_garbage
        later.stop = lambda: self.superseded is not None and self.superseded()
        result = later.analysis()
        if later.whole:
            stores.held.pop(path, None)
            self.scanned[path] = result
        return result

    @staticmethod
    def _direct_import(path, source, declaring_file):
        """Hint for the one importer slot. The module check still resolves the entire graph."""
        stem = Path(declaring_file).stem
        if stem not in source:
            return False
        for match in _QUALIFIED_IMPORT.finditer(source):
            collection, module_path, _ = match.groups()
            if module_path.rsplit("/", 1)[-1] != stem:
                continue
            try:
                target = _collection_module(path, collection, module_path)
                if target is not None and str(target.resolve()) == declaring_file:
                    return True
            except (OSError, RuntimeError, ValueError):
                # Leave unreadable roots and symlink loops to ordinary discovery.
                return False
        for match in _IMPORT_LIST.finditer(source):
            module = match[1]
            if module.rsplit(".", 1)[-1] != stem:
                continue
            try:
                if str(resolve_import(path, module).resolve()) == declaring_file:
                    return True
            except (Fault, OSError, RuntimeError, ValueError):
                return False
        return False

    def _workspace_analyses(self, analysis, declaring_file, name, *, references_from=None):
        """(path, Analysis) of unopened project .crk files that may use name declared in declaring_file.

        Every .crk file under the workspace root whose text spells name and
        that no open entry already analysed is checked as an entry through the
        module loader. Reuse requires unchanged text throughout its import
        graph, including open buffers, unchanged module resolution and valid pins.
        Hidden directories (.git, .worktrees) are skipped.
        """
        if not name:
            return []
        # References need a possible identifier occurrence. A query for
        # "parse" otherwise discovers every graph that merely mentions
        # "parser". Keep rename's broader audit of affected importers.
        identifier = (re.compile(rf"\b{name}\b", re.ASCII)
                      if references_from is not None and _IDENTIFIER.fullmatch(name) else None)
        root = self._workspace_root(declaring_file)
        text = analysis.sources.get(declaring_file)
        # Share dependency reads across candidates for this scan. Some clients
        # never send disk notifications. A failed discovery may omit a missing
        # module from sources entirely, so retry it on the next scan.
        texts, config_folders, collections, resolved = {}, {}, {}, {}

        def current(path):
            if path not in texts:
                try:
                    texts[path] = self.text_of(path)
                except (OSError, UnicodeDecodeError):
                    texts[path] = None
            return texts[path]

        def same_collections(path, previous):
            if not previous:
                return True
            # Files in one directory share their nearest manifest and project root.
            folder = os.path.dirname(path)
            if folder not in collections:
                try:
                    roots = named_collections(path, config_folders)
                    collections[folder] = tuple((name, str(root)) for name, root in roots.items())
                except (OSError, ValueError):
                    collections[folder] = None
            return collections[folder] == previous

        def same_edges(target, imports, table):
            def roots():
                return {name: Path(root) for name, root in table}

            for importer, spelling, previous in imports:
                scope = table if ":" in spelling else importer.parent
                key = target, scope, spelling
                if key not in resolved:
                    try:
                        resolved[key] = resolve_import(importer, spelling, named=roots, target=target).resolve()
                    except (Fault, OSError):
                        resolved[key] = None
                if resolved[key] != previous:
                    return False
            return True

        def same_imports(cached):
            # Source texts cannot reveal a new candidate or a retargeted symlink.
            target, imports, siblings = cached.resolution
            # A newly added sibling can invalidate an interface while leaving
            # the selected file and every previously observed source unchanged.
            for path, previous in siblings:
                try:
                    current_siblings = tuple(file.resolve() for file in other_files(path))
                except OSError:
                    return False
                if current_siblings != previous:
                    return False

            return same_edges(target, imports, cached.collections)

        # A checked dependency often spells a common name in an entirely
        # different graph. Validate the existing edges once for this scan.
        # Only bundled declarations can be reached by implicit imports.
        # A positive or uncertain answer still needs normal discovery.
        graph, graph_table = None, ()
        excluded = set()

        def unrelated(path):
            nonlocal graph, graph_table
            if graph is None:
                graph = {}
                later = getattr(analysis, "later", None)
                if builtin_module_name(declaring_file) is not None or any(analysis.grouped.values()):
                    return False
                store = getattr(later, "store", None)
                if store and later.turn == store.turn and store.modules_checked:
                    table = tuple((name, str(root)) for name, root in store.named.items())
                    edges = [(source, spelling, target) for source, spelling, target, _ in store.imports]
                elif analysis.open_inputs and analysis.open_inputs[0] == "native":
                    _, edges, _, table, *_ = analysis.open_inputs
                else:
                    return False
                if (any(current(dep) != old for dep, old in analysis.sources.items())
                        or not same_edges("native", edges, table)):
                    return False
                for importer, _, target in edges:
                    graph.setdefault(str(importer), set()).add(str(target))
                graph_table = table
            if path not in graph or not same_collections(path, graph_table):
                return False
            pending, seen = [path], set()
            while pending:
                dep = pending.pop()
                if dep == declaring_file or dep not in analysis.sources or file_target(dep):
                    return False
                if dep not in seen and dep not in excluded:
                    seen.add(dep)
                    pending.extend(graph.get(dep, ()))
            excluded.update(seen)
            return True

        overlay_digests = {}

        def pins_hold(path, cached):
            if cached.pin_inputs is None:
                return True
            imports, interfaces = cached.pin_inputs
            roots = {name: Path(root) for name, root in cached.collections}
            digests = {}
            for file in cached.sources.keys() & self.documents.keys():
                if file not in overlay_digests:
                    overlay_digests[file] = bytes_digest(self.documents[file].encode("utf-8"))
                digests[file] = overlay_digests[file]
            # Disk text can be unchanged after newline decoding even when the
            # pinned bytes changed. Let the pin checker read disk inputs again.
            try:
                check_pinned(path, imports, roots, cached.sources, digests, interfaces=interfaces)
            except (Fault, OSError, ValueError):
                return False
            return True

        stores = self.reference_stores
        stores.begin_refresh()
        reuse = references_from is not None and stores.limit > 0 and declaring_file in self.documents
        cross_document = reuse and references_from != declaring_file and references_from in self.documents
        found, candidates = [], set()
        for file in _project_files(root):
            path = str(file.resolve())
            if path in candidates or path in self.last_good or path in self.documents:
                continue
            candidates.add(path)
            observed = path in texts
            source = current(path)
            if source is None or name not in source or (identifier and not identifier.search(source)):
                # Keep reads already shared by candidates, and discard this
                # text if it was read only for the spelling check.
                if not observed:
                    texts.pop(path)
                continue
            cached = self.scanned.get(path)
            if (references_from is not None and cached is None and path in analysis.sources
                    and path not in stores.held and unrelated(path)):
                continue
            # A query across two open files often precedes the first edit
            # of the dependency. Start the existing bounded store on that
            # first scan instead of checking the importer twice. Never
            # evict a resident importer merely because a new file looks
            # promising. Rename still requires the complete ordinary index.
            first = (cross_document and not stores.held and cached is None
                     and self._direct_import(path, source, declaring_file))
            if reuse and (first or path in stores.held or cached is not None and cached.loaded
                          and declaring_file in cached.sources and cached.sources[declaring_file] != text):
                self.scanned.pop(path, None)
                # A leading comment edit can relocate the requesting
                # entry's index without building its module store. Borrow
                # the declaring file's checked dependencies in that case.
                # The closed importer still resolves every input itself.
                source_store = None
                if first:
                    source_store = self.stores.held.get(references_from) or self.stores.held.get(declaring_file)
                if source_store and source_store[0].entry.parent == file.parent:
                    current_analysis = self._importer_references(path, sibling=source_store[0])
                else:
                    current_analysis = self._importer_references(path)
                if current_analysis is not None:
                    if current_analysis.loaded and current_analysis.sources.get(declaring_file) == text:
                        found.append((path, current_analysis))
                    elif first:
                        # Resolution may have changed since the hint. Do
                        # not hold a slot for an unrelated source graph.
                        stores.held.pop(path, None)
                    continue
                cached = None
            # Failed discovery has no resolution. A discovery-only entry
            # can exclude absent files but cannot answer for a file it read.
            if (cached is None or cached.resolution is None
                    or (cached.program is None and declaring_file in cached.sources)
                    or not same_collections(path, cached.collections)
                    or any(current(dep) != old for dep, old in cached.sources.items())
                    or not same_imports(cached)
                    or not pins_hold(path, cached)):
                preview = (references_from is not None and analysis.sources.get(path) == source
                           and Path(declaring_file).stem not in source)
                cached = self.scanned[path] = self._analyse(
                    path, self.documents, remember=False, scan_workspace=True, required_source=declaring_file,
                    scan_sources=analysis.sources if preview else None)
            if cached.program is not None and cached.sources.get(declaring_file) == text:
                found.append((path, cached))
        return found

    def highlights(self, params):
        path = path_from_uri(params["textDocument"]["uri"])
        found = self.references({**params, "context": {"includeDeclaration": True}}, scan_workspace=False) or []
        uri = uri_from_path(path)
        return [{"range": location["range"]} for location in found if location["uri"] == uri]

    def prepare_rename(self, params):
        path, analysis, _, found = self._occurrence(params)
        if found is None or found[3] is None:
            return None
        lines = self.lines_of(analysis, path)
        return {"range": self._range(lines, found[0], found[1]),
                "placeholder": lines.source[found[0]:found[1]]}

    def rename(self, params):
        """Rename a binding or declaration in every open entry and project file that resolved it.

        The edit is refused when any affected entry then checks with more
        diagnostics, or resolves its names differently (capture by another
        binding of the new name).
        """
        new_name = params["newName"]
        if not _IDENTIFIER.fullmatch(new_name):
            raise ValueError(f"{new_name!r} is not an identifier")
        path, analysis, _, found = self._occurrence(params)
        if found is None or found[3] is None:
            return None
        target = found[3]
        declaring_text = analysis.sources.get(target[0])
        entries = [(path, analysis), *self._other_entries(analysis, target[0])]
        name = (declaring_text or "")[target[1]:target[2]]
        entries += self._workspace_analyses(analysis, target[0], name)
        for _, other in entries: other.program  # a rename needs the ordinary analysis of every entry: this asks for it
        owners = {}
        for _, other in entries:
            for file, items in other.index.occurrences.items():
                for start, end, _, site in items:
                    if site == target:
                        owners.setdefault((file, start, end), other)
        spans = sorted(owners)
        edits = _rename_edits(spans, {span for _, other in entries for span in other.index.shorthand},
                              any(target in other.index.field_sites for _, other in entries), new_name, name)
        renamed = dict(self.documents)
        for file in {span[0] for span in spans}:
            in_file = [span for span in spans if span[0] == file]
            text = owners[in_file[0]].sources.get(file) or self.text_of(file)
            for span in sorted(in_file, key=lambda span: -span[1]):
                text = text[:span[1]] + edits[span][0] + text[span[2]:]
            renamed[file] = text
        for entry, other in entries:
            before = sum(len(items) for items in other.grouped.values())
            after = self.analyse_overlay(entry, renamed, check_ownership=False)
            if after is None or sum(len(items) for items in after.grouped.values()) > before:
                raise ValueError(f"renaming to {new_name!r} introduces checker errors")
            seen = {span: edit for span, edit in edits.items() if span[0] in after.sources}
            if not _same_resolution(other.index, after.index, seen, target, len(new_name)):
                raise ValueError(f"renaming to {new_name!r} would change which binding a name refers to")
        changes = {}
        for file, start, end in spans:
            lines = self.lines_of(owners[(file, start, end)], file)
            changes.setdefault(uri_from_path(file), []).append(
                {"range": self._range(lines, start, end), "newText": edits[(file, start, end)][0]})
        return {"changes": changes}

    def analyse_overlay(self, path, overlay, *, check_ownership=True):
        """Analyse path against a hypothetical overlay without touching the open state."""
        saved, self.documents = self.documents, overlay
        try:
            analysis = self.analyse(path, remember=False, check_ownership=check_ownership)
        finally:
            self.documents = saved
        return None if analysis.program is None else analysis

    def code_actions(self, params):
        """Quick fixes and selection-based refactorings for the document."""
        from .lsp_catch import catch_actions
        from .lsp_comptime import comptime_actions
        from .lsp_extract import extract_actions
        from .lsp_extract_function import function_actions
        from .lsp_imports import auto_import_actions
        from .lsp_match import match_actions
        from .lsp_reserve import reserve_actions
        from .lsp_call import call_actions
        from .lsp_field import field_actions
        from .lsp_trait import trait_actions
        from .lsp_writable import writable_actions

        only = (params.get("context") or {}).get("only")
        actions = []
        if not only or {"refactor", "refactor.extract"}.intersection(only):
            actions.extend(extract_actions(self, params))
            actions.extend(function_actions(self, params))
        if not only or {"refactor", "refactor.rewrite"}.intersection(only):
            actions.extend(catch_actions(self, params))
            actions.extend(comptime_actions(self, params))
            actions.extend(reserve_actions(self, params))
        if only and "quickfix" not in only:
            return actions
        uri = params["textDocument"]["uri"]
        for diagnostic in (params.get("context") or {}).get("diagnostics", ()):
            if diagnostic.get("code") in ("E107", "E111", "E170", "E228", "E295", "E714"):  # Only offer checked, opt-in actions.
                continue
            replacement = (diagnostic.get("data") or {}).get("replacement")
            if not replacement:
                continue
            actions.append({"title": f"Replace with {replacement}", "kind": "quickfix",
                            "diagnostics": [diagnostic], "isPreferred": True,
                            "edit": {"changes": {uri: [{"range": diagnostic["range"], "newText": replacement}]}}})
        actions.extend(auto_import_actions(self, params))
        actions.extend(match_actions(self, params))
        actions.extend(call_actions(self, params))
        actions.extend(field_actions(self, params))
        actions.extend(trait_actions(self, params))
        actions.extend(writable_actions(self, params))
        return actions

    def signature_help(self, params):
        """The signature of the innermost call whose argument list holds the cursor."""
        path, analysis, offset, _ = self._occurrence(params)
        source = analysis.sources.get(path) or self.text_of(path)
        context = _call_context(source, offset)
        if context is None:
            return None
        name_end, args_start, commas = context
        found = analysis.index.at(path, name_end - 1) if name_end > 0 else None
        label = found[2] if found is not None and found[2].startswith("fn ") else None
        effects = analysis.effect_documentation(found[3]) if label is not None else None
        if label is None and not analysis.loaded and name_end > 0:
            label = self._incomplete_signature(path, source, name_end)
        if label is None:
            return None
        open_at = label.index("(")
        parameters, start, depth = [], open_at + 1, 0
        for position in range(open_at + 1, len(label)):
            c = label[position]
            if c in "([":
                depth += 1
            elif c in ")]" and depth > 0:
                depth -= 1
            elif (c == "," and depth == 0) or (c == ")" and depth == 0):
                if position > start:
                    parameters.append({"label": [start, position]})
                start = position + 2
                if c == ")":
                    break
        active = commas + _omitted_comptime(source, args_start, label, parameters)
        entry = {"label": label, "parameters": parameters}
        if effects is not None:
            entry["documentation"] = {"kind": "plaintext", "value": effects}
        return {"signatures": [entry],
                "activeSignature": 0, "activeParameter": min(active, max(len(parameters) - 1, 0))}

    def _incomplete_signature(self, path, source, name_end):
        callee = _CALLEE.search(source, 0, name_end)
        if callee is None:
            return None
        alias, name = callee.groups()
        if alias is not None:
            members = self._module_members(path, source, alias)
            if members is not None:
                member = members.get(name)
                return member["detail"] if member and member["kind"] == _COMPLETION_KINDS["fn"] else None
        before = self._before_the_fault(path, name_end - 1)
        if before is not None:
            _, (_, end, text, target), unchanged = before
            previous = _CALLEE.search(unchanged.old, 0, end)
            if (previous is not None and previous.groups() == callee.groups()
                    and text.startswith("fn ") and target is not None
                    and (target[0] != path or unchanged.name(*target[1:]) is not None)):
                return text
        if alias is None:
            return next((signature(node) for node in self._parse_alone(source)
                         if node.kind == "fn" and node.value == name), None)
        return None

    @staticmethod
    def _nested_receiver(source, end):
        """A field after a dot cannot be an import alias, even across a comment."""
        from crank_lang.frontend.frontend import lex

        while end > 0:
            start = source.rfind("\n", 0, end) + 1
            tokens, _ = lex(source[start:end])
            for token in reversed(tokens):
                if token.kind not in {"space", "nl", "comment", "eof"}:
                    return token.text == "."
            end = start - 1
        return False

    @staticmethod
    def _record_items(record, path, display):
        return {f.value: {"label": f.value, "kind": 5,
                          "detail": f"{f.value}: {display(str(f.attrs['type']))}"}
                for f in record.children if not f.attrs.get("private") or record.token.file == path}

    def _indexed_fields(self, analysis, path, end):
        """Use the field's declaration site, never the unqualified type name from hover."""
        index = analysis.index
        if not analysis.loaded or any(analysis.grouped.values()) or not isinstance(index, SymbolIndex):
            return None
        # The same expression in a generic body can resolve differently in each copy.
        targets = {target for start, _, _, target in index.listed(path) if start == end and target is not None}
        if len(targets) != 1:
            return None
        site = targets.pop()
        checker = analysis._checker
        records = checker.records.values() if checker is not None else analysis.declarations()
        matches = [record for record in records if record.kind == "type" and record.token.file == site[0]
                   and any(field.token.start == site[1] for field in record.children)]
        # Multiple specializations share one source site. A declaration-only
        # index can also contain a template instead of its concrete fields.
        if len(matches) != 1 or matches[0].attrs.get("type_params"):
            return None
        if checker is None and any("@data_" in str(f.attrs["type"]) for f in matches[0].children):
            return None
        return self._record_items(matches[0], path, checker.data.readable if checker is not None else spell)

    def _field_members(self, path, source, start, end):
        """Resolve the exact receiver in a disposable overlay, including a bare trailing dot."""
        types = set()

        class Receiver(SymbolIndex):
            def reference(self, token, name, declaration, ty):
                if token and token.start == start and self._file(token) == path and ty is not None:
                    types.add(ty.elem if ty.name == "ref" else ty)

        # A missing name prevents even parsing. Preserve all receiver offsets.
        if not re.match(r"[A-Za-z_]", source[end:end + 1]):
            source = source[:end] + "crank_field_probe" + source[end:]
        self.count_garbage()
        loader = OverlayLoader({**self.documents, path: source}, self.parse_cache, stop=self.superseded)
        try:
            program = loader.discover(path)
            sink = Receiver(loader.sources)
            sink.stop = self.superseded
            checker, _ = loader.check(program, index_sink=sink, reached_only=True)
        except (Fault, RecursionError):
            return None
        # A generic body may have several incompatible instantiations.
        if len(types) != 1 or checker is None:
            return None
        record = checker.records.get(types.pop().name)
        if record is None or record.kind != "type":
            return None
        return self._record_items(record, path, checker.data.readable)

    def completion(self, params):
        """Offer in-scope bindings, qualified exports and accessible record fields."""
        path, analysis, offset, _ = self._occurrence(params)
        source = analysis.sources.get(path) or self.text_of(path)
        typed = re.search(r"[A-Za-z_][A-Za-z0-9_]*$", source[:offset])
        typed = typed.group() if typed else ""
        qualifier = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*\Z", source[:offset - len(typed)])
        if qualifier is not None:
            items = None
            if not self._nested_receiver(source, qualifier.start(1)):
                items = self._module_members(path, source, qualifier.group(1))
            if items is None:
                # The cursor may sit just after the dot, before spaces
                # separating it from an already resolved field name.
                field = qualifier.end()
                if analysis.loaded:
                    while field < len(source) and source[field].isspace():
                        field += 1
                items = self._indexed_fields(analysis, path, field)
                if items is None:
                    items = self._field_members(path, source, qualifier.start(1), field)
            if items is None:
                return None
            return {"isIncomplete": False,
                    "items": [item for name, item in sorted(items.items()) if name.startswith(typed)]}
        good = analysis if analysis.loaded else self.last_good.get(path)
        if good is None:
            return None
        unchanged = None if analysis.loaded else _UnchangedText(good.sources[path], source)
        blocks = _brace_pairs(source)
        items, enclosing = {}, 0
        for node in good.declarations():
            if (node.kind not in _DECLARATION_KINDS or not node.value or not node.token.file
                    or node.attrs.get("variant_record")):
                continue
            if str(Path(node.token.file).resolve()) != path:
                continue
            start = node.token.start
            if unchanged is not None:
                span = name_span(unchanged.old, start, node.value)
                span = span and unchanged.name(*span)
                if span is None:
                    continue
                start = span[0]
            if start <= offset:
                enclosing = max(enclosing, start)
            name = short_name(node.attrs.get("display_name", node.value))
            items[name] = {"label": name, "kind": _COMPLETION_KINDS[node.kind],
                           "detail": signature(node) if node.kind == "fn" else node.kind}
        declared = {}
        for node in good.declarations():
            if node.kind in _DECLARATION_KINDS and node.value and not node.attrs.get("variant_record"):
                declared.setdefault(short_name(node.attrs.get("display_name", node.value)), node)
        for listed in _IMPORT_LIST.finditer(source):
            for name in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", listed.group(2)):
                node = declared.get(name)
                if node is not None and name not in items:
                    items[name] = {"label": name, "kind": _COMPLETION_KINDS[node.kind],
                                   "detail": signature(node) if node.kind == "fn" else _outline(node)}
        for start, end, hover, target in good.index.listed(path):
            if target != (path, start, end):
                continue
            if unchanged is not None:
                span = unchanged.name(start, end)
                if span is None:
                    continue
                start, end = span
            if not enclosing <= start < offset:
                continue
            if offset > _binding_scope_end(source, blocks, start, end):
                continue
            if any(hover.startswith(kind + " ") for kind in _DECLARATION_KINDS):
                continue
            name = hover.split(":", 1)[0]
            items.setdefault(name, {"label": name, "kind": _VARIABLE_COMPLETION, "detail": hover})
        return {"isIncomplete": False,
                "items": [item for name, item in sorted(items.items()) if name.startswith(typed)]}

    def _module_members(self, path, source, alias):
        """Exported declarations of the module that `import "collection:path" [as alias]` binds to alias.

        None when no qualified import in source binds alias, so a field access
        on a value gets no module names.
        """
        target = None
        for found in _QUALIFIED_IMPORT.finditer(source):
            collection, module_path, renamed = found.groups()
            if (renamed or module_path.rsplit("/", 1)[-1]) == alias:
                target = _collection_module(path, collection, module_path)
                break
        if target is None:
            return None
        target = target.resolve()
        try:
            text = self.text_of(str(target))
        except (OSError, UnicodeDecodeError):
            return {}
        package = target.parent
        same_package = package == Path(path).parent or package in Path(path).parents
        items = {}
        for node in self._parse_alone(text):
            if node.kind not in _DECLARATION_KINDS or not node.value or not node.attrs.get("export"):
                continue
            if (node.attrs.get("export_core") or node.attrs.get("pub_package")) and not same_package:
                continue   # exported only to its own package (pub(package))
            items[node.value] = {"label": node.value, "kind": _COMPLETION_KINDS[node.kind],
                                 "detail": signature(node) if node.kind == "fn" else _outline(node)}
        return items

    def workspace_symbols(self, params):
        """Top-level declarations of every analysed entry whose name contains the query."""
        query = (params.get("query") or "").lower()
        seen, symbols = set(), []
        for analysis in list(self.last_good.values()):
            for node in analysis.declarations():
                if node.kind not in _SYMBOL_KINDS or not node.value:
                    continue
                name = short_name(node.attrs.get("display_name", node.value))
                site = analysis.index.site(node.token, node.value)
                if site is None or site in seen or query not in name.lower():
                    continue
                seen.add(site)
                symbols.append({"name": name, "kind": _SYMBOL_KINDS[node.kind],
                                "location": self._location(analysis, *site)})
        return symbols

    def folding_ranges(self, params):
        """One range per brace pair that spans lines, from the lexer so strings and comments do not count."""
        path = path_from_uri(params["textDocument"]["uri"])
        source = self.text_of(path)
        lines, ranges = LineIndex(source), []
        for open_brace, close_brace in _brace_pairs(source):
            start = lines.position(open_brace, "utf-32")["line"]
            end = lines.position(close_brace, "utf-32")["line"]
            if end > start:
                ranges.append({"startLine": start, "endLine": end - 1})
        return sorted(ranges, key=lambda item: (item["startLine"], item["endLine"]))

    def semantic_tokens(self, params):
        """Checker-resolved identifiers as semantic tokens; type names come from the declarations."""
        from crank_lang.frontend.frontend import lex
        path = path_from_uri(params["textDocument"]["uri"])
        analysis = self.analysis(path)
        if not analysis.loaded:
            return None
        source = analysis.sources.get(path) or self.text_of(path)
        classified = {}
        for start, end, hover, target in analysis.index.listed(path):
            kind = hover.split(" ", 1)[0]
            token_type = {"fn": 0, "type": 3, "enum": 4}.get(kind)
            if token_type is None:
                token_type = (2 if target is None or target in analysis.index.field_sites
                              else 5 if target in analysis.index.variant_sites else 1)
            modifiers = 1 if target == (path, start, end) else 0
            classified[start] = (end, token_type, modifiers)
        type_names = {short_name(n.value) for n in analysis.declarations() if n.kind in {"type", "enum"}}
        for token in lex(source)[0]:
            if token.kind == "id" and token.start not in classified and token.text in type_names:
                classified[token.start] = (token.end, 3, 0)
        lines, data, previous = LineIndex(source), [], (0, 0)
        for start in sorted(classified):
            end, token_type, modifiers = classified[start]
            begin, finish = lines.position(start, self.encoding), lines.position(end, self.encoding)
            if begin["line"] != finish["line"]:
                continue
            line, character = begin["line"], begin["character"]
            delta_line = line - previous[0]
            data += [delta_line, character - (previous[1] if delta_line == 0 else 0),
                     finish["character"] - character, token_type, modifiers]
            previous = (line, character)
        return {"data": data}

    def inlay_hints(self, params):
        """The inferred type after each binding the source leaves unannotated."""
        path = path_from_uri(params["textDocument"]["uri"])
        analysis = self.analysis(path)
        if not analysis.loaded:
            return None
        source = analysis.sources.get(path) or self.text_of(path)
        lines = LineIndex(source)
        low = lines.offset(params["range"]["start"], self.encoding)
        high = lines.offset(params["range"]["end"], self.encoding)
        hints = []
        # A range loop reads its index where it declares it, so one span may occur twice.
        for start, end, hover, target in dict.fromkeys(analysis.index.listed(path)):
            if target != (path, start, end) or not low <= start <= high:
                continue
            if target in analysis.index.field_sites or target in analysis.index.variant_sites:
                continue
            if any(hover.startswith(kind + " ") for kind in _DECLARATION_KINDS):
                continue
            if source[end:].lstrip(" \t").startswith(":"):
                continue
            hints.append({"position": lines.position(end, self.encoding),
                          "label": ": " + hover.split(": ", 1)[1], "kind": 1, "paddingLeft": False})
        return sorted(hints, key=lambda hint: (hint["position"]["line"], hint["position"]["character"]))

    def hover(self, params):
        path, analysis, offset, found = self._occurrence(params)
        lines = self.lines_of(analysis, path)
        if not analysis.loaded:
            if (before := self._before_the_fault(path, offset)) is None: return None
            _, (start, end, text, _), unchanged = before
            return {"contents": {"kind": "markdown", "value": f"```crank\n{text}\n```"}, "range": self._range(lines, *unchanged.name(start, end))}
        if lines.source[offset:offset + 1] == "[":
            line = _bisect(lines.starts, offset)
            check = analysis.retained_check(path, line + 1, offset - lines.starts[line] + 1)
            if check:
                kind, reason, missing = check
                value = f"Native bounds check retained for {kind} (`{reason}`)\n\n{missing}"
                return {"contents": {"kind": "markdown", "value": value},
                        "range": self._range(lines, offset, offset + 1)}
        if found is None:
            found = analysis.index.closure_at(path, offset)
        if found is None:
            declared = self._type_site(path, analysis, offset)
            target = declared and analysis.index.at(declared[0][0], declared[0][1])
            if not target:
                return None
            found = (declared[1][0], declared[1][1], target[2], declared[0])
        value = f"```crank\n{found[2]}\n```"
        effects = analysis.effect_documentation(found[3]) if found[2].startswith("fn ") else None
        if effects is not None:
            value += "\n\n" + effects
        return {"contents": {"kind": "markdown", "value": value},
                "range": {"start": lines.position(found[0], self.encoding),
                          "end": lines.position(found[1], self.encoding)}}

    def document_symbols(self, params):
        path = path_from_uri(params["textDocument"]["uri"])
        analysis = self.analysis(path)
        source = analysis.sources.get(path) or self.text_of(path)
        lines = LineIndex(source)
        nodes = self._declarations(analysis, path, source)
        symbols = []
        for position, (node, span) in enumerate(nodes):
            end = nodes[position + 1][0].token.start if position + 1 < len(nodes) else len(source)
            end = len(source[:end].rstrip())
            start = min(node.token.start, span[0])
            symbol = {"name": short_name(node.attrs.get("display_name", node.value)),
                      "kind": _SYMBOL_KINDS[node.kind],
                      "range": self._range(lines, start, max(end, span[1])),
                      "selectionRange": self._range(lines, *span)}
            if node.kind == "fn":
                symbol["detail"] = signature(node)
            children = self._members(node, source, lines, start, max(end, span[1]))
            if children:
                symbol["children"] = children
            symbols.append(symbol)
        return symbols

    def _declarations(self, analysis, path, source):
        nodes = []
        if analysis.loaded:
            candidates = [n for n in analysis.declarations()
                          if n.token.file and str(Path(n.token.file).resolve()) == path]
        else:
            candidates = self._parse_alone(source)
        for node in candidates:
            if node.kind not in _SYMBOL_KINDS or not node.value:
                continue
            span = name_span(source, node.token.start, node.value)
            if span is not None:
                nodes.append((node, span))
        nodes.sort(key=lambda item: item[0].token.start)
        return nodes

    @staticmethod
    def _parse_alone(source):
        from crank_lang.frontend.frontend import Parser
        try:
            return Parser(source).program().children
        except (Fault, RecursionError):
            return []

    def _members(self, node, source, lines, low, high):
        if node.kind not in {"type", "enum"}:
            return []
        members = []
        for member in node.children:
            token = getattr(member, "token", None)
            if token is None or not member.value or not low <= token.start <= high:
                continue
            span = name_span(source, token.start, member.value)
            if span is None:
                continue
            detail = member.attrs.get("type")
            entry = {"name": member.value, "kind": _FIELD_KIND if node.kind == "type" else _ENUM_MEMBER_KIND,
                     "range": self._range(lines, *span), "selectionRange": self._range(lines, *span)}
            if detail is not None and str(detail) != "void":
                entry["detail"] = str(detail)
            members.append(entry)
        return members

    def _range(self, lines, start, end):
        return {"start": lines.position(start, self.encoding), "end": lines.position(end, self.encoding)}

    def formatting(self, params):
        format_source = _formatter()
        if format_source is None:
            return None
        path = path_from_uri(params["textDocument"]["uri"])
        text = self.text_of(path)
        formatted = format_source(text)
        if formatted is None or formatted == text:
            return []
        end = LineIndex(text).position(len(text), self.encoding)
        return [{"range": {"start": {"line": 0, "character": 0}, "end": end}, "newText": formatted}]

    def apply_changes(self, text, changes):
        """Apply incremental edits in order; a change without a range replaces the text."""
        for change in changes:
            if "range" not in change:
                text = change["text"]
                continue
            lines = LineIndex(text)
            start = lines.offset(change["range"]["start"], self.encoding)
            end = lines.offset(change["range"]["end"], self.encoding)
            text = text[:start] + change["text"] + text[end:]
        return text

    def initialize(self, params):
        general = (params.get("capabilities") or {}).get("general") or {}
        offered = general.get("positionEncodings") or []
        self.encoding = "utf-32" if "utf-32" in offered else "utf-16"
        document = (params.get("capabilities") or {}).get("textDocument") or {}
        self.related_information = (document.get("publishDiagnostics") or {}).get("relatedInformation") is True
        experimental = (params.get("capabilities") or {}).get("experimental")
        self.syntax_diagnostics = isinstance(experimental, dict) and experimental.get("crankSyntaxDiagnostics") is True
        options = params.get("initializationOptions")
        self.check_item_docs = isinstance(options, dict) and options.get("checkItemDocs") is True
        folders = [folder.get("uri") for folder in params.get("workspaceFolders") or []] or [params.get("rootUri")]
        self.workspace_roots = [Path(path_from_uri(uri)) for uri in folders if uri]
        capabilities = {
            "positionEncoding": self.encoding,
            "textDocumentSync": {"openClose": True, "change": 2, "save": {"includeText": False}},
            "definitionProvider": True,
            "hoverProvider": True,
            "referencesProvider": True,
            "documentHighlightProvider": True,
            "renameProvider": {"prepareProvider": True},
            "codeActionProvider": {"codeActionKinds": ["quickfix", "refactor.extract", "refactor.rewrite"]},
            "completionProvider": {"triggerCharacters": []},
            "workspaceSymbolProvider": True,
            "semanticTokensProvider": {"legend": {"tokenTypes": _SEMANTIC_TOKEN_TYPES,
                                                  "tokenModifiers": ["declaration"]},
                                       "full": True},
            "foldingRangeProvider": True,
            "inlayHintProvider": True,
            "signatureHelpProvider": {"triggerCharacters": ["(", ","]},
            "documentSymbolProvider": True}
        if self.syntax_diagnostics:
            capabilities["experimental"] = {"crankSyntaxDiagnostics": True}
        if _formatter() is not None:
            capabilities["documentFormattingProvider"] = True
        return {"capabilities": capabilities, "serverInfo": {"name": "crank-lsp", "version": "0.2"}}

    def finish_analyses(self, enough):
        """Make the analyses that wait, that of the last edit first, until enough() or a text changes."""
        for entry in sorted(self.analyses, key=lambda entry: entry != self.last_edited):
            if enough(): return
            try:
                # Without a program, hover, definition and completion ask the last analysis that had one.
                if not self.analyses[entry].loaded: self.last_good.get(entry)
            except Superseded: return
            except Exception: pass  # the request that needs it reports this

    def _check_edits(self):
        """Check the edited files whose check waited."""
        edited, self.unchecked = tuple(self.unchecked), {}
        if edited: self.last_edited = edited[-1]
        if edited: self._refresh_entries(set(edited), edited=edited, typed=True)

    def _reuse_open_importer(self, path, edited, targets):
        """Check complete ordinary comment lines before reusing a successful open index."""
        previous = self.analyses.unfinished(path)
        if not isinstance(previous, Analysis) or previous.open_inputs is None or self.check_item_docs:
            return False
        file = str(edited.entry)
        old, text = previous.sources.get(file), self.documents.get(file)
        if not old or not text or len(text) <= len(old) or not text.endswith(old):
            return False
        # A small importer can use the edited module's checked dependencies
        # directly. Rediscovery only helps with work outside that graph.
        if not any(other != path and Path(other) not in edited.sources for other in previous.sources):
            return False
        delta = len(text) - len(old)
        prefix = text[:delta]
        if not prefix.endswith("\n"): return False
        from crank_lang.frontend.frontend import lex
        tokens, issues = lex(prefix)
        if issues or any(t.kind not in {"space", "nl", "comment", "eof"} or t.text.startswith("///")
                         for t in tokens):
            return False
        # Never infer pins, selected sources, target or permissions from
        # unchanged buffer text. Rediscover before accepting the displacement.
        from crank_lang.tooling.lsp_store import DiscoveryCache
        loader = OverlayLoader(self.documents, DiscoveryCache(self.parse_cache, previous.sources))
        try:
            loader.discover(path)
        except (Fault, OSError, RecursionError, ValueError):
            return False
        before, now = previous.open_inputs, loader.open_inputs()
        if now is None or before[:2] != now[:2] or before[3:] != now[3:]:
            return False
        def unchanged(inputs):
            return [(name, digest) for name, digest in inputs[2] if name != file]
        # A digest alone does not distinguish a normalized disk read
        # from a CRLF-preserving buffer with the same original bytes.
        if (unchanged(before) != unchanged(now) or loader.sources.get(file) != text
                or any(previous.sources.get(name) != source
                       for name, source in loader.sources.items() if name != file)):
            return False
        from crank_lang.tooling.lsp_index import LeadingLines
        later = LeadingLines(path, loader, now[2], self._finish, previous, file, delta)
        self.analyses[path] = self.last_good[path] = later
        self._remember_diagnostics(path, later.made, targets)
        return True

    def _resident_importer(self, entry, edited):
        """Find a same-folder importer for one cold store."""
        path = Path(entry)
        previous = self.analyses.unfinished(entry)
        if previous is None:
            return None
        best = None
        for store, turn in self.stores.held.values():
            if (store.entry == edited or not store.modules_checked or store.entry.parent != path.parent
                    or edited not in store.modules or len(store.files) != len(store.modules)):
                continue
            if path == edited:
                # Promote only the edited module's own dependencies. Prefer
                # fewer unused file numbers when several importers qualify.
                shared = store.modules[edited].reach
                if (shared and (best is None or len(store.files) < len(best.files))
                        and all(str(file) in previous.sources for file in shared)):
                    best = store
            elif (turn == self.stores.refresh and path not in store.modules
                  and (best is None or len(store.files) > len(best.files))
                  and all(str(file) in previous.sources for file in store.files[1:])):
                # An importer already refreshed on this edit also checked
                # the new module as an import. Its graph can cover more
                # than the edited module alone. SiblingStore still resolves
                # all current inputs and validates every borrowed module.
                best = store
        return best

    def _refresh_entries(self, changed, *, edited=(), rediscover=False, saved=False, typed=False, opening=False):
        """Refresh each affected open entry once, including transitive users.

        typed: after an edit in a buffer, which will not be the last one, so the entries get stores."""
        # Two resident stores otherwise parse the same buffer independently
        # on every edit and undo. Never retain the copy for another refresh.
        if typed and len(edited) == 1 and edited[0] in self.stores.held:
            path = Path(edited[0])
            if any(store.entry != path and path in store.modules for store, _ in self.stores.held.values()):
                self.parse_cache.share_edit = path
        try:
            self._refresh_affected(changed, edited, rediscover, saved, typed, opening)
        finally:
            self.parse_cache.share_edit = self.parse_cache.edit_copy = None

    def _refresh_affected(self, changed, edited, rediscover, saved, typed, opening):
        self.stores.begin_refresh()
        if saved: self.saved_entries.update(path for path in edited if path in self.documents)
        else: self.saved_entries.difference_update(edited)
        # Only one recently navigated open importer can benefit from
        # collecting spans during a cold check. Drop unclaimed spans before
        # another refresh, even if a different document changed.
        navigation, self.navigated_import = self.navigated_import, None
        # A newly created target variant or a changed manifest can change
        # resolution without modifying any previously loaded source.
        if rediscover:
            self.scanned.clear()
            self.reference_stores.held.clear()
            self.reference_stores.facts.clear()
            self.stores.facts.clear()
        targets = {}  # Preserve notification order, edited documents first.

        parses = None

        def can_start_store():
            # All entries in this refresh see the same edited buffers. Avoid
            # cloning cached parse trees for the same preflight per importer.
            nonlocal parses
            if parses is None:
                parses = all(map(self._parses, edited))
            return parses

        start_store = can_start_store if typed and self.stores.limit else None

        def reads(entry, paths):
            analysis, good = self.analyses.unfinished(entry), self.last_good.unfinished(entry)
            return (analysis is None or not paths.isdisjoint(analysis.sources)
                    or (good is not None and good is not analysis and not paths.isdisjoint(good.sources)))
        sibling = None
        navigated = typed and navigation and navigation[1] in changed
        if start_store or navigated:
            from functools import partial
            from crank_lang.tooling.lsp_index import FirstEditStore, SiblingStore
        if start_store and len(edited) == 1:
            held = self.stores.held.get(edited[0])
            if held and isinstance(held[0], FirstEditStore): held[0].capture_first_edit()
        if navigated:
            sibling = next((store for store, _ in self.reference_stores.held.values()
                            if Path(navigation[1]) in store.modules), None)

        for entry in edited:
            if entry in self.documents:
                others = changed - {entry}
                if others and reads(entry, others): self.last_good.pop(entry, None)
                donor = sibling if navigated and entry == navigation[1] else None
                # A cross-document references query need not find a closed
                # importer. The open importer may still have the dependencies
                # and their checked index parts. SiblingStore validates both.
                if (start_store and donor is None and len(edited) == 1 and self.stores.held
                        and entry not in self.stores.held):
                    donor = self._resident_importer(entry, Path(entry))
                factory = partial(SiblingStore, sibling=donor) if donor else None
                self._update_diagnostics(entry, targets, saved=saved, can_start_store=start_store, opening=opening,
                                         first_factory=factory)
            else:
                targets.update(dict.fromkeys(self.published.pop(entry, ())))
        # Before the first references request, one cold importer can
        # still reuse the edited entry's dependencies without collecting spans.
        if sibling is None and start_store:
            seed = edited[0] if len(edited) == 1 else None
            current = self.stores.held.get(navigation[1] if navigated else seed)
            if current and current[1] == self.stores.refresh:
                sibling = current[0]
        for entry in self.documents:
            if entry in edited:
                continue
            if rediscover or entry in changed or reads(entry, changed):
                # Completion may retain a broken document's previous index,
                # but it must never retain a superseded imported interface.
                self.last_good.pop(entry, None)
                first_factory = None
                if navigated and navigation[0] == entry:
                    first_factory = partial(FirstEditStore, sibling=sibling)
                elif (not navigated and sibling and entry not in self.stores.held
                      and sibling.entry.parent == Path(entry).parent):
                    if entry not in self.saved_entries and self._reuse_open_importer(entry, sibling, targets):
                        sibling = None
                        continue
                    donor = self._resident_importer(entry, sibling.entry) or sibling
                    first_factory = partial(SiblingStore, sibling=donor)
                    sibling = None
                self._update_diagnostics(entry, targets, saved=saved or entry in self.saved_entries,
                                         can_start_store=start_store, opening=opening and entry not in self.saved_entries,
                                         first_factory=first_factory)
        self._publish_targets(targets)

    @staticmethod
    def _graph_inputs(table):
        """Nested manifests supply names only. Policy and pins belong to the entry."""
        if not table: return None  # discovery failed before producing a union
        project = Path(dict(table)["project"])
        def digest(name):
            file = project / name
            try: return bytes_digest(file.read_bytes()) if file.is_file() else None
            except OSError: return None
        return table, digest("crank.toml"), digest("crank.lock")

    def _remember_graph(self, path, transitive, table):
        previous = self.transitive_entries.pop(path, None)
        current = None
        if transitive and path in self.documents:
            current = self.transitive_entries[path] = self._graph_inputs(table)
        if previous != current or (transitive and current is None):
            # Broken buffers can use old locations only under the same graph.
            self.last_good.pop(path, None)

    def _refresh_graphs(self):
        """A client may never report a new manifest in an external leaf."""
        checked = {}
        for path, before in self.transitive_entries.items():
            folder = os.path.dirname(path)
            if folder not in checked:
                try:
                    roots = named_collections(path)
                    checked[folder] = self._graph_inputs(tuple((name, str(root)) for name, root in roots.items()))
                except (OSError, ValueError):
                    checked[folder] = None
            if before is None or before != checked[folder]:
                self._refresh_entries(set(), rediscover=True)
                return

    def handle(self, message):
        method = message.get("method")
        params = message.get("params") or {}
        if self.unchecked and method not in _WITHOUT_A_CHECK:
            try: self._check_edits()
            except Exception: pass  # as after a failed notification, the message itself is still answered
        if method == "initialize":
            return self.initialize(params)
        if method == "shutdown":
            self.shutdown_requested = True
            return None
        requests = {"textDocument/definition": self.definition, "textDocument/hover": self.hover,
                    "textDocument/references": self.references,
                    "textDocument/documentHighlight": self.highlights,
                    "textDocument/prepareRename": self.prepare_rename,
                    "textDocument/rename": self.rename,
                    "textDocument/codeAction": self.code_actions,
                    "textDocument/completion": self.completion,
                    "workspace/symbol": self.workspace_symbols,
                    "textDocument/semanticTokens/full": self.semantic_tokens,
                    "textDocument/foldingRange": self.folding_ranges,
                    "textDocument/inlayHint": self.inlay_hints,
                    "textDocument/signatureHelp": self.signature_help,
                    "textDocument/documentSymbol": self.document_symbols,
                    "textDocument/formatting": self.formatting}
        if method in requests:
            if method not in _WITHOUT_A_CHECK:
                if self.transitive_entries: self._refresh_graphs()
                stale = stale_entries(self)
                if stale:
                    self._refresh_entries(stale)
                    # A definition can discover disk edits before the first
                    # workspace scan. Keep those inputs outside the snapshot
                    # lent to a new, independently checked closed importer.
                    for entry in stale:
                        held = self.stores.held.get(entry)
                        if held and held[1] == self.stores.refresh:
                            store = held[0]
                            store.refreshed_inputs = tuple(Path(file) for file in store.rechecked
                                                           if file not in self.documents)
            while True:
                try: result = requests[method](params)
                except NeedsWhole as asked:
                    asked.later.complete()
                    continue
                parts = self.analyses.from_parts() + self.last_good.from_parts()
                # The number of a module or of an instance in a name follows from the whole program.
                if not parts or not _NUMBERED.search(json.dumps(result)): return result
                for later in parts: later.complete()
        if method in {"textDocument/didOpen", "textDocument/didChange",
                      "textDocument/didSave", "textDocument/didClose"}:
            document = params["textDocument"]
            path = path_from_uri(document["uri"])
            self.before_edit = None
            if method == "textDocument/didSave":
                # The check of the save is also the one of the edits before it, unless they are in another file.
                if self.unchecked.keys() <= {path}: self.unchecked.clear()
                else: self._check_edits()
            if Path(path).name.lower() in _PROJECT_FILES:
                # The CLI consumes saved configuration. Unsaved config text
                # is neither Crank source nor authority to change policy.
                if method == "textDocument/didSave":
                    self._refresh_entries(set(), rediscover=True)
                return None
            if method == "textDocument/didOpen":
                self.reference_stores.held.pop(path, None)
                self.documents[path] = document["text"]
            elif method == "textDocument/didChange":
                old = self.text_of(path)
                try:
                    changes = params["contentChanges"]
                    updated = self.apply_changes(old, changes)
                    if not isinstance(updated, str): raise TypeError("expected document text")
                except (KeyError, TypeError, ValueError, IndexError):
                    # An invalid follow-up must not strand the previous version
                    # after a preview or a burst of coalesced edits.
                    if path in self.unchecked: self._check_edits()
                    raise
                self.documents[path] = updated
                if (not self.unchecked and not self.young_at and not self.deferred_young
                        and len(changes) == 1 and "range" not in changes[0]):
                    # One full-buffer replacement might immediately be undone.
                    # Never use this fingerprint to validate or reuse an answer.
                    self.before_edit = len(old), hash(old)
                del old
                self.unchecked[path] = None
                if not self.edit_waiting(): self._check_edits()
                return None
            elif method == "textDocument/didClose":
                self.documents.pop(path, None)
                self.entry_inputs.pop(path, None)
                self.transitive_entries.pop(path, None)
                self.analyses.pop(path, None)
                self.last_good.pop(path, None)
                self.stores.held.pop(path, None)
                self.reference_stores.held.clear()
                self.reference_stores.facts.clear()
                self.stores.facts.clear()
            # A missing import has no source dependency until its buffer opens.
            created = method == "textDocument/didOpen" and not Path(path).is_file()
            if self.syntax_diagnostics and method == "textDocument/didOpen":
                self._preview_open(path, document)
                # The next edit/save already checks this buffer and its
                # importers. Never look beyond a request or lose the graph
                # rediscovery required for a newly created file.
                if not created:
                    followup = self.open_followup(document["uri"])
                    if followup == "textDocument/didChange":
                        self.unchecked[path] = None
                        return None
                    if followup in ("textDocument/didSave", "textDocument/didClose"):
                        return None
            self._refresh_entries({path}, edited=(path,), rediscover=created, saved=method == "textDocument/didSave",
                                  opening=method == "textDocument/didOpen" and not created)
        elif method == "workspace/didChangeWatchedFiles":
            changed = set()
            rediscover = False
            for change in params["changes"]:
                file = path_from_uri(change["uri"])
                if Path(file).name.lower() in _PROJECT_FILES or file.endswith((".o", ".a")):
                    rediscover = True
                elif file.lower().endswith(SOURCE_SUFFIX):
                    if change.get("type") != 2:
                        rediscover = True
                    elif file not in self.documents:
                        changed.add(file)
            if rediscover or changed:
                self._refresh_entries(changed, rediscover=rediscover)
        return None


def _formatter():
    """The source formatter's entry point, or None when this build has none."""
    try:
        from crank_lang.tooling.source_formatter import format_source
    except ImportError:
        return None
    return format_source


def read_message(stream):
    length = None
    while True:
        line = stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        name, _, value = line.decode("ascii").partition(":")
        if name.lower() == "content-length":
            length = int(value)
    if length is None:
        raise ValueError("LSP message without Content-Length")
    return json.loads(stream.read(length).decode("utf-8"))


class Inbox:
    """What the client sent and the server has not handled yet, in order."""

    def __init__(self):
        self.messages = deque()
        self.current = None  # the message under way
        self.arrived = threading.Condition()

    def put(self, message):
        """Take in a message, None for the end of the stream or the exception that ended it."""
        with self.arrived:
            if isinstance(message, dict) and message.get("method") == "$/cancelRequest":
                # A request that nobody waits for would only make the edits around it be checked one by one.
                cancelled = (message.get("params") or {}).get("id")
                for held in (self.current, *self.messages):
                    if isinstance(held, dict) and "id" in held and held["id"] == cancelled: held["cancelled"] = True
                return
            self.messages.append(message)
            self.arrived.notify()

    def take(self):
        with self.arrived:
            self.current = None
            while not self.messages: self.arrived.wait()
            self.current = self.messages.popleft()
            return self.current

    def quiet(self, seconds):
        """Whether no message arrives for so long."""
        with self.arrived: return not self.arrived.wait_for(lambda: self.messages, seconds)

    def superseded(self):
        """Whether the analysis under way is not needed: its request is cancelled, or in idle time the text changes."""
        if self.current is not None: return isinstance(self.current, dict) and "cancelled" in self.current
        try: first = self.messages[0]
        except IndexError: return False
        return not isinstance(first, dict) or first.get("method") in _CHANGES

    def open_followup(self, uri):
        """Only the immediately following notification may supersede this open."""
        with self.arrived:
            message = self.messages[0] if self.messages else None
            if not isinstance(message, dict) or "id" in message: return None
            params = message.get("params")
            document = params.get("textDocument") if isinstance(params, dict) else None
            if isinstance(document, dict) and document.get("uri") == uri:
                return message.get("method")

    def edit_waiting(self):
        with self.arrived:
            return any(isinstance(message, dict) and message.get("method") in {"textDocument/didChange", "textDocument/didSave"}
                       for message in self.messages)

    def fill(self, stream):
        """Read messages until the client says exit, so that nothing reads the stream when the process ends."""
        while True:
            try: message = read_message(stream)
            except Exception as error: message = error
            self.put(message)
            if not isinstance(message, dict) or message.get("method") == "exit": return


def serve(input_stream=None, output_stream=None):
    # Not sys.stdin.buffer: Python closes that one at exit, and cannot while a thread reads it.
    inbox = Inbox()
    threading.Thread(target=inbox.fill, args=(input_stream or open(0, "rb", closefd=False),), daemon=True).start()
    return run(Server(output_stream or sys.stdout.buffer), inbox)


def run(server, inbox):
    """Handle the messages of inbox until the client ends the session; the exit status.

    Prefer collection between messages. A busy session also enforces a
    hard bound on analyses between full collections."""
    from crank_lang.incremental.program_join import session_request
    server.edit_waiting, server.superseded = inbox.edit_waiting, inbox.superseded
    server.open_followup = inbox.open_followup
    with session_request():
        try: return _run(server, inbox)
        finally:
            if server.young_at or server.deferred_young or server.reopen_due: server.collect()


def _can_defer_for_change(server, message):
    # This is only a scheduling hint. Malformed requests still go through
    # handle() and its normal error reporting.
    params = message.get("params")
    document = params.get("textDocument") if isinstance(params, dict) else None
    if (server.last_edited is None or not isinstance(document, dict)
            or document.get("uri") != uri_from_path(server.last_edited)):
        return False
    if server.uncollected < 2 * _COLLECT_AFTER:
        return True
    # Workspace navigation can use a second soft budget. Only share the
    # idle pass with a likely undo if a full soft budget still fits before
    # the hard limit. A collision affects scheduling alone.
    if server.before_edit is None or server.uncollected + _COLLECT_AFTER >= _COLLECT_LATEST:
        return False
    changes = params.get("contentChanges")
    if (not isinstance(changes, list) or len(changes) != 1
            or not isinstance(changes[0], dict) or "range" in changes[0]):
        return False
    text = changes[0].get("text")
    length, fingerprint = server.before_edit
    return isinstance(text, str) and len(text) == length and hash(text) == fingerprint


def _resident_open(server, message):
    """Scheduling hint only. The handler still validates the entire project."""
    if (server.unchecked or server.uncollected + _COLLECT_AFTER >= _COLLECT_LATEST
            or not isinstance(message, dict) or message.get("method") != "textDocument/didOpen"
            or "cancelled" in message):
        return False
    params = message.get("params")
    document = params.get("textDocument") if isinstance(params, dict) else None
    if not isinstance(document, dict) or not isinstance(document.get("text"), str):
        return False
    uri = document.get("uri")
    if not isinstance(uri, str): return False
    return any(source == document["text"] and str(file) not in server.documents and file.as_uri() == uri
               for store, _ in server.stores.held.values() if store.modules_checked
               for file, source in store.sources.items())


def _idle(server, inbox):
    """Finish what the next request may need, until a message arrives that makes it useless."""
    previous = inbox.current
    inbox.current = None
    # A queued edit can be ignored (project settings) or malformed. Never
    # leave earlier valid changes waiting for a notification that won't come.
    if server.unchecked and not inbox.messages:
        try: server._check_edits()
        except Exception: pass  # same failure policy as a didChange notification
    if (server.uncollected >= _COLLECT_LATEST
            or (server.young_at and isinstance(previous, dict) and previous.get("method") == "textDocument/didClose")):
        server.collect()
    # A client may be waiting for diagnostics before asking for a single
    # definition. Give it the existing quiet interval to send that request
    # before starting a full index. Incoming messages wake quiet immediately.
    if not inbox.messages and inbox.quiet(_REST):
        server.before_edit = None
        if (server.collection_due or server.reopen_due or server.young_at or server.deferred_young
                or (server.navigation_peer and server.uncollected >= _COLLECT_AFTER)):
            server.collect()
        server.finish_analyses(lambda: bool(inbox.messages))
    # A private edit can use up the soft budget just before the client
    # asks for references and definition. Allow that pair, in either
    # order, without collecting between the diagnostics and the answers.
    # count_garbage still enforces the hard limit during a workspace scan.
    message = inbox.messages[0] if inbox.messages else None
    if server.collection_due:
        # A definition can answer from a workspace scan without collecting.
        # Let an immediate reopen of a checked source share that idle pass.
        # Never renew it, even when navigation needs no further analysis.
        if _resident_open(server, message):
            server.collection_due, server.reopen_due = False, True
            return
        server.collect()
    if (server.uncollected < _COLLECT_LATEST and not server.unchecked
            and isinstance(message, dict) and "cancelled" not in message and "id" in message
            and isinstance(previous, dict) and "cancelled" not in previous):
        method = message.get("method")
        before = previous.get("method")
        if server.navigation_peer and method == server.navigation_peer and before != method: return
        if ((before == "textDocument/didChange" or (server.reopen_due and before == "textDocument/didOpen"))
                and isinstance(method, str) and method in _NAVIGATION_PEER):
            server.navigation_peer = _NAVIGATION_PEER[method]
            return
    if server.reopen_due:
        server.collect()
    if server.navigation_peer:
        server.navigation_peer = None
        if server.uncollected - server.young_at >= _COLLECT_AFTER:
            if (server.uncollected < _COLLECT_LATEST and not server.unchecked
                    and isinstance(message, dict) and "cancelled" not in message and message.get("method") == "textDocument/didChange"
                    and isinstance(previous, dict) and "cancelled" not in previous):
                # With automatic GC off, the first young generation still
                # can contain much of the open project. An immediate edit of
                # the same file (often undo) can share one idle collection
                # with its navigation instead of scanning that graph twice.
                # Never renew this allowance or forgive any analysis debt.
                if (not server.young_at and not server.deferred_young
                        and _can_defer_for_change(server, message)):
                    server.deferred_young = True
                    return
                gc.collect(0)
                server.before_edit = None
                server.deferred_young = False
                server.young_at = server.uncollected
            else:
                server.collect()
    # A references scan can cross the collection bound just before a
    # follow-up lookup that only reads its index. Let one such request
    # through, collecting before its first analysis or upon the next idle
    # boundary. Never delay collection for pending edits or a workspace scan.
    if server.uncollected - server.young_at >= _COLLECT_AFTER or server.uncollected and not inbox.messages:
        if (not server.unchecked and isinstance(message, dict) and "cancelled" not in message
                and message.get("method") in ("textDocument/definition", "textDocument/prepareRename",
                                               "textDocument/documentHighlight")):
            server.collection_due = True
        else:
            server.collect()


def _run(server, inbox):
    while True:
        _idle(server, inbox)
        message = inbox.take()
        if message is None:
            return 1
        if isinstance(message, Exception):
            raise message
        if message.get("method") == "exit":
            return 0 if server.shutdown_requested else 1
        try:
            if "cancelled" in message: raise Superseded
            result = server.handle(message)
        except Superseded:
            server.send({"jsonrpc": "2.0", "id": message["id"],
                         "error": {"code": _REQUEST_CANCELLED, "message": "cancelled by the client"}})
            continue
        except Exception as error:   # A failed request must not end the session.
            if "id" in message:
                server.send({"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32603, "message": f"{type(error).__name__}: {error}"}})
            continue
        if "id" in message:
            server.send({"jsonrpc": "2.0", "id": message["id"], "result": result})


if __name__ == "__main__":
    raise SystemExit(serve())
