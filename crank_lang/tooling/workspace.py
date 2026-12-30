"""Run an explicit command on each declared project, in manifest order."""
import json
from pathlib import Path
import subprocess
import sys

from crank_lang.frontend import modules, permissions
from crank_lang.tooling.project_entry import project_entry


def selected_members(names, requested):
    if not requested:
        return names
    declared = set(names)
    selected = set()
    for name in requested:
        if name not in declared:
            raise ValueError(f"unknown workspace member {name!r}")
        if name in selected:
            raise ValueError(f"duplicate workspace member {name!r}")
        selected.add(name)
    return [name for name in names if name in selected]


def members(root, names):
    seen = set()
    for name in names:
        folder = root / name
        resolved = folder.resolve(strict=True)
        if resolved != folder or not resolved.is_relative_to(root) or not folder.is_dir():
            raise ValueError(f"expected a local workspace directory at {folder}")
        info = folder.stat()
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            raise ValueError(f"duplicate workspace member {name}")
        seen.add(identity)
        config = folder / "crank.toml"
        if config.is_symlink() or not config.is_file():
            raise ValueError(f"expected a regular manifest at {config}")
        yield name, project_entry(folder)


def _lock_failure(name, reason, as_json):
    """Keep the other members' lock reports even if a child could not run."""
    message = f"Cannot check workspace member {name!r}: {reason}"
    if not as_json:
        from crank_lang.frontend.lockfile import plain
        print(plain(message), file=sys.stderr)
    return 2, dict(schema="crank.lock.check", schema_version=1, ok=False, status="error",
                   lock=None, changes=[], diagnostics=[message], pending_caches=[])


def _run_member(command, root, name, action, as_json):
    verify = action == "lock"
    try:
        result = subprocess.run(command, cwd=root / name,
                                stdin=subprocess.DEVNULL if action == "run" else None,
                                stdout=subprocess.PIPE if as_json else None)
    except OSError as error:
        if not verify: raise
        return _lock_failure(name, str(error), as_json)
    status = result.returncode
    if verify and status not in (0, 1, 2):
        return _lock_failure(name, f"checker returned {status}", as_json)
    failed = max(status, 1) if status else 0
    if not as_json: return failed, None
    try:
        report = json.loads(result.stdout)
    except ValueError:
        if verify: return _lock_failure(name, "missing or invalid JSON report", True)
        return failed or 1, {"ok": False, "diagnostics": ["Missing or invalid member report"]}
    if verify:
        # A stale lock (1) is actionable only if the child actually checked it.
        states = (("current",), ("missing", "stale"), ("error",))
        if (not isinstance(report, dict) or report.get("schema") != "crank.lock.check"
                or report.get("schema_version") != 1 or report.get("ok") is not (status == 0)
                or report.get("status") not in states[status]):
            return _lock_failure(name, f"invalid lock report for exit status {status}", True)
    return failed, report


def workspace_command(args):
    probe = Path.cwd() / "main.crk"
    config = modules.nearest_config(probe)
    if config is None:
        raise ValueError("workspace requires a crank.toml")
    root = config.parent
    raw = config.read_bytes()
    permissions.parse_permissions(probe, config, raw)
    workspace = permissions.read_config(config, raw)[1].get("workspace")
    if workspace is None:
        raise ValueError(f"no [workspace] in {config}")
    names = selected_members(workspace["members"], args.member)
    projects = list(members(root, names))
    if args.action == "build":
        base = Path(args.output).resolve() if args.output else root / "outputs" / "workspace"
        for name, _ in projects:
            destination = base / name
            if destination.resolve() != destination:
                raise ValueError(f"linked workspace output at {destination}")
    crank = Path(__file__).resolve().parents[2] / "crank"
    reports = []
    as_json = getattr(args, "json", False)
    status = 0
    # A lock check only reads, so it visits every selected member and reports each stale pin.
    verify = args.action == "lock"
    for name, entry in projects:
        command = [sys.executable, crank, args.action, entry]
        if verify:
            command.append("--check")
        elif args.action == "build":
            command.extend(["--target", args.target, "-o", base / name])
        elif args.action in ("test", "run"):
            command.extend(["--backend", args.backend])
        elif args.action == "doc" and args.doc_target:
            command.extend(["--target", args.doc_target])
        elif args.action == "bench":
            command.extend(["--repeat", str(args.repeat)])
        if getattr(args, "profile", None):
            command.extend(["--profile", args.profile])
        if getattr(args, "memory_limit", None) is not None:
            command.extend(["--memory-limit", str(args.memory_limit)])
        if as_json:
            command.append("--json")
        print(f"{args.action} {name}", file=sys.stderr, flush=True)
        failed, report = _run_member(command, root, name, args.action, as_json)
        status = max(status, failed) if verify else failed
        if as_json:
            reports.append({"member": name, "result": report})
        if status and not verify:
            break
    if as_json:
        print(json.dumps({"ok": status == 0, "members": reports}))
    return status
