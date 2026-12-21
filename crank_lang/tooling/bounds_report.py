"""crank bounds: the element accesses whose bounds check the native build keeps.

The C emitter decides each access while it emits (CBackend.place, with the
facts of crank_lang/ir/bounds_facts.py); this report runs that emitter and
writes nothing but what it decided. An access in a generic function is one
site: it is kept when any of its copies keeps the check.
"""
import json
import os
import sys

SCHEMA = "crank.bounds_checks"


def _sites(emitter):
    """(kept, proven, emitted): {(file, line, col): (kind, reason ID, missing fact)}, the count of sites with no
    check, and the count of checks in the emitted C (each copy of a generic function has its own)."""
    from crank_lang.backends.c.backend import CBackend

    seen, written = set(), set()

    class Recorder(CBackend):
        def place(self, n):
            if n.kind == "index": seen.add(_position(n))
            return super().place(n)

        def stmt(self, n, **context):
            if n.kind == "assign":
                target = n.children[0]
                while target.kind in {"member", "index"}:
                    if target.kind == "index": written.add(id(target))
                    target = target.children[0]
            return super().stmt(n, **context)

    emitter.__class__ = Recorder
    emitter.kept_checks = []
    emitter.generate()
    kept = {}
    for node, reason, missing in emitter.kept_checks:
        access = "write" if id(node) in written else "read"
        kept.setdefault(_position(node), (f"{emitter.ty(node.children[0]).name} {access}", reason, missing))
    return kept, len(seen - set(kept)), len(emitter.kept_checks)


def _position(node):
    token = node.token
    return token.file, token.line, token.col


def _shown(file):
    """The path as diagnostics would name it: relative when it lies below the working directory."""
    try:
        relative = os.path.relpath(file)
    except ValueError:  # Windows cannot form a relative path across drives.
        return file
    return file if relative.startswith("..") else relative


# Keep the stable IDs independent of the legacy diagnostic wording.
_SUGGESTIONS = {
    "array_guard": "Check the index against the array size on every path to this access.",
    "view_guard": "Check the index against the current length after the last change to the index.",
    "literal_length": "Check that the length exceeds this constant index before accessing the element.",
    "subtraction_bounds": "Check both the lower bound before subtracting and the upper bound against the length.",
    "index_expression": "Compute the index once in a usize local, then check that local before indexing.",
    "index_alias": "Snapshot the index in an immutable local and guard the snapshot before using it.",
    "view_expression": "Bind the view once and check the index against that same view's length.",
    "view_length": "Check the length again after any operation that could resize or replace the view.",
    "view_alias": "Consider passing a slice to a helper that checks its length and indexes it without relending it.",
    "unsupported_base": "Keep the runtime check or use a slice if the operation permits it.",
}


def _bracket_ends(source):
    """Match nested subscripts once per file, ignoring brackets in comments and strings."""
    from crank_lang.frontend.frontend import lex
    stack, ends = [], {}
    for token in lex(source)[0]:
        if token.text == "[":
            stack.append((token.line, token.col))
        elif token.text == "]" and stack:
            ends[stack.pop()] = (token.line, token.col + 1)
    return ends


def _rows(kept, sources, path, explain):
    ends = {}
    for (file, line, col), (kind, reason, missing) in sorted(kept.items()):
        row = {"file": _shown(file or str(path)), "line": line, "column": col, "kind": kind, "missing": missing}
        if explain:
            if file not in ends:
                ends[file] = _bracket_ends(sources.get(file, ""))
            # A synthesized index can point to a token other than an opening bracket.
            end_line, end_col = ends[file].get((line, col), (line, col + 1))
            span = {"start": {"line": line, "column": col}, "end": {"line": end_line, "column": end_col}}
            row.update(reason_id=reason, span=span, suggestion=_SUGGESTIONS[reason])
        yield row


def bounds_report(path, *, as_json=False, target="native", explain=False):
    """Print the kept bounds checks of the program at path; return the exit status."""
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.modules import _compile_path_owned
    checker, diagnostics, sources = _compile_path_owned(path, target=target)
    checker.include_tests = False
    if diagnostics:
        from pathlib import Path
        source = Path(path).read_text()
        for diagnostic in diagnostics: print(diagnostic.render(source, str(path)), file=sys.stderr)
        return 1
    kept, proven, emitted = _sites(CBackend(checker, _owned_lowering=True))
    rows = list(_rows(kept, sources, path, explain))
    if as_json:
        print(json.dumps({"schema": SCHEMA, "version": 2 if explain else 1, "kept": len(rows), "proven": proven, "emitted": emitted, "checks": rows},
                         indent=2, sort_keys=True))
        return 0
    for row in rows:
        label = f"[{row['reason_id']}] " if explain else ""
        print(f"{row['file']}:{row['line']}:{row['column']}: {row['kind']}: {label}{row['missing']}")
        if explain:
            print(f"  {row['suggestion']}")
    print(f"{len(rows)} bounds checks kept ({emitted} in the emitted C), {proven} removed")
    return 0
