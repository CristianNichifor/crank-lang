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
    """(kept, proven, emitted): {(file, line, col): (kind, missing fact)}, the count of sites with no
    check, and the count of checks in the emitted C (each copy of a generic function has its own)."""
    from crank_lang.backends.c.backend import CBackend

    seen, written = set(), set()

    class Recorder(CBackend):
        def place(self, n):
            if n.kind == "index": seen.add(_position(n))
            return super().place(n)

        def stmt(self, n, file_pair=None):
            if n.kind == "assign":
                target = n.children[0]
                while target.kind in {"member", "index"}:
                    if target.kind == "index": written.add(id(target))
                    target = target.children[0]
            return super().stmt(n, file_pair=file_pair)

    emitter.__class__ = Recorder
    emitter.kept_checks = []
    emitter.generate()
    kept = {}
    for node, missing in emitter.kept_checks:
        access = "write" if id(node) in written else "read"
        kept.setdefault(_position(node), (f"{emitter.ty(node.children[0]).name} {access}", missing))
    return kept, len(seen - set(kept)), len(emitter.kept_checks)


def _position(node):
    token = node.token
    return token.file, token.line, token.col


def _shown(file):
    """The path as diagnostics would name it: relative when it lies below the working directory."""
    relative = os.path.relpath(file)
    return file if relative.startswith("..") else relative


def bounds_report(path, *, as_json=False, target="native"):
    """Print the kept bounds checks of the program at path; return the exit status."""
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.modules import _compile_path_owned
    checker, diagnostics, _ = _compile_path_owned(path, target=target)
    checker.include_tests = False
    if diagnostics:
        from pathlib import Path
        source = Path(path).read_text()
        for diagnostic in diagnostics: print(diagnostic.render(source, str(path)), file=sys.stderr)
        return 1
    kept, proven, emitted = _sites(CBackend(checker, _owned_lowering=True))
    rows = [{"file": _shown(file or str(path)), "line": line, "column": col, "kind": kind, "missing": missing}
            for (file, line, col), (kind, missing) in sorted(kept.items())]
    if as_json:
        print(json.dumps({"schema": SCHEMA, "version": 1, "kept": len(rows), "proven": proven, "emitted": emitted, "checks": rows},
                         indent=2, sort_keys=True))
        return 0
    for row in rows:
        print(f"{row['file']}:{row['line']}:{row['column']}: {row['kind']}: {row['missing']}")
    print(f"{len(rows)} bounds checks kept ({emitted} in the emitted C), {proven} removed")
    return 0
