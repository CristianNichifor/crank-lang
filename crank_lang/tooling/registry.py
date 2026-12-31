"""Explicit source-only publication and installation in a local directory."""
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory

from crank_lang.frontend import lockfile, modules, permissions
from crank_lang.frontend.package_origins import license_id as _license, registry_revision
from crank_lang.tooling.add_collection import check_snapshot_mode, install_snapshot, preview_snapshot
from crank_lang.tooling.versions import parse_version, satisfies, select_version


def _plain(path, directory):
    info = path.lstat()
    correct = stat.S_ISDIR if directory else stat.S_ISREG
    if not correct(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"expected a plain {'directory' if directory else 'file'} at {path}")


def _copy_sources(root, stage, *, publishing):
    files, seen = {}, set()
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if publishing and path.name.startswith("."):
                continue
            if path.is_dir():
                _plain(path, True)
                pending.append(path)
                continue
            _plain(path, False)
            if path.parent == root and path.name.lower() == "c-inputs.toml":
                raise ValueError("this library brings C inputs (c-inputs.toml), which a registry does not hold: keep it in a local folder")
            if publishing and not path.name.lower().endswith(".crk"):
                continue
            key = path.relative_to(root).as_posix()
            lockfile._check_file_path(key, "registry source")
            if key.casefold() in seen:
                raise ValueError(f"ambiguous source {key}")
            seen.add(key.casefold())
            data = path.read_bytes()
            data.decode("utf-8")
            files[key] = lockfile.bytes_digest(data)
            dest = stage / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(data)
    if not files:
        raise ValueError("no Crank sources to publish or install")
    return lockfile.tree_digest(files)


def _metadata(name, version, license_id, tree):
    return json.dumps(dict(name=name, version=version, license=_license(license_id), tree=tree),
                      sort_keys=True).encode("ascii") + b"\n"


def publish(registry, version, license_id):
    parse_version(version)
    _license(license_id)
    project = Path.cwd()
    config = project / "crank.toml"
    _plain(config, False)
    loaded = permissions.read_config(config)
    permissions.transitive_resolution(loaded[1])  # Validate even a standalone project's settings.
    package = lockfile.read_package(config, loaded=loaded)
    if not package or not package.name:
        raise ValueError("publish requires [package] name")
    if loaded[1].get("collections") or "workspace" in loaded[1]:
        raise ValueError("publish a standalone collection without workspace or collection dependencies")
    name = package.name
    modules._checked_collection_table({name: project})
    store = Path(registry).resolve()
    if project == store or project in store.parents:
        raise ValueError("registry must be outside the published project")
    folder = store / name
    folder.mkdir(parents=True, exist_ok=True)
    _plain(folder, True)
    dest = folder / version
    if os.path.lexists(dest):
        raise ValueError(f"{name} {version} already published or occupied")
    with TemporaryDirectory(dir=folder, prefix=".stage-") as tmp:
        release = Path(tmp) / "release"
        sources = release / "sources"
        sources.mkdir(parents=True)
        tree = _copy_sources(project, sources, publishing=True)
        (release / "package.json").write_bytes(_metadata(name, version, license_id, tree))
        # A concurrent publication creates a non-empty directory, so the
        # rename cannot replace a completed release on POSIX or Windows.
        release.rename(dest)
    print(f"{name} {version} {license_id} {tree}")
    return 0


def add_registry(name, registry, constraint, *, update=False, preview=False, diff=False):
    if not constraint:
        raise ValueError("--registry requires --version")
    if preview:
        # Refuse remote spellings before resolving paths or including them
        # in filesystem diagnostics. A registry preview never fetches.
        raw = os.fspath(registry)
        if not raw or raw.replace("\\", "/").startswith("//") or "://" in raw or ":" in raw[len(Path(raw).drive):]:
            raise ValueError("--registry preview requires a local directory")
    project, lock, config = lockfile.lock_place(Path.cwd() / "main.crk")
    modules._checked_collection_table({name: project})
    if not config or config.is_symlink() or lock.is_symlink():
        raise ValueError("expected a project manifest and no linked project files")
    _, document = permissions.read_config(config)
    check_snapshot_mode(permissions.transitive_resolution(document))
    pin = lockfile.read_lock(lock).get(name) if lock.exists() else None
    origin = (pin or {}).get("origin") or ""
    locked = None
    if pin:
        # Validate before cache reuse, even if --update could select a new version.
        locked, license_id = registry_revision(origin)
    # A complete cache can be checked even when resolving the registry
    # directory would block or fail. Only a restore needs it in this case.
    if pin and not update:
        if not satisfies(locked, constraint):
            raise ValueError("locked version conflicts with requirement, review and pass --update")
        version = locked
        release = None
    else:
        folder = Path(registry).resolve() / name
        _plain(folder, True)
        version = select_version([p.name for p in folder.iterdir() if not p.name.startswith(".")], constraint)
        release = folder / version

    def metadata(release):
        _plain(release.parent, True)
        _plain(release, True)
        path = release / "package.json"
        _plain(path, False)
        return path.read_bytes()

    if version != locked:
        try:
            record = json.loads(metadata(release))
        except (ValueError, RecursionError):
            raise ValueError("invalid registry record") from None
        if not isinstance(record, dict):
            raise ValueError("invalid registry record")
        license_id = _license(record.get("license"))
        origin = f"registry+{version}#{license_id}"

    def snapshot(repo, stage):
        try:
            selected = release or Path(registry).resolve() / name / version
            sources = selected / "sources"
            raw = metadata(selected)
            _plain(sources, True)
        except OSError as error:
            if version != locked:
                raise
            command = lockfile.restore_command(name, "registry", locked)
            raise OSError(f"Cannot restore .crank-registry/{name} from the supplied registry ({error}). "
                          f"Use a directory containing the locked release with {command}") from error
        tree = _copy_sources(sources, stage, publishing=False)
        if raw != _metadata(name, version, license_id, tree):
            raise ValueError(f"registry metadata or digest mismatch for {name} {version}")

    if preview:
        return preview_snapshot(name, "registry", origin, update, snapshot, diff=diff)
    result = install_snapshot(name, "registry", origin, update, snapshot)
    print(origin)
    return result
