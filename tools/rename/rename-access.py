#!/usr/bin/env python3
"""Rename the access and cleanup names to the owner-approved final syntax.

Drop/drop -> Cleanup/cleanup (trait, its method and module base:cleanup),
DirCap -> DirectoryAccess, FileCap -> FileAccess, AnywhereCap -> AnywhereAccess,
attenuate -> restrict. Re-runnable: run it again after other branches merge.

The IR node kind "drop" and the record attribute "drop" are compiler internals
for the destruction step, not the trait's name, so they stay.

Usage: python3 tools/rename/rename-access.py [repo root]
"""
import re
import subprocess
import sys
from pathlib import Path

SUFFIXES = {".crk", ".py", ".md", ".c", ".h", ".json", ".toml"}
SKIP_PARTS = {"history"}  # docs/history records what was, under its old names
SKIP_FILES = {"tools/rename/rename-access.py",
              # These two record the old-to-new mapping itself.
              "docs/design/final-syntax.md", "docs/design/core-depth-design.md"}

# Rust's own trait keeps its name where the docs compare with Rust.
PROTECT = ["Rust `Drop`", "`Drop::drop", "trait.Drop", "`Copy` and `Drop` exclusive"]

RULES = [
    (r"\bDirCap\b", "DirectoryAccess"),
    (r"\bFileCap\b", "FileAccess"),
    (r"\bAnywhereCap\b", "AnywhereAccess"),
    (r"\battenuate\b", "restrict"),
    (r"\bDrop\b", "Cleanup"),
    (r"\bCleanup\.drop\b", "Cleanup.cleanup"),
    (r"\bbase([:./])drop\b", r"base\1cleanup"),
    (r"\bdrop\.(?=(?:Cleanup|MustConsume)\b)", "cleanup."),
    (r"\bfn drop\(", "fn cleanup("),
    # Mangled impl names and method labels that tests pin.
    (r"\bdrop__Drop__(\w+?)__drop\b", r"cleanup__Cleanup__\1__cleanup"),
    (r"// drop: reaches", "// cleanup: reaches"),
    (r'\["drop", "middle", "main"\]', '["cleanup", "middle", "main"]'),
]

# The trait's method name inside the compiler, by exact line context.
PY_RULES = [
    (r'trait_methods", \{\}\)\.get\("drop"', 'trait_methods", {}).get("cleanup"'),
    (r'"drop" in getattr\(checker, "trait_methods"', '"cleanup" in getattr(checker, "trait_methods"'),
    (r'if "drop" in methods:', 'if "cleanup" in methods:'),
    (r'methods\["drop"\]', 'methods["cleanup"]'),
    (r'impl\[1\] == "drop"', 'impl[1] == "cleanup"'),
    (r'method == "drop"', 'method == "cleanup"'),
    (r'frozenset\(\{"atomic", "drop", "iter"\}\)', 'frozenset({"atomic", "cleanup", "iter"})'),
]


def rewrite(text, is_py):
    tokens = {}
    for i, phrase in enumerate(PROTECT):
        key = f"\x00{i}\x00"
        tokens[key] = phrase
        text = text.replace(phrase, key)
    for pattern, replacement in RULES + (PY_RULES if is_py else []):
        text = re.sub(pattern, replacement, text)
    for key, phrase in tokens.items():
        text = text.replace(key, phrase)
    return text


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    old, new = root / "base/drop.crk", root / "base/cleanup.crk"
    if old.exists():
        subprocess.run(["git", "-C", str(root), "mv", str(old), str(new)], check=True)
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True).stdout
    changed = 0
    for name in listed.decode().split("\0"):
        path = root / name
        if not name or path.suffix not in SUFFIXES or name in SKIP_FILES or SKIP_PARTS & set(Path(name).parts):
            continue
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        updated = rewrite(text, path.suffix == ".py")
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            changed += 1
    print(f"rename-access: {changed} files changed")


if __name__ == "__main__":
    main()
