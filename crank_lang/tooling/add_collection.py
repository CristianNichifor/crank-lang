"""Add one local collection without refreshing unrelated pins."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory

from crank_lang.frontend import lockfile, modules, permissions


def _insert(config, raw, document, name, value):
    """Keep comments and formatting. Confirm the edit with the TOML parser."""
    text = raw.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    assignment = f"{lockfile._quote(name)} = {lockfile._quote(value)}{newline}"
    if "collections" not in document:
        if text and not text.endswith("\n"):
            text += newline
        text += "[collections]" + newline + assignment
    else:
        matches = list(re.finditer(r'(?m)^[ \t]*\[[ \t]*collections[ \t]*\][ \t]*(?:#.*)?\r?$', text))
        if len(matches) != 1:
            raise ValueError("use a single [collections] table to add a root automatically")
        end = matches[0].end()
        if end == len(text):
            text += newline
        text = text[:end+1] + assignment + text[end+1:]
    candidate = text.encode("utf-8")
    expected = dict(document, collections={**document.get("collections", {}), name: value})
    if permissions.read_config(config, candidate)[1] != expected:
        raise ValueError("cannot safely edit [collections]")
    return candidate


def _publish(config, before, after, lock, previous, pins):
    # Publish pins first. An interruption leaves at most an unreferenced pin.
    with TemporaryDirectory(dir=config.parent, prefix=".crank-add-") as folder:
        staged = Path(folder)

        def prepare(name, data, source):
            target = staged / name
            target.write_bytes(data)
            if source.exists():
                target.chmod(source.stat().st_mode & 0o777)
            return target

        manifest = prepare("manifest", after, config)
        new = prepare("pins", pins, lock)
        backup = prepare("previous", previous, lock) if previous is not None else None
        if (config.read_bytes() != before or (lock.read_bytes() if lock.exists() else None) != previous
                or config.is_symlink() or lock.is_symlink()):
            raise ValueError("project changed during add")
        os.replace(new, lock)
        if before != after:
            try:
                os.replace(manifest, config)
            except OSError:
                if backup is None:
                    lock.unlink()
                else:
                    os.replace(backup, lock)
                raise


@dataclass(frozen=True)
class _Edit:
    path: Path
    before: bytes | None
    after: bytes

    @property
    def changed(self):
        return self.before != self.after

    def report(self):
        return {"path": str(self.path), "changed": self.changed,
                "before": lockfile.bytes_digest(self.before) if self.before is not None else None,
                "after": lockfile.bytes_digest(self.after)}


def _prepare_add(name, path, update, origin):
    """Validate a candidate once, before choosing whether to publish it."""
    entry = Path.cwd() / "main.crk"
    project, lock, config = lockfile.lock_place(entry)
    if config is None:
        raise ValueError("crank add needs a project with crank.toml")
    if config.is_symlink() or lock.is_symlink():
        raise ValueError("crank add cannot replace a symlinked manifest or lock")
    before = config.read_bytes()
    loaded = permissions.read_config(config, before)
    roots = modules.named_collections(entry)
    # Validate the original policy first. A dangling grant must never become active.
    package = lockfile.read_package(config, roots, loaded)
    permissions.parse_permissions(entry, config, before)
    roots_before = frozenset(roots)
    root = modules._checked_collection_table({name: modules._collection_directory(name, path)})[name]
    if root == project or root in project.parents:
        raise ValueError("a dependency cannot contain the project")
    if name in roots and roots[name] != root:
        raise ValueError(f"{name} already names {roots[name]}")
    if update and name not in roots:
        raise ValueError(f"cannot update unknown collection {name}")
    # A hand-edited manifest can introduce overlap even for an existing name.
    for key, existing in lockfile.pinned_roots(roots).items():
        if key != name and (root.is_relative_to(existing) or existing.is_relative_to(root)):
            raise ValueError(f"{name} overlaps collection {key}")
    after = before
    if name not in roots:
        after = _insert(config, before, loaded[1], name, lockfile.relative_root(root, project) or root.as_posix())
        roots[name] = root

    previous = lock.read_bytes() if lock.exists() else None
    old = lockfile.read_lock_text(previous.decode("utf-8")) if previous is not None else {}
    if name in old and after != before:
        raise ValueError(f"unexpected existing pin for {name}, review crank.lock")
    origins = {key: item["origin"] for key, item in old.items()}
    if origin is not None:
        origins[name] = origin
    text = lockfile.lock_text(project, roots, origins)
    pins = lockfile.read_lock_text(text)
    for key in sorted(set(old) | set(pins)):
        if key != name and old.get(key) != pins.get(key):
            raise ValueError(f"unrelated pin {key} would change, review crank.lock first")
    if name in old:
        if old[name]["path"] != pins[name]["path"]:
            raise ValueError(f"{name} changed its pinned directory, review crank.toml and run crank lock")
        previous_origin = old[name]["origin"]
        changed = old[name] != pins[name]
        if origin is None and previous_origin and (changed or previous_origin.startswith(("git+", "registry+"))):
            raise ValueError(f"{name} has a recorded origin, cannot add as a local path")
        if changed and not update:
            raise ValueError(f"{name} changed, review its sources and pass --update")
    if not pins[name]["files"]:
        raise ValueError(f"no Crank sources in {root}")
    for relative, digest in pins[name]["files"].items():
        source = root / relative
        raw = source.read_bytes()
        if not source.resolve().is_relative_to(root) or lockfile.bytes_digest(raw) != digest:
            raise ValueError(f"unstable source or link outside {root}: {relative}")
        if (not package or name not in package.allow_unsafe) and lockfile.unsafe_word(raw.decode("utf-8")):
            raise ValueError(f"{name}:{relative} needs review under [package] allow-unsafe")
    if pins[name]["inputs"] and (not package or name not in package.allow_c):
        from crank_lang.frontend.c_inputs import acceptance, read_inputs
        entry_line = "" if name in roots_before else f'write {name} = "{lockfile.relative_root(root, project) or root.as_posix()}" in [collections], then '
        raise ValueError(f"{name} links C code into the program: {'; '.join(read_inputs(root).texts())}. After reviewing it, "
                         f"{entry_line}{acceptance(package, name, config)}, and run crank lock")
    if previous is not None and lockfile._parse_lock(lock, previous.decode("utf-8"))[0] != lockfile.compiler_identity():
        raise ValueError("compiler pin changed, review and run crank lock first")
    return _Edit(config, before, after), _Edit(lock, previous, text.encode("utf-8")), old.get(name), pins[name]


def add_command(name, path, *, update=False, origin=None):
    manifest, lock, _, pin = _prepare_add(name, path, update, origin)
    if manifest.changed or lock.changed:
        _publish(manifest.path, manifest.before, manifest.after, lock.path, lock.before, lock.after)
    print(f"{name} {pin['tree']}")
    return 0


def _preview(name, path, update):
    manifest, lock, old, pin = _prepare_add(name, path, update, None)
    changes = []
    for field, kind in (("files", "source"), ("inputs", "c_input")):
        before, after = old[field] if old else {}, pin[field]
        for key in sorted(before.keys() | after.keys()):
            if before.get(key) != after.get(key):
                changes.append({"kind": kind, "path": key, "before": before.get(key), "after": after.get(key)})
    return {"status": "changed" if manifest.changed or lock.changed else "current",
            "manifest": manifest.report(), "lock": lock.report(), "changes": changes,
            "previous_tree": old["tree"] if old else None, "tree": pin["tree"]}


def preview_command(args):
    """Inspect local additions without fetching snapshots or staging files."""
    import json
    from crank_lang.frontend.frontend import Fault
    result = dict(schema="crank.add.preview", schema_version=1, name=args.name, ok=False,
                  status="error", diagnostics=[])
    try:
        if not args.dry_run: raise ValueError("--json requires --dry-run")
        if args.path is None: raise ValueError("--dry-run requires --path")
        if args.rev is not None: raise ValueError("--rev requires --git")
        if args.version is not None: raise ValueError("--version requires --registry")
        result.update(_preview(args.name, args.path, args.update), ok=True)
    except Fault as error:
        result["diagnostics"] = [f"error[{d.code}]: {d.message}" for d in error.diagnostics]
    except (OSError, ValueError) as error:
        result["diagnostics"] = [str(error)]
    if args.json:
        print(json.dumps(result))
    elif not result["ok"]:
        raise ValueError("; ".join(result["diagnostics"]))
    else:
        print(f"Dry run ({result['status']}): {args.name} {result['tree']}")
        for key in ("manifest", "lock"):
            item = result[key]
            if item["changed"]:
                print(lockfile.plain(f"Would write {item['path']} ({item['after']})"))
        for change in result["changes"]:
            action = "add" if change["before"] is None else "remove" if change["after"] is None else "update"
            print(lockfile.plain(f"  {action} {change['path']}"))
    return 0 if result["ok"] else 1


def _check_cache(root, pin):
    # An update may replace this directory only when every file belongs to the pin.
    pending = [root]
    files = {}
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("linked collection cache entry")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                files[path.relative_to(root).as_posix()] = lockfile.bytes_digest(path.read_bytes())
            else:
                raise ValueError("unexpected collection cache entry")
    if files != pin["files"] or lockfile.tree_digest(files) != pin["tree"]:
        raise ValueError("collection cache differs from crank.lock")


def install_snapshot(name, kind, origin, update, snapshot):
    entry = Path.cwd() / "main.crk"
    project, lock, config = lockfile.lock_place(entry)
    if config is None or config.is_symlink() or lock.is_symlink():
        raise ValueError("expected a project manifest and no linked project files")
    modules._checked_collection_table({name: project})
    cache = project / f".crank-{kind}"
    root = cache / name
    for part in (cache, root):
        if part.is_symlink() or (part.exists() and part.resolve() != part):
            raise ValueError("linked cache directory")
    pin = lockfile.read_lock(lock).get(name) if lock.exists() else None
    if pin:
        if not (pin["origin"] or "").startswith(kind + "+") or pin["path"] != root.relative_to(project).as_posix():
            raise ValueError("existing pin is not a matching cache for this collection")
        if root.exists():
            _check_cache(root, pin)
            if pin["origin"] == origin:
                return add_command(name, str(root), origin=origin)
        if pin["origin"] != origin and not update:
            raise ValueError("pass --update to change a source pin")
    elif root.exists() or update:
        raise ValueError("expected a clean location for a new source pin")
    cache.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=cache) as tmp:
        folder = Path(tmp)
        stage, repo, previous = folder / "sources", folder / "git", folder / "previous"
        stage.mkdir()
        repo.mkdir()
        snapshot(repo, stage)
        if pin and pin["origin"] == origin:
            _check_cache(stage, pin)
        if root.exists():
            if not pin:
                raise ValueError("cache appeared during add")
            _check_cache(root, pin)
            root.rename(previous)
        try:
            stage.rename(root)
            try:
                return add_command(name, str(root), update=update, origin=origin)
            except BaseException:
                root.rename(stage)
                raise
        except BaseException:
            if previous.exists():
                previous.rename(root)
            raise
