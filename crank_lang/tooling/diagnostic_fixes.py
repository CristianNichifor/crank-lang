"""One checked, revision-bound editor edit for an ordinary JSON file check."""
import hashlib
import io
from pathlib import Path

from crank_lang.frontend.frontend import Fault, lex
from crank_lang.frontend.target_files import file_target


_SUPPORTED = {"E101", "E103", "E107", "E110", "E111", "E151", "E160", "E170", "E228", "E295", "E360", "E714"}


def attach_fix(args, result, source):
    """Leave the original report alone unless there is a unique verified edit."""
    if len(result["issues"]) != 1 or len(result["diagnostics"]) != 1:
        return
    issue = result["issues"][0]
    if issue.get("code") not in _SUPPORTED or any(getattr(args, name, None) for name in (
            "target", "strict_unsafe", "check_items", "explain_generics", "budgets", "collection", "unlocked")):
        return
    try:
        entry = Path(args.file).resolve()
        raw = entry.read_bytes()
        if raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") != source:
            return
        fix = _checked_edit(entry, source, issue)
        if fix and entry.read_bytes() == raw:
            fix["revision"] = hashlib.sha256(raw).hexdigest()
            result["issues"] = [{**issue, "fix": fix}]
    except (Fault, OSError, ValueError, RecursionError):
        # The input or its imports can disappear or become unreadable during analysis.
        return


def _name_typo(source, diagnostic, start, end, replacement):
    """The hinted name is one typo from the unknown one and no other name in the file is."""
    from .lsp_field import _one_typo
    from .lsp_server import _SUGGESTION, short_name

    token, old = diagnostic.token, source[start:end]
    suggestion = _SUGGESTION.fullmatch(diagnostic.hint or "")
    if (not suggestion or short_name(suggestion.group(1)) != replacement
            or (token.start, token.end, token.text) != (start, end, old)
            or not diagnostic.message.startswith(("Unknown name ", "Unknown function "))
            or not _one_typo(old, replacement)):
        return False
    tokens, faults = lex(source)
    if faults or not any(t.kind == "id" and (t.start, t.end) == (start, end) for t in tokens):
        return False
    # The hint names the closest spelling only. Another equally close name is a second repair.
    return not any(t.kind == "id" and t.text != replacement and _one_typo(old, t.text) for t in tokens)


def _checked_edit(entry, source, issue):
    from .lsp_server import Server

    path, uri = str(entry), entry.as_uri()

    class FixServer(Server):
        # The editor already rechecks each candidate. Require that exact successful
        # overlay instead of running the checker a third time or trusting hint text.
        verified = None

        def analyse_overlay(self, path, overlay, *, check_ownership=True):
            checked = super().analyse_overlay(path, overlay, check_ownership=check_ownership)
            if (check_ownership and checked is not None and not any(checked.grouped.values())
                    and checked.sources == {**self.analyses[path].sources, **overlay}):
                self.verified = overlay.copy()
            return checked

    server = FixServer(io.BytesIO())
    server.documents[path] = source
    analysis = server.analyse(path, check_ownership=True)
    diagnostics = analysis.grouped.get(path, ())
    if (len(diagnostics) != 1 or diagnostics[0].issue() != issue
            or any(file_target(name) for name in analysis.sources)):
        return
    lines = server.lines_of(analysis, path)
    current = server._diagnostic(lines, diagnostics[0], analysis)
    actions = server.code_actions({
        "textDocument": {"uri": uri}, "range": current["range"],
        "context": {"diagnostics": [current], "only": ["quickfix"]},
    })
    if len(actions) != 1 or actions[0].get("kind") != "quickfix":
        return
    action = actions[0]
    changes = action.get("edit", {}).get("changes", {})
    if set(changes) != {uri} or len(changes[uri]) != 1:
        return
    edit = changes[uri][0]
    start, end = (lines.offset(edit["range"][key], server.encoding) for key in ("start", "end"))
    replacement = edit["newText"]
    if server._range(lines, start, end) != edit["range"] or source[start:end] == replacement:
        return
    edited = source[:start] + replacement + source[end:]
    if diagnostics[0].code == "E101":
        # The editor offers the hinted spelling without a recheck. Check it here.
        if not _name_typo(source, diagnostics[0], start, end, replacement):
            return
        server.verified = None
        server.analyse_overlay(path, {**server.documents, path: edited})
    if server.verified != {path: edited}:
        return
    return {"title": action["title"], "file": path, "start": start, "end": end,
            "expected": source[start:end], "replacement": replacement}
