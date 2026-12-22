"""Add one local collection without refreshing unrelated pins."""
import os
from pathlib import Path
import re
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


def add_command(name, path, *, update=False, origin=None):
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
    root = modules._checked_collection_table({name: modules._collection_directory(name, path)})[name]
    if root == project or root in project.parents:
        raise ValueError("a dependency cannot contain the project")
    if name in roots and roots[name] != root:
        raise ValueError(f"{name} already names {roots[name]}")
    if update and name not in roots:
        raise ValueError(f"cannot update unknown collection {name}")
    after = before
    if name not in roots:
        for key, existing in lockfile.pinned_roots(roots).items():
            if root.is_relative_to(existing) or existing.is_relative_to(root):
                raise ValueError(f"{name} overlaps collection {key}")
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
    if name in old and old[name] != pins[name]:
        if not update:
            raise ValueError(f"{name} changed, review its sources and pass --update")
        if origins[name] and origin is None:
            raise ValueError(f"{name} has a recorded origin, cannot update as a local path")
    if not pins[name]["files"]:
        raise ValueError(f"no Crank sources in {root}")
    for relative, digest in pins[name]["files"].items():
        source = root / relative
        raw = source.read_bytes()
        if not source.resolve().is_relative_to(root) or lockfile.bytes_digest(raw) != digest:
            raise ValueError(f"unstable source or link outside {root}: {relative}")
        if (not package or name not in package.allow_unsafe) and lockfile.unsafe_word(raw.decode("utf-8")):
            raise ValueError(f"{name}:{relative} needs review under [package] allow-unsafe")
    if previous is not None and lockfile._parse_lock(lock, previous.decode("utf-8"))[0] != lockfile.compiler_identity():
        raise ValueError("compiler pin changed, review and run crank lock first")
    if before != after or previous != text.encode("utf-8"):
        _publish(config, before, after, lock, previous, text.encode("utf-8"))
    print(f"{name} {pins[name]['tree']}")
    return 0
