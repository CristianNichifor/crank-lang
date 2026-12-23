"""Identify this toolchain offline: its source revision and the compiler digest of crank.lock.

An installed tree names its commit in REVISION (scripts/install.py). A Git
checkout names the commit of HEAD, read from the files under its own .git:
no Git process runs, no parent directory is searched and nothing is fetched.
A checkout can hold uncommitted changes, which neither value identifies.
"""
import json
from pathlib import Path
import re

SCHEMA = "crank.version"
SCHEMA_VERSION = 1
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REF = re.compile(r"refs/[A-Za-z0-9._/+@-]+")
_SMALL = 4096


def _line(path):
    """The first line of a small text file, or None when it cannot be read."""
    try:
        with open(path, "rb") as stream:
            data = stream.read(_SMALL)
        return data.decode("ascii").split("\n", 1)[0].strip()
    except (OSError, UnicodeDecodeError):
        return None


def _commit(text):
    return text if text is not None and _COMMIT.fullmatch(text) else None


def _packed(folder, ref):
    try:
        with open(folder / "packed-refs", "rb") as stream:
            for raw in stream:
                value, _, name = raw.decode("ascii", errors="replace").strip().partition(" ")
                if name == ref:
                    return _commit(value)
    except OSError:
        pass
    return None


def _checkout_commit(root):
    """The commit that HEAD names in the Git directory of root, without running Git."""
    marker = root / ".git"
    folder = marker
    if not marker.is_dir():
        pointer = _line(marker)
        if pointer is None or not pointer.startswith("gitdir: "):
            return None
        folder = root / pointer[len("gitdir: "):]
    head = _line(folder / "HEAD")
    if head is None or not head.startswith("ref: "):
        return _commit(head)
    ref = head[len("ref: "):]
    if not _REF.fullmatch(ref) or ".." in ref:
        return None
    # A linked worktree keeps HEAD beside it and branch refs in the common directory.
    folders = [folder]
    common = _line(folder / "commondir")
    if common:
        folders.append(folder / common)
    for candidate in folders:
        found = _commit(_line(candidate / ref))
        if found is not None:
            return found
    for candidate in folders:
        found = _packed(candidate, ref)
        if found is not None:
            return found
    return None


def revision(root):
    """(commit or None, "checkout" | "install" | None) for the toolchain at root."""
    root = Path(root)
    if (root / ".git").exists():
        return _checkout_commit(root), "checkout"
    if (root / "REVISION").is_file():
        return _commit(_line(root / "REVISION")), "install"
    return None, None


def report(root):
    from crank_lang.frontend.lockfile import compiler_identity
    commit, source = revision(root)
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "release": None,
            "revision": commit, "source": source, "compiler": compiler_identity()}


def render(data):
    """Two lines. The second is the compiler line that crank lock writes."""
    from crank_lang.frontend.lockfile import _quote
    if data["revision"] is None:
        first = "crank revision unknown" + (f" ({data['source']})" if data["source"] else "")
    else:
        first = f"crank revision {data['revision']} ({data['source']})"
    return f"{first}\ncompiler = {_quote(data['compiler'])}"


def version_command(root, *, as_json=False):
    data = report(root)
    print(json.dumps(data, sort_keys=True) if as_json else render(data))
    return 0
