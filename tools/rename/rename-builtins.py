#!/usr/bin/env python3
"""Rename the flat buffer builtins and numeric trap codes to their final names.

buffer_push(...) becomes buffer.push(...) for every buffer_* builtin, and
test "..." traps R004 becomes test "..." traps index_out_of_bounds. Re-runnable:
a second run changes nothing, so it can be applied again after other pull
requests merge. In Python files only strings and comments change, so Python
identifiers such as a method named buffer_push stay as they are.

Usage: tools/rename/rename-builtins.py [ROOT]
"""
import io
import re
import sys
import tokenize
from pathlib import Path

BUFFER_OPERATIONS = ("append", "capacity", "extend", "fill", "grow", "pop", "push", "replace",
                     "reserve", "swap_remove", "swap", "truncate")
# A trap name per portable R-code; SPEC.md "Tests" holds the same table.
TRAP_NAMES = {
    "R002": "integer_overflow",
    "R004": "index_out_of_bounds",
    "R005": "division_by_zero",
    "R006": "wrong_variant",
    "R007": "invalid_shift",
    "R008": "negative_square_root",
    "R009": "identities_exhausted",
    "R010": "assertion_failed",
    "R011": "stack_overflow",
    "R030": "invalid_pointer",
    "R031": "pointer_out_of_bounds",
}
SUFFIXES = {".crk", ".py", ".md", ".c", ".h", ".json", ".toml"}
SKIPPED_DIRECTORIES = {".git", ".worktrees", "__pycache__", "node_modules"}
SKIPPED_PATHS = ("docs/history/", "tools/rename/",
                 # These two record the old-to-new mapping itself.
                 "docs/design/final-syntax.md", "docs/design/core-depth-design.md")

# Not after a dot or a word character: x.buffer_push and crank_buffer_push are other names.
BUFFER_PATTERN = re.compile(r"(?<![\w.])buffer_(" + "|".join(BUFFER_OPERATIONS) + r")\b")
TRAP_PATTERN = re.compile(r"\btraps(\s+)(" + "|".join(TRAP_NAMES) + r")\b")


def rename_text(text):
    text = BUFFER_PATTERN.sub(lambda m: "buffer." + m.group(1), text)
    return TRAP_PATTERN.sub(lambda m: "traps" + m.group(1) + TRAP_NAMES[m.group(2)], text)


def rename_python(text):
    """Rename inside string literals and comments only."""
    kinds = {tokenize.STRING, tokenize.COMMENT}
    if hasattr(tokenize, "FSTRING_MIDDLE"): kinds.add(tokenize.FSTRING_MIDDLE)
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines: offsets.append(offsets[-1] + len(line))
    spans = []
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        if token.type in kinds:
            spans.append((offsets[token.start[0] - 1] + token.start[1], offsets[token.end[0] - 1] + token.end[1]))
    out, last = [], 0
    for start, end in spans:
        out.append(text[last:start]); out.append(rename_text(text[start:end])); last = end
    out.append(text[last:])
    return "".join(out)


def files(root):
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in SKIPPED_DIRECTORIES for part in relative.parts): continue
        if relative.as_posix().startswith(SKIPPED_PATHS): continue
        if path.is_file() and path.suffix in SUFFIXES: yield path


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[2])
    changed = 0
    for path in files(root):
        try: text = path.read_text()
        except UnicodeDecodeError: continue
        renamed = rename_python(text) if path.suffix == ".py" else rename_text(text)
        if renamed != text:
            path.write_text(renamed); changed += 1
            print(path.relative_to(root))
    print(f"{changed} files changed", file=sys.stderr)


if __name__ == "__main__":
    main()
