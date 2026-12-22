"""Conservative, target-specific comparison of two checked Crank modules."""
import json
from pathlib import Path

from .module_api import _Declarations, _text, _without_bodies

LEVELS = ("unchanged", "additive", "review", "breaking")


def _surface(path, interface, declared):
    # The canonical interface deliberately maps both pub and export to pub.
    # Recover the original spelling so dropping an export is visible to hosts.
    source = Path(path).read_text()
    parser = _Declarations(source)
    parser.program()
    public = {}
    for node, tokens in parser.spans:
        if tokens[0].text in {"pub", "export"}:
            signature = _without_bodies(tokens)
            public[node.value] = (_text(source, signature), [t.text for t in signature])
    items = interface.document(declared)["items"]
    surface = {}
    for name in set(public) | set(items):
        item = items.get(name, {})
        declaration = item.get("declared", {})
        access = declaration.get("access", "pub")
        signature, words = public.get(name, (None, []))
        if words[:1] == ["export"]:
            access = "export"
        elif words[:4] == ["pub", "(", "package", ")"]:
            access = "package"
        groups = dict(item.get("hash", {}))
        # Traits lower to separate dispatchers. Adding a required method
        # changes the trait even if every previous dispatcher is unchanged.
        if words and not item:
            groups["declared"] = words
        if interface.may_effects is not None and name in interface.may_effects:
            groups["inferred_effects"] = interface.may_effects[name]
        surface[name] = (access, signature, groups)
    return surface


def _changes(before, after):
    for name in sorted(before.keys() | after.keys()):
        old, previous, left = before.get(name, (None, None, {}))
        new, current, right = after.get(name, (None, None, {}))
        changed = sorted(k for k in left.keys() | right.keys()
                         if k not in left or k not in right or left[k] != right[k])
        if old is None:
            level, reason = ("review" if new == "private" else "additive"), "added"
        elif new is None:
            level, reason = ("review" if old == "private" else "breaking"), "removed"
        elif old != new:
            order = ("private", "package", "pub", "export")
            narrowed = order.index(old) > order.index(new)
            level, reason = ("breaking", "access narrowed") if narrowed else ("review", "access widened")
        elif changed:
            level = "review"
            reason = "declaration changed" if "declared" in changed else "inferred interface changed"
        else:
            continue
        yield dict(name=name, level=level, reason=reason, groups=changed,
                   old_access=old, new_access=new, before=previous, after=current)


def report(old_path, old, path, new, declared, as_json):
    changes = list(_changes(_surface(old_path, old, declared), _surface(path, new, declared)))
    level = max((change["level"] for change in changes), key=LEVELS.index, default="unchanged")
    if as_json:
        print(json.dumps(dict(format="crank.api-comparison.v1", previous_module=old.module,
                              module=new.module, level=level, changes=changes), sort_keys=True))
    else:
        print(f"{old.module} -> {new.module}  {level}")
        for change in changes:
            print(change["level"], change["name"], change["reason"], *change["groups"])
            if change["before"] != change["after"]:
                if change["before"]: print("-", change["before"])
                if change["after"]: print("+", change["after"])
    return int(level in {"review", "breaking"})
