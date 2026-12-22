"""Run an explicit command on each declared project, in manifest order."""
from pathlib import Path
import subprocess
import sys

from crank_lang.frontend import modules, permissions
from crank_lang.tooling.project_entry import project_entry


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
    projects = list(members(root, workspace["members"]))
    if args.action == "build":
        base = Path(args.output).resolve() if args.output else root / "outputs" / "workspace"
        for name, _ in projects:
            destination = base / name
            if destination.resolve() != destination:
                raise ValueError(f"linked workspace output at {destination}")
    crank = Path(__file__).resolve().parents[2] / "crank"
    for name, entry in projects:
        command = [sys.executable, crank, args.action, entry]
        if args.action == "build":
            command.extend(["--target", args.target, "-o", base / name])
        elif args.action == "test":
            command.extend(["--backend", args.backend])
        print(f"{args.action} {name}", file=sys.stderr, flush=True)
        result = subprocess.run(command, cwd=entry.parent)
        if result.returncode:
            return result.returncode if result.returncode > 0 else 1
    return 0
