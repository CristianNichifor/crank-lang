"""Prepare isolated copies of the real search CLI, changing its LF counter only."""
from pathlib import Path
import shutil

from crank_lang.frontend.lockfile import lock_command


ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "applications/search"
SOURCE = ROOT / "benchmarks/simd-scan/search.crk"
CALLS = {
    "word": "word(text)",
    "simd128": "single(16, 0, text)",
    "simd256": "single(32, 0, text)",
    "grouped256": "grouped(0, text)",
    "logical64": "logical(0, text)",
    "mask128": "single(16, 1, text)",
    "mask256": "single(32, 1, text)",
    "mask_grouped256": "grouped(1, text)",
    "mask_logical64": "logical(1, text)",
}
ARMS = ("scalar", *CALLS)
SCALAR = r"""pub fn count_newlines(text: []u8) -> u64 {
    mut lines: u64 = 0
    for byte in text { if byte == '\n' { lines += 1 } }
    return lines
}"""


def variant(source, arm):
    """Refuse source drift instead of silently timing the wrong implementation."""
    newline = b"\r\n" if b"\r\n" in source else b"\n"
    old = SCALAR.encode().replace(b"\n", newline)
    anchor = b'import "core:option"'
    if source.count(old) != 1 or source.count(anchor) != 1:
        raise ValueError("unexpected matching.find newline counter or imports")
    if arm == "scalar":
        return source
    # Failed loads are unreachable for the checked full blocks. A sentinel
    # cannot be a legitimate LF count, and fails the line-number oracle.
    call = "scanner." + CALLS[arm]
    if arm != "word":
        call += " catch return int.max_value(u64)"
    new = newline.join([old.splitlines()[0], f"    return {call}".encode(), b"}"])
    return source.replace(anchor, anchor + newline + b'import "matching:scanner"').replace(old, new)


def prepare(root: Path) -> dict[str, Path]:
    """Preserve the application manifest and recompute pins for private matching trees."""
    root = root.resolve()
    original = (APP / "matching/find.crk").read_bytes()
    scanner = b"module matching.scanner\n\n" + SOURCE.read_bytes()
    projects = {}
    for arm in ARMS:
        folder = root / arm / "applications/search"
        folder.mkdir(parents=True)
        for name in ("crank.toml", "main.crk", "options.crk"):
            shutil.copyfile(APP / name, folder / name)
        matching = folder / "matching"
        matching.mkdir()
        shutil.copyfile(APP / "matching/wildcard.crk", matching / "wildcard.crk")
        (matching / "find.crk").write_bytes(variant(original, arm))
        if arm != "scalar":
            (matching / "scanner.crk").write_bytes(scanner)
        messages = []
        if lock_command(folder, out=messages.append):
            raise ValueError(f"{arm} search project lock failed: {messages}")
        projects[arm] = folder / "main.crk"
    return projects
