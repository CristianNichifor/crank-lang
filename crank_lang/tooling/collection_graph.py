"""Read-only CLI report for local collection graphs."""
from pathlib import Path

from crank_lang.frontend.collection_graph import collection_graph, issues as graph_issues, validated_union
from crank_lang.frontend.modules import CONFIG_FILE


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

    issues = graph_issues(graph)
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
