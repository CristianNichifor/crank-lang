"""crank fix permissions: write the [permissions] table that a program needs today.

The table lists what each library reaches now, so the program still compiles and
the owner deletes what should not be there. An existing table is never changed.
"""
import difflib
import json
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import CONFIG_FILE, compile_path, module_owners, named_collections, nearest_config, source_libraries

HEADER = '# What each library may touch (SPEC.md, "Permissions per library"). Delete what should not be there.\n'


class Refusal(Exception): pass


def reached(entry):
    """library -> the permissions its code needs when entry is the program, every library of the build included."""
    from crank_lang.ir.ir import lower
    from crank_lang.semantics.host_uses import UNKNOWN, compute_library_uses
    _, checker, diagnostics, _ = compile_path(entry)
    if diagnostics: raise Refusal(f"does not compile ({diagnostics[0].code}: {diagnostics[0].message})")
    roots = named_collections(entry)
    for _, reason, _ in module_owners(*checker.module_imports, roots)[1]: raise Refusal(f"no library owns a module for certain: {reason}")
    uses = compute_library_uses(lower(checker), source_libraries(checker))
    for library, found in uses.items():
        if UNKNOWN in found: raise Refusal(f"{library} reaches {found[UNKNOWN][0][-1]}, which the permission check does not know")
    # Linked code runs as it loads, so a library with C inputs needs extern without a call too.
    links = {library.name for library in checker.c_inputs}
    return {library: {*uses.get(library, ()), *(("extern",) if library in links else ())} for library in roots}


def table(limits):
    from crank_lang.semantics.host_uses import NAMES
    lines = [HEADER, "[permissions]\n"]
    for library in sorted(limits, key=lambda name: (name != "project", name)):
        key = library if re.fullmatch(r"[A-Za-z0-9_-]+", library) else json.dumps(library)
        lines.append(f"{key} = {json.dumps([name for name in NAMES if name in limits[library]])}\n")
    return "".join(lines)


def extended(config, entries):
    """(old bytes, new bytes) of one crank.toml that governs the entry files."""
    from crank_lang.frontend.permissions import parse_permissions
    old = config.read_bytes() if config.is_file() else b""
    if parse_permissions(entries[0], config, old) is not None: return old, old
    limits = {}
    for entry in entries:
        for library, uses in reached(entry).items(): limits.setdefault(library, set()).update(uses)
    gap = b"" if not old else b"\n" if old.endswith(b"\n") else b"\n\n"
    new = old + gap + table(limits).encode()
    parse_permissions(entries[0], config, new)  # E414 rather than a file that no longer compiles
    return old, new


def fix_permissions(paths, *, check=False, diff=False, out=print):
    """Exit status: 0 done, 1 tables to write (--check), 2 a program was refused and its crank.toml left unchanged."""
    if not paths: raise ValueError("the permissions rule needs the entry file of each program")
    programs = {}
    for path in paths:
        entry = Path(path).resolve()
        if not entry.is_file(): raise ValueError(f"the permissions rule takes entry files, and {path} is not a file")
        programs.setdefault(nearest_config(entry) or entry.parent / CONFIG_FILE, []).append(entry)
    pending = failed = 0
    for config, entries in programs.items():
        try: old, new = extended(config, entries)
        except (Refusal, Fault, OSError, ValueError) as error:
            failed += 1
            reason = f"{error.diagnostic.code}: {error.diagnostic.message}" if isinstance(error, Fault) else error
            out(f"refused: {config}: {reason}; file left unchanged")
            continue
        if new == old:
            out(f"unchanged: {config} has a [permissions] table")
            continue
        pending += 1
        if diff:
            out("".join(difflib.unified_diff(old.decode().splitlines(True), new.decode().splitlines(True), str(config), str(config))), end="")
        if check or diff: out(f"to write: {config}")
        else:
            config.write_bytes(new)
            out(f"written: {config}")
    return 2 if failed else 1 if check and pending else 0
