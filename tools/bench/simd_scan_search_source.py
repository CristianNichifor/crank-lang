"""Prepare isolated copies of the real search CLI, changing its LF counter or substring filter."""
from pathlib import Path
import shutil

from crank_lang.frontend.lockfile import lock_command


ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "applications/search"
SOURCE = ROOT / "benchmarks/simd-scan/search.crk"
CALLS = {
    "word": "word(text)",
    "simd128": "single(16, 0, text)",
    "grouped256": "grouped(0, text)",
    "logical64": "logical(0, text)",
    "mask128": "single(16, 1, text)",
    "mask256": "single(32, 1, text)",
    "mask_grouped256": "grouped(1, text)",
    "mask_logical64": "logical(1, text)",
}
FILTERS = {"find16": 16, "find32": 32}
ARMS = ("scalar", "word", "simd128", "simd256", "grouped256", "logical64",
        "mask128", "mask256", "mask_grouped256", "mask_logical64")
IMPORTS = b"""import "base:simd"
import "core:option"
import "core:simd_mask"
import "core:simd_slice"
"""
# Original count_newlines from #579, before the production SIMD change.
SCALAR = r"""pub fn count_newlines(text: []u8) -> u64 {
    mut lines: u64 = 0
    for byte in text { if byte == '\n' { lines += 1 } }
    return lines
}"""


def variant(source, arm):
    """Refuse source drift instead of silently timing the wrong implementation."""
    newline = b"\r\n" if b"\r\n" in source else b"\n"
    imports = IMPORTS.replace(b"\n", newline)
    header = SCALAR.splitlines()[0].encode()
    if source.count(header) != 1 or source.count(imports) != 1:
        raise ValueError("unexpected matching.find newline counter or imports")
    start = source.index(header)
    end = source.index(newline + b"}", start) + len(newline) + 1
    old = source[start:end]
    if (b"simd_slice.load(u8, 32, text, at)" not in old or b"simd_mask.count(simd_mask.equal(" not in old
            or not old.endswith(newline + b"    return lines" + newline + b"}")):
        raise ValueError("unexpected production SIMD counter")
    if arm in FILTERS:
        # Keep the application LF counter and its word + scalar search tail.
        cursor = b"    mut at = from" + newline
        if source.count(cursor) != 1 or source.index(cursor) >= start:
            raise ValueError("unexpected search cursor")
        width = FILTERS[arm]
        prefix = newline.join([
            f"    let prefix = scanner.first_blocks({width}, text, wanted, from)".encode()
            + b" catch scanner.Prefix { at: from, found: false }",
            b"    if prefix.found { return option.Option.Some(prefix.at) }",
            b"    mut at = prefix.at", b"",
        ])
        return source.replace(imports, imports + b'import "matching:scanner"' + newline).replace(cursor, prefix)
    if arm == "simd256":
        return source
    anchor = b'import "core:option"' + newline
    source = source.replace(imports, anchor)
    if arm == "scalar":
        return source.replace(old, SCALAR.encode().replace(b"\n", newline))
    # Failed loads are unreachable for the checked full blocks. A sentinel
    # cannot be a legitimate LF count, and fails the line-number oracle.
    call = "scanner." + CALLS[arm]
    if arm != "word":
        call += " catch return int.max_value(u64)"
    new = newline.join([header, f"    return {call}".encode(), b"}"])
    return source.replace(anchor, anchor + b'import "matching:scanner"' + newline).replace(old, new)


def prepare(root: Path) -> dict[str, Path]:
    """Preserve the application manifest and recompute pins for private matching trees."""
    root = root.resolve()
    original = (APP / "matching/find.crk").read_bytes()
    scanner = b"module matching.scanner\n\n" + SOURCE.read_bytes()
    projects = {}
    for arm in (*ARMS, *FILTERS):
        folder = root / arm / "applications/search"
        folder.mkdir(parents=True)
        for name in ("crank.toml", "main.crk", "options.crk"):
            shutil.copyfile(APP / name, folder / name)
        matching = folder / "matching"
        matching.mkdir()
        shutil.copyfile(APP / "matching/wildcard.crk", matching / "wildcard.crk")
        (matching / "find.crk").write_bytes(variant(original, arm))
        if arm in CALLS or arm in FILTERS:
            (matching / "scanner.crk").write_bytes(scanner)
        messages = []
        if lock_command(folder, out=messages.append):
            raise ValueError(f"{arm} search project lock failed: {messages}")
        projects[arm] = folder / "main.crk"
    return projects
