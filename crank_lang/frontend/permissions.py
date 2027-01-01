"""The [permissions] table of crank.toml: what each library of a program may touch.

Rules 2 and 3 of docs/design/enforced-effects-design.md. The table is read from
the nearest crank.toml at or above the entry file, the one that names the
collections. The check runs once, on the lowered program, so every backend
reports the same error, and it fails closed: whatever the analysis has no entry
for is refused.
"""
from dataclasses import dataclass
import difflib
import re

from crank_lang.frontend.frontend import Fault, Token

SECTION = "permissions"
# Every table that the compiler reads from crank.toml.
TABLES = ("collections", "package", "workspace", "build", "target", "budgets", "resolution", SECTION)


@dataclass(frozen=True)
class Permissions:
    """One table together with the directories that decide which library owns a file."""
    config: str
    limits: tuple[tuple[str, tuple[str, ...]], ...]
    roots: tuple[tuple[str, str], ...]

    @property
    def identity(self):
        """Everything a cached result of the check depends on."""
        return repr((self.config, self.limits, self.roots))


def _place(config, lines, at, *, section=SECTION):
    """The token of a line number, or of the first line that names at as a table or, below the section, as a key."""
    if at is None: return None
    if not isinstance(at, int):
        name = re.escape(at)
        head = next((i for i, line in enumerate(lines) if re.match(rf"\s*\[+\s*{section}\b", line)), 0)
        keys = [i for i in range(head, len(lines)) if re.match(rf"""\s*["']?{name}["']?\s*=""", lines[i])]
        tables = [i for i, line in enumerate(lines) if re.match(rf"""\s*\[+\s*["']?{name}\b""", line)]
        at = (keys + tables if at not in TABLES else tables + keys or [0])[:1]
        at = at[0] + 1 if at else 1
    line = lines[at - 1] if 0 < at <= len(lines) else ""
    column = len(line) - len(line.lstrip())
    return Token("id", line.strip(), 0, 0, at, column + 1, file=str(config))


def config_bytes(config):
    from crank_lang.frontend.modules import ConfigError
    try: return config.read_bytes()
    except OSError as error:
        raise ConfigError(f"{config} cannot be read: {error.strerror}", "Make it readable, or remove it.") from None


def read_config(config, raw=None):
    """(lines, document) of a crank.toml, or ConfigError. raw replaces the bytes on disk."""
    import tomllib
    from crank_lang.frontend.modules import ConfigError
    try: text = (config_bytes(config) if raw is None else raw).decode("utf-8")
    except UnicodeDecodeError as error: raise ConfigError(f"{config}: {error}", "Fix crank.toml.") from None
    lines = text.split("\n")
    try: return lines, tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        found = re.search(r"at line (\d+)", str(error))
        raise ConfigError(f"{config}: {error}", "Fix crank.toml.",
                          _place(config, lines, int(found[1]) if found else len(lines))) from None


def transitive_resolution(document):
    """Only an explicit boolean in the entry manifest can enable graph resolution."""
    if "resolution" not in document: return False
    table = document["resolution"]
    if not isinstance(table, dict) or set(table) != {"transitive"} or type(table["transitive"]) is not bool:
        raise ValueError("[resolution] requires only transitive = true or false")
    return table["transitive"]


def build_tables(document):
    """Validate all defaults, including those for unselected targets."""
    from crank_lang.backends.shared.resource_profile import PROFILES, parse_memory_limit

    def settings(name, table):
        if not isinstance(table, dict):
            raise ValueError(f"[{name}] must be a table")
        allowed = {"profile", "memory-limit"}
        if name == "build":
            allowed.add("entry")
        for key in table:
            if key not in allowed:
                raise ValueError(f"unknown key {key} in [{name}]")
        result = dict(table)
        if "entry" in table:
            path = table["entry"]
            if (not isinstance(path, str) or not path.endswith(".crk")
                    or any(c in path for c in ("\\", ":", "\0"))
                    or any(part in ("", ".", "..") for part in path.split("/"))):
                raise ValueError("[build] entry must be a project-relative .crk file")
        if "profile" in table and table["profile"] not in PROFILES:
            raise ValueError(f"[{name}] profile must be one of {', '.join(PROFILES)}")
        if "memory-limit" in table:
            size = table["memory-limit"]
            if not isinstance(size, str) or not re.search(r"[A-Za-z]$", size):
                raise ValueError(f"[{name}] memory-limit requires units, for example 64MiB")
            result["memory-limit"] = parse_memory_limit(size)
        return result

    targets = document.get("target", {})
    if not isinstance(targets, dict) or set(targets) - {"native", "wasm", "both"}:
        raise ValueError("use [target.native], [target.wasm] or [target.both]")
    return (settings("build", document.get("build", {})),
            {key: settings("target." + key, table) for key, table in targets.items()})


def parse_permissions(entry, config, raw=None, token=None, *, roots=None, on_transitive=None,
                      resolve_transitive=None, loaded=None):
    """The table of config, the crank.toml that governs entry, or None without one; raw replaces the bytes on disk.
    E414 for a bad table and for a table that nothing reads, because a misspelled [permissions] would limit nothing."""
    from crank_lang.frontend.modules import COLLECTION_ROOTS, ConfigError, named_collections
    from crank_lang.semantics.host_uses import NAMES

    def bad(message, hint="Write one line per library, for example codec = [\"files\"].", at=None):
        raise Fault("E414", f"{config}: {message}", _place(config, lines, at) or token, hint)

    try: lines, document = loaded or read_config(config, raw)
    except ConfigError as error: raise error.fault(token) from None
    for name in document:
        if name not in TABLES:
            near = difflib.get_close_matches(name.lower(), TABLES, 1, 0.75)
            bad(f"unknown table {name}", f"Write [{near[0]}]." if near else "The tables are " + ", ".join(f"[{t}]" for t in TABLES[:-1]) + f" and [{TABLES[-1]}].", name)
    if "budgets" in document:
        from crank_lang.frontend.budgets import parse_budgets
        parse_budgets(config, lines, document)
    if "build" in document or "target" in document:
        try:
            build_tables(document)
        except ValueError as error:
            bad(str(error), "Check the project build settings.", "target" if "target" in str(error) else "build")
    if "workspace" in document:
        workspace = document["workspace"]
        hint = 'Write [workspace] with members = ["app", "tools/client"].'
        if not isinstance(workspace, dict) or set(workspace) != {"members"}:
            bad("[workspace] requires only members", hint, "workspace")
        members = workspace["members"]
        if not isinstance(members, list) or not members:
            bad("workspace.members must be a nonempty array", hint, "workspace")
        seen = set()
        for member in members:
            if (not isinstance(member, str) or any(c in member for c in ("\\", ":", "\0"))
                    or any(part in ("", ".", "..") for part in member.split("/"))):
                bad("workspace members must be relative paths below the root", hint, "workspace")
            if member in seen:
                bad(f"duplicate workspace member {member}", hint, "workspace")
            seen.add(member)
    if "package" in document:
        # Checked on every build, so a misspelled key is E800 also in a program that imports no named root.
        from crank_lang.frontend.lockfile import read_package
        read_package(config, loaded=(lines, document))
    try: transitive = transitive_resolution(document)
    except ValueError as error: bad(str(error), "Use transitive = true or false.", "resolution")
    if transitive:
        if on_transitive is not None: on_transitive()
        # Even a program without named imports must reject an invalid graph.
        if roots is None:
            try:
                roots = (resolve_transitive(document) if resolve_transitive is not None
                         else named_collections(entry, entry_document=document))
            except ConfigError as error: raise error.fault(_place(config, lines, "resolution") or token) from None
            except ValueError as error: bad(str(error), "Check the entry and dependency collection tables.", "resolution")
    if SECTION not in document: return None
    table = document[SECTION]
    if not isinstance(table, dict): bad("[permissions] must map library names to lists", at=SECTION)
    # A package preview can supply the already checked root table when
    # a pinned collection is being restored to an absent cache directory.
    if roots is None:
        try: roots = named_collections(entry)
        except ValueError as error: bad(str(error), "Fix the [collections] section of crank.toml or the --collection flags.", "collections")
    limits = []
    for library, allowed in table.items():
        if library in COLLECTION_ROOTS:
            bad(f"{library}: takes no permissions", "What base: and core: do counts for the code that calls them.", library)
        if library not in roots:
            bad(f"unknown library {library} in [permissions]", "Known libraries: " + ", ".join(sorted(roots)) + ".", library)
        if not isinstance(allowed, list) or not all(type(name) is str for name in allowed):
            bad(f"permissions of {library} must be a list of names", at=library)
        for index, name in enumerate(allowed):
            if name not in NAMES: bad(f"unknown permission {name!r} for {library}", "Known permissions: " + ", ".join(NAMES) + ".", library)
            if name in allowed[:index]: bad(f"permission {name} is listed twice for {library}", at=library)
        limits.append((library, tuple(sorted(allowed))))
    return Permissions(str(config), tuple(sorted(limits)), tuple((name, str(root)) for name, root in roots.items()))


def require_extern(permissions, what, name, library=None):
    """E410 for native code that is linked in for a library, or for project, that may not use extern.

    An object or a library runs code as it loads, without a call in the program."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION
    owner = library or PROJECT_COLLECTION
    listed = dict(permissions.limits) if permissions is not None else {owner: ("extern",)}
    if "extern" in listed.get(owner, ()): return
    from pathlib import Path
    config = Path(permissions.config)
    raise Fault("E410", (what if library else f"{what} {name}") + f" uses extern, which the permissions of {owner} do not allow",
                _place(config, read_config(config)[0], owner if owner in listed else SECTION),
                f'Add "extern" to {owner} in [permissions] of {config}, or '
                + (f"remove the imports that reach {owner}." if library else "link nothing."))


def enforce(ir, permissions, libraries, *, testing=False):
    """E410 when the code of a library reaches what its line does not allow."""
    for _, _, fault in refusals(ir, permissions, libraries, testing=testing): raise fault


def refusals(ir, permissions, libraries, *, testing=False):
    """(library, use, E410) for every use that the table does not allow."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION
    from crank_lang.semantics.host_uses import UNKNOWN, compute_library_uses, display_chain
    limits = dict(permissions.limits)
    for library, uses in compute_library_uses(ir, libraries).items():
        if testing and library == PROJECT_COLLECTION: continue
        allowed = limits.get(library)
        for use, (chain, node) in uses.items():
            if use in (allowed or ()): continue
            path = " -> ".join(display_chain(ir, libraries, chain))
            if use == UNKNOWN:
                yield library, use, Fault("E410", f"{library} reaches {chain[-1]}, which the permission check does not know; call chain: {path}",
                                          node.token, "No list can allow it. Remove the use, or the [permissions] table.")
                continue
            listed = ", ".join('"' + name + '"' for name in allowed or ())
            line = f"{library} has no line" if allowed is None else f"{library} = [{listed}] is set"
            yield library, use, Fault("E410", f"{library} uses {use}, which its permissions do not allow; call chain: {path}", node.token,
                                      f'{line} in [permissions] of {permissions.config}. Add "{use}" there, or remove the call.')
