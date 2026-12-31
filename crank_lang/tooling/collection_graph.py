"""The transitive graph of local [collections] mappings, read offline.

A build today reads one [collections] table: that of the crank.toml nearest the
entry file. collection_graph(entry) also follows each named root to the
crank.toml in that root, and from there to the roots it names, and reports what
one table for the whole program would hold. It only reads: nothing is fetched,
no file is written, and build resolution does not consult it.

Rules of the trace:

- One name has one canonical root. Manifests are read breadth first from the
  entry's, names in sorted order within a manifest, and the first declaration of
  a name binds it. So a name the entry's own crank.toml declares always wins,
  then the shortest chain, then the alphabetically first one.
- A later declaration of the same name with a different resolved directory is a
  Conflict. It keeps both origin chains. The losing root is not followed.
- The manifest of a root is the crank.toml directly in it. A root without one
  is a leaf: the crank.toml of a folder above it is not its manifest.
- A root is followed once, so cycles end (a names b and b names a, or a
  dependency that names the entry project). The walk is a queue, not recursion.
- Every table is read and checked by the readers the build uses (nearest_config,
  read_config and the collection table checks of crank_lang.frontend.modules).

Return type, CollectionGraph:

    config     Path | None            the entry's crank.toml, None without one
    project    Path                   resolved project directory
    roots      {name: Path}           canonical resolved root per name, in name order;
                                      names whose directory is missing are left out
    origins    {name: (Step, ...)}    the chain that bound each name, missing ones too
    edges      ((owner, name), ...)   owner declares name; owner is "project" for the
                                      entry's manifest, else the name the manifest's root
                                      was first reached by. Cycles show here.
    conflicts  (Conflict, ...)        name, root, chain (canonical), other_root, other_chain
    missing    (Missing, ...)         name, root, chain: a declared root that is not a directory
    invalid    (Invalid, ...)         config, chain, reason: a dependency manifest that cannot
                                      be read or breaks a rule of its table; it is not followed
    ok         bool                   no conflicts, nothing missing, nothing invalid

The origins mapping expands chains on demand. A chain is a tuple of
Step(config, name, root) from the entry's manifest to the
manifest that makes the declaration: chain[-1] is the declaration itself and
chain[:-1] is how its manifest was reached.

A fault in the entry's own crank.toml raises as named_collections does
(ConfigError or ValueError), except a missing directory, which is collected.
--collection flags are not applied: the graph describes the manifests on disk.
"""
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from crank_lang.frontend import modules
from crank_lang.frontend.modules import CONFIG_FILE, PROJECT_COLLECTION


class Step(NamedTuple):
    config: Path  # the crank.toml that declares name
    name: str
    root: Path  # resolved


class _Origins(Mapping):
    """Keep one parent link per binding. Expand only requested or diagnostic chains."""

    def __init__(self, links):
        self._links = links

    def __iter__(self):
        return iter(sorted(self._links))

    def __len__(self):
        return len(self._links)

    def __contains__(self, name):
        return name in self._links

    def __getitem__(self, name):
        steps = []
        while True:
            name, step = self._links[name]
            steps.append(step)
            # The table validator reserves project, so every link ends here.
            if name == PROJECT_COLLECTION:
                return tuple(reversed(steps))

    def __eq__(self, other):
        if isinstance(other, _Origins):
            return self._links == other._links
        return super().__eq__(other)


class Conflict(NamedTuple):
    name: str
    root: Path  # canonical
    chain: tuple
    other_root: Path
    other_chain: tuple


class Missing(NamedTuple):
    name: str
    root: Path
    chain: tuple


class Invalid(NamedTuple):
    config: Path
    chain: tuple  # how the manifest was reached
    reason: str


class CollectionGraph(NamedTuple):
    config: Path | None
    project: Path
    roots: dict
    origins: Mapping[str, tuple[Step, ...]]
    edges: tuple
    conflicts: tuple
    missing: tuple
    invalid: tuple

    @property
    def ok(self):
        return not (self.conflicts or self.missing or self.invalid)


def _table(config):
    """Return all resolved roots and the names of missing directories in one pass."""
    from crank_lang.frontend.permissions import read_config
    section = read_config(config)[1].get("collections", {})
    if not isinstance(section, dict) or not all(type(value) is str for value in section.values()):
        raise ValueError(f"{config}: [collections] must map names to directory strings")
    table = {name: config.parent / modules._collection_directory(name, section[name])
             for name in sorted(section)}
    gone = set()

    def record_missing(name, root):
        gone.add(name)
        return True

    roots = modules._checked_collection_table(table, pending_cache=record_missing)
    return roots, gone


def collection_graph(entry, seen=None):
    """The CollectionGraph of the program that entry starts: an entry file, or a project directory.

    seen caches the entry lookup only. Each walk probes dependencies afresh."""
    entry = Path(entry)
    if entry.is_dir(): entry = entry / CONFIG_FILE  # so that the directory's own manifest is the nearest
    seen = {} if seen is None else seen
    top = modules.nearest_config(entry, seen)
    project = (top.parent if top is not None else entry.absolute().parent).resolve()
    bound, edges, conflicts, missing, invalid = {}, [], [], [], []
    origins = _Origins(bound)
    followed, clashes = {project}, set()
    queue = deque([(top, PROJECT_COLLECTION)] if top is not None else [])
    while queue:
        config, owner = queue.popleft()
        try: roots, gone = _table(config)
        except ValueError as error:
            if owner == PROJECT_COLLECTION: raise
            invalid.append(Invalid(config, origins[owner], str(error)))
            continue
        for name, root in roots.items():  # validator returns names in sorted order
            edges.append((owner, name))
            step = Step(config, name, root)
            if name in bound:
                canonical = bound[name][1].root
                if canonical != root and (name, root) not in clashes:
                    clashes.add((name, root))
                    conflicts.append(Conflict(name, canonical, origins[name], root, (*origins[owner], step)))
                continue
            bound[name] = (owner, step)
            if name in gone:
                missing.append(Missing(name, root, origins[name]))
                continue
            if root in followed: continue
            followed.add(root)
            # A dependency owns only the manifest directly in its root.
            # Stop the nearest-config search before it lists an ancestor.
            boundary = {root.parent: None} if root != root.parent else {}
            try: below = modules.nearest_config(root / CONFIG_FILE, boundary)
            except ValueError as error:
                invalid.append(Invalid(root / CONFIG_FILE, origins[name], str(error)))
                continue
            if below is not None and below.parent.resolve() == root:
                queue.append((below, name))
    absent = {found.name for found in missing}
    return CollectionGraph(
        config=top, project=project,
        roots={name: bound[name][1].root for name in origins if name not in absent},
        origins=origins,
        edges=tuple(edges), conflicts=tuple(conflicts), missing=tuple(missing), invalid=tuple(invalid))


def _problems(graph):
    """Expose the declaring manifests without expanding every successful path."""
    def origin(chain):
        return [{"manifest": str(step.config), "name": step.name, "root": str(step.root)}
                for step in chain]

    for conflict in graph.conflicts:
        yield {"kind": "conflict", "chain": origin(conflict.chain),
               "other_chain": origin(conflict.other_chain)}
    for missing in graph.missing:
        yield {"kind": "missing", "chain": origin(missing.chain)}
    for invalid in graph.invalid:
        yield {"kind": "invalid", "chain": origin(invalid.chain),
               "manifest": str(invalid.config), "reason": invalid.reason}


def _trace(chain):
    return " -> ".join([PROJECT_COLLECTION, *(step.name for step in chain)])


def _issues(graph):
    issues = [f"conflicting roots for {c.name}: {_trace(c.chain)} = {c.root}, "
              f"{_trace(c.other_chain)} = {c.other_root}" for c in graph.conflicts]
    issues.extend(f"missing root for {_trace(m.chain)}: {m.root}" for m in graph.missing)
    issues.extend(f"{_trace(i.chain)}: {i.config}: {i.reason}" for i in graph.invalid)
    return issues


def validated_union(graph):
    """Check whether an offline trace can form one explicit collection table.

    The trace can report two aliases reached through different manifests.
    A flat table cannot represent them. Leave the implicit project binding
    to the caller, just as for one manifest's [collections] section.
    """
    if not graph.ok:
        raise ValueError("\n".join(_issues(graph)))
    owners = {}
    for name, root in graph.roots.items():
        if root in owners:
            first = graph.origins[owners[root]]
            second = graph.origins[name]
            raise ValueError(f"{_trace(first)} ({first[-1].config}) and "
                             f"{_trace(second)} ({second[-1].config}) name the same directory {root}")
        owners[root] = name
    return modules._checked_collection_table(graph.roots)


def graph_command(path, as_json=False, *, flags=None):
    """Report the local graph without resolving versions or publishing a lock."""
    import json
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.lockfile import plain
    entry = Path(path)
    try:
        if flags:
            raise ValueError("--graph reads manifests and cannot use --collection overrides")
        if not entry.exists():
            raise ValueError(f"no project or source at {entry}")
        graph = collection_graph(entry)
        if graph.config is None:
            raise ValueError(f"no {CONFIG_FILE} for {entry}")
    except (Fault, OSError, ValueError) as error:
        print(json.dumps({"ok": False, "diagnostics": [str(error)],
                          "problems": [{"kind": "entry", "reason": str(error)}]})
              if as_json else plain(str(error)))
        return 1

    issues = _issues(graph)
    if as_json:
        print(json.dumps({"ok": graph.ok, "manifest": str(graph.config),
                          "roots": {name: str(root) for name, root in graph.roots.items()},
                          "edges": graph.edges, "diagnostics": issues,
                          "problems": list(_problems(graph))}, sort_keys=True))
    else:
        print(plain(str(graph.config)))
        for owner, name in graph.edges:
            print(f"{owner} -> {name}")
        for name, root in graph.roots.items():
            print(plain(f"{name} = {root}"))
        for issue in issues:
            print(plain(issue))
    return int(not graph.ok)
