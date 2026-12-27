"""Inspect a project with the same resource and collection rules as a build."""
import json
from pathlib import Path

from crank_lang.frontend.modules import named_collections
from crank_lang.tooling.env_tools import tool_report
from crank_lang.tooling.project_entry import describe_build


def report(root, args):
    settings = describe_build(args.file, args.target, args.profile, args.memory_limit, args.wasm_memory_pages)
    collections = named_collections(Path(settings["entry"]), flags=args.collection)
    return {"schema": "crank.env", "schema_version": 1, **settings,
            "collections": {name: str(path) for name, path in collections.items()}, **tool_report(root)}


def render(data):
    lines = [f"Manifest      {data['manifest'] or '(none)'}"]
    for key, label in (("entry", "Entry"), ("target", "Target"), ("profile", "Profile"),
                       ("memory_limit", "Memory limit"), ("wasm_memory_pages", "Wasm pages")):
        value = data[key]
        if key == "memory_limit" and value is not None:
            value = f"{value} bytes"
        lines.append(f"{label:<14}{value if value is not None else 'unset'} ({data['sources'][key]})")
    lines.extend(["", "Collections"])
    lines.extend(f"  {name} = {path}" for name, path in data["collections"].items())
    lines.extend(["", "Backend tools"])
    for name, backend in data["backends"].items():
        extra = ", ".join(backend["run_tools"])
        lines.append(f"  {name:<14}{', '.join(backend['tools'])}" + (f" (also {extra} to run)" if extra else ""))
    lines.extend(["", "Toolchain", f"  crank         {data['toolchain']['revision'] or 'unknown revision'}",
                  f"  compiler      {data['toolchain']['compiler']}"])
    for name, tool in data["tools"].items():
        detail = "not found" if not tool["path"] else f"{tool['version'] or 'unknown version'} ({tool['path']})"
        lines.append(f"  {name:<14}{detail}")
    return "\n".join(lines)


def env_command(root, args):
    data = report(root, args)
    print(json.dumps(data, sort_keys=True) if args.json else render(data))
    return 0
