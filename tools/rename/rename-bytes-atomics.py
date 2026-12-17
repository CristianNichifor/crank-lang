#!/usr/bin/env python3
"""Rename the byte and atomics names to the approved final names.

Re-runnable: every rule maps an old spelling to a new one that the rule no
longer matches, so a second run changes nothing. Run from anywhere:

    python3 tools/rename/rename-bytes-atomics.py [--dry-run]

Scope (docs/design/final-syntax.md): ByteBuf -> ByteBuilder,
core:bytebuf -> core:byte_builder (bytebuf_* builtins -> byte_builder_*),
config Span and bytes.Part -> bytes.ByteRange, atomic Cell -> AtomicCell,
Order -> MemoryOrder, seq_cst -> sequentially_consistent,
acq_rel -> acquire_release, load_le/store_le -> load_little_endian/
store_little_endian. History (docs/history) and recorded benchmark results
stay as they were measured.
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
SUFFIXES = {".crk", ".py", ".md", ".c", ".h", ".json", ".toml", ".txt", ".hpp", ".yml", ".yaml"}
SKIP = (re.compile(r"^docs/history/"), re.compile(r"^benchmarks/.*/results/"), re.compile(r"^tools/rename/"),
        # These two record the old-to-new mapping itself.
        re.compile(r"^docs/design/(final-syntax|core-depth-design)\.md$"),
        re.compile(r"^\.worktrees/"))

# Applied everywhere, in order.
RULES = [
    # Hyphenated file names (tests, examples, docs) take hyphens; the module keeps core/byte_builder.crk.
    (r"\bbytebuf(?=-|\.md\b)", "byte-builder"),
    (r"\bpass/bytebuf\.crk\b", "pass/byte-builder.crk"),
    (r"-bytebuf\b", "-byte-builder"),
    (r"ByteBuf", "ByteBuilder"),
    (r"BYTEBUF", "BYTE_BUILDER"),
    (r"bytebuf", "byte_builder"),
    (r"\bseq_cst\b", "sequentially_consistent"),
    (r"\bacq_rel\b", "acquire_release"),
    (r"\bload_le\b", "load_little_endian"),
    (r"\bstore_le\b", "store_little_endian"),
    (r"\batomic\.Cell\b", "atomic.AtomicCell"),
    (r"\batomic\.Order\b", "atomic.MemoryOrder"),
    (r"(?<![\w.])Order\.(relaxed|sequentially_consistent|acquire_release|acquire|release|\{)", r"MemoryOrder.\1"),
    (r"\bbytes\.Part\b", "bytes.ByteRange"),
]
# Code spans naming the atomics types in their own design notes.
ATOMIC_DOC_RULES = [(r"(?<=\x60)((?:ref |mut )?)Cell\b", r"\1AtomicCell"), (r"(?<=\x60)Order\b", "MemoryOrder")]
# Whole-word renames inside one file only.
FILE_RULES = {
    "base/atomic.crk": [(r"\bCell\b", "AtomicCell"), (r"\bOrder\b", "MemoryOrder")],
    "core/bytes.crk": [(r"\bPart\b", "ByteRange")],
    # A local named bytes would shadow the core:bytes import the shared ByteRange needs.
    "core/config_hashed.crk": [(r"\bmut bytes = try buffer", "mut joined = try buffer"), (r"(?<![\w.])bytes\[", "joined["),
                               (r"\breturn move bytes\b", "return move joined")],
    "tests/test_atomics.py": [(r'for order in \("relaxed", "acquire", "release", "acquire_release", "sequentially_consistent"\):\n'
                               r'(\s+)self\.assertIn\(f"__ATOMIC_\{order\.upper\(\)\}", source\)',
                               r'for order in ("RELAXED", "ACQUIRE", "RELEASE", "ACQ_REL", "SEQ_CST"):\n\1self.assertIn(f"__ATOMIC_{order}", source)')],
    "docs/design/atomics-design.md": ATOMIC_DOC_RULES,
    "docs/design/shared-atomics-design.md": ATOMIC_DOC_RULES,
    "docs/status/language-gaps.md": ATOMIC_DOC_RULES,
    "SPEC.md": [(r"takes \x60ref Cell\(T\)\x60", "takes \x60ref AtomicCell(T)\x60")],
    "crank_lang/frontend/frontend.py": [(r'"\(\^\|_\)Order\$"', '"(^|_)MemoryOrder$"'),
                                        (r'"\(\^\|_\)Cell\$"', '"(^|_)AtomicCell$"'),
                                        (r"constant Order member", "constant MemoryOrder member")],
}
# The config modules each had a private Span; they share bytes.ByteRange now.
CONFIG_MODULES = ("core/config.crk", "core/config_hashed.crk", "core/config_arena.crk")


def tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    return [p for p in out.splitlines() if not any(s.search(p) for s in SKIP)]


def rewrite_config(text):
    if not re.search(r"\bSpan\b", text): return text
    text = re.sub(r"^type Span \{ ?start: usize, end: usize ?\}\n\n?", "", text, flags=re.M)
    text = re.sub(r"\bSpan\b", "bytes.ByteRange", text)
    if 'import "core:bytes"\n' not in text:
        imports = re.findall(r'^import "[^"]+"\n', text, flags=re.M)
        wanted = sorted(set(imports) | {'import "core:bytes"\n'})
        first = text.index(imports[0])
        last = text.index(imports[-1]) + len(imports[-1])
        text = text[:first] + "".join(wanted) + text[last:]
    return text


def main():
    dry = "--dry-run" in sys.argv
    changed = []
    for rel in tracked():
        path = ROOT / rel
        if path.suffix not in SUFFIXES or not path.is_file(): continue
        old = path.read_text(encoding="utf-8", errors="surrogateescape")
        new = old
        for pattern, repl in RULES + FILE_RULES.get(rel, []):
            new = re.sub(pattern, repl, new)
        if rel in CONFIG_MODULES: new = rewrite_config(new)
        if new != old:
            changed.append(rel)
            if not dry: path.write_text(new, encoding="utf-8", errors="surrogateescape")
    # History keeps its names; only links to moved files follow them.
    for rel in subprocess.run(["git", "ls-files", "docs/history"], cwd=ROOT, check=True, capture_output=True,
                              text=True).stdout.splitlines():
        path = ROOT / rel
        old = path.read_text(encoding="utf-8")
        new = re.sub(r"reference/bytebuf\.md", "reference/byte-builder.md", old)
        if new != old:
            changed.append(rel)
            if not dry: path.write_text(new, encoding="utf-8")
    moved = []
    for rel in tracked():
        name = rel.rsplit("/", 1)[-1]
        if "bytebuf" in name:
            hyphen = rel != "core/bytebuf.crk" and not name.endswith(".py")
            target = rel[: len(rel) - len(name)] + name.replace("bytebuf", "byte-builder" if hyphen else "byte_builder")
            moved.append((rel, target))
            if not dry: subprocess.run(["git", "mv", rel, target], cwd=ROOT, check=True)
    for rel in changed: print("edit", rel)
    for rel, target in moved: print("move", rel, "->", target)


if __name__ == "__main__":
    main()
