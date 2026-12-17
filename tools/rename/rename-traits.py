#!/usr/bin/env python3
"""Rename the trait group to the owner-approved final names (docs/design/final-syntax.md).

Eq -> Equal (method eq -> equal), assert_eq -> assert_equal, Ord -> Ordered,
Iter -> Iterable, IterMut -> MutableIterable. Re-runnable: applying it twice
changes nothing. Run from anywhere: python3 tools/rename/rename-traits.py
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SUFFIXES = {".crk", ".py", ".md", ".c", ".h", ".json", ".toml", ".txt"}
SKIP_PREFIXES = ("docs/history/", "tools/rename/",
                 # These two record the old-to-new mapping itself.
                 "docs/design/final-syntax.md", "docs/design/core-depth-design.md")

# A name boundary: not inside a longer identifier, except after the "__" that
# joins a module to a mangled name (walk__Iter).
def name(word):
    return re.compile(r"(?:(?<![\w])|(?<=__))" + word + r"(?![\w])")

MANGLED = r"(?=__[A-Za-z])"
TRAITS = [
    (re.compile(r"\bIterMut" + MANGLED), "MutableIterable"),
    (re.compile(r"\bIter" + MANGLED), "Iterable"),
    (re.compile(r"\bEq" + MANGLED), "Equal"),
    (re.compile(r"\bOrd" + MANGLED), "Ordered"),
    (name("IterMut"), "MutableIterable"),
    (name("Iter"), "Iterable"),
    # Python's ast.Eq is the comparison operator, not the trait.
    (re.compile(r"(?<!ast\.)" + name("Eq").pattern), "Equal"),
    (name("Ord"), "Ordered"),
    (re.compile(r"\bassert_eq\b"), "assert_equal"),
]
# The Equal method. Wasm opcodes (i32.eq) and key-policy functions named eq
# are not the method, so only method-shaped uses change.
METHOD_EVERYWHERE = [
    (re.compile(r"\bEqual\.eq\b"), "Equal.equal"),
    # Mangled impl names: Equal__Uid__eq, Equal__eq.
    (re.compile(r"\b(Equal__(?:\w+?__)?)eq\b"), r"\1equal"),
    (re.compile(r"\bfn eq\("), "fn equal("),
]
METHOD_CRANK = [
    (re.compile(r"(?<=[\w)\]])\.eq\("), ".equal("),
]


def tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    for line in out.splitlines():
        path = Path(line)
        if path.suffix in SUFFIXES and not line.startswith(SKIP_PREFIXES):
            yield path


def rewrite(text, suffix):
    for pattern, new in TRAITS + METHOD_EVERYWHERE:
        text = pattern.sub(new, text)
    if suffix in {".crk", ".py", ".md"}:
        for pattern, new in METHOD_CRANK:
            text = pattern.sub(new, text)
    return text


def main():
    changed = 0
    for path in tracked():
        full = ROOT / path
        try:
            old = full.read_text()
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        new = rewrite(old, path.suffix)
        if new != old:
            full.write_text(new)
            changed += 1
            print(path)
    print(f"{changed} files changed", file=sys.stderr)


if __name__ == "__main__":
    main()
