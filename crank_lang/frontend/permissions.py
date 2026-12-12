"""The [permissions] table of crank.toml: what each library of a program may touch.

Rules 2 and 3 of docs/design/enforced-effects-design.md. The table is read from
the nearest crank.toml at or above the entry file, the one that names the
collections. The check runs once, on the lowered program, so every backend
reports the same error, and it fails closed: whatever the analysis has no entry
for is refused.
"""
from dataclasses import dataclass
from pathlib import Path

from crank_lang.frontend.frontend import Fault

SECTION = "permissions"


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


def parse_permissions(entry, config, raw, token=None):
    """The table in raw, the bytes of the crank.toml that governs entry, or None without one. A bad table is E414."""
    import tomllib
    from crank_lang.frontend.modules import COLLECTION_ROOTS, named_collections
    from crank_lang.semantics.host_uses import NAMES

    def bad(message, hint="Write one line per library, for example codec = [\"files\"]."):
        raise Fault("E414", f"{config}: {message}", token, hint)

    try: document = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error: bad(str(error), "Fix crank.toml.")
    if SECTION not in document: return None
    table = document[SECTION]
    if not isinstance(table, dict): bad("[permissions] must map library names to lists")
    try: roots = named_collections(entry)
    except ValueError as error: bad(str(error), "Fix the [collections] section of crank.toml or the --collection flags.")
    limits = []
    for library, allowed in table.items():
        if library in COLLECTION_ROOTS:
            bad(f"{library}: takes no permissions", "What base: and core: do counts for the code that calls them.")
        if library not in roots:
            bad(f"unknown library {library} in [permissions]", "Known libraries: " + ", ".join(sorted(roots)) + ".")
        if not isinstance(allowed, list) or not all(type(name) is str for name in allowed):
            bad(f"permissions of {library} must be a list of names")
        for index, name in enumerate(allowed):
            if name not in NAMES: bad(f"unknown permission {name!r} for {library}", "Known permissions: " + ", ".join(NAMES) + ".")
            if name in allowed[:index]: bad(f"permission {name} is listed twice for {library}")
        limits.append((library, tuple(sorted(allowed))))
    return Permissions(str(config), tuple(sorted(limits)), tuple((name, str(root)) for name, root in roots.items()))


def enforce(ir, permissions, *, testing=False):
    """E410 when the code of a library reaches what its line does not allow."""
    for _, _, fault in refusals(ir, permissions, testing=testing): raise fault


def refusals(ir, permissions, *, testing=False):
    """(library, use, E410) for every use that the table does not allow."""
    from crank_lang.frontend.modules import PROJECT_COLLECTION, source_libraries
    from crank_lang.semantics.host_uses import UNKNOWN, compute_library_uses, display_chain
    libraries, limits = source_libraries(dict(permissions.roots)), dict(permissions.limits)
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
