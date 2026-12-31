"""Add one local collection without refreshing unrelated pins."""
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory, gettempdir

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

    def diff(self):
        """Show project edits based on the exact bytes that passed validation."""
        from difflib import unified_diff
        from io import StringIO

        def lines(raw):
            return StringIO((raw or b"").decode("utf-8")).readlines()

        if not self.changed:
            return ""
        before = "/dev/null" if self.before is None else f"a/{self.path.name}"
        patch = unified_diff(lines(self.before), lines(self.after), before, f"b/{self.path.name}")
        return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in patch)

    def report(self):
        return {"path": str(self.path), "changed": self.changed,
                "before": lockfile.bytes_digest(self.before) if self.before is not None else None,
                "after": lockfile.bytes_digest(self.after)}


def check_snapshot_mode(transitive):
    # Snapshot restores use temporary root overrides. In transitive mode
    # discovery is local and every binding must come from a manifest.
    if transitive:
        raise ValueError("Git and registry adds require direct resolution. "
                         "Use --path with a local directory for transitive collections.")


def _prepare_add(name, path, update, origin, *, stage=None, restoring=False):
    """Validate a candidate once, before choosing whether to publish it."""
    entry = Path.cwd() / "main.crk"
    project, lock, config = lockfile.lock_place(entry)
    if config is None:
        raise ValueError("crank add needs a project with crank.toml")
    if config.is_symlink() or lock.is_symlink():
        raise ValueError("crank add cannot replace a symlinked manifest or lock")
    before = config.read_bytes()
    loaded = permissions.read_config(config, before)
    transitive = permissions.transitive_resolution(loaded[1])
    if origin is not None:
        check_snapshot_mode(transitive)
    previous = lock.read_bytes() if lock.exists() else None
    old = lockfile.read_lock_text(previous.decode("utf-8")) if previous is not None else {}
    # A checkout can lack several caches at once. Only an exact replay
    # may leave another absent cache for a subsequent crank add.
    replay = origin is not None and name in old and old[name]["origin"] == origin
    pending = {}

    def pending_cache(key, directory):
        if not replay or key == name: return False
        revision = lockfile.missing_snapshot(project, key, directory, old)
        if not revision: return False
        pending[key] = revision
        return True

    # Restoring a missing cached root must check its declared location.
    # Substitute a stage only for that entry, keeping every other check.
    declared = loaded[1].get("collections", {})
    if (stage is not None and not Path(path).exists() and isinstance(declared, dict)
            and isinstance(declared.get(name), str)
            and (project / modules._collection_directory(name, declared[name])).resolve() == Path(path)):
        roots = modules.named_collections(entry, flags=[f"{name}={stage}"], pending_cache=pending_cache)
        roots[name] = Path(path)
    else:
        roots = modules.named_collections(entry, entry_document=loaded[1], pending_cache=pending_cache)
    # Validate the original policy first. A dangling grant must never become active.
    package = lockfile.read_package(config, roots, loaded)
    permissions.parse_permissions(entry, config, before, roots=roots)
    if transitive and name in roots and name not in declared:
        raise ValueError(f"{name} is indirect. Review its declaring manifest and run crank lock.")
    roots_before = frozenset(roots)
    # Only snapshot previews have a stage. Their destination was checked
    # by _snapshot_target and may not exist yet.
    root = Path(path) if stage is not None else modules._checked_collection_table(
        {name: modules._collection_directory(name, path)})[name]
    source_root = stage or root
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
        if transitive:
            # Preview and publication must see the same graph as a later
            # build. An add for one name cannot approve other new pins.
            candidate = permissions.read_config(config, after)[1]
            resolved = modules.named_collections(entry, entry_document=candidate)
            if resolved != roots:
                raise ValueError(f"adding {name} would change other transitive roots. "
                                 "Review [collections] and run crank lock.")
            permissions.parse_permissions(entry, config, after, roots=resolved)

    if name in old and after != before:
        raise ValueError(f"unexpected existing pin for {name}, review crank.lock")
    origins = {key: item["origin"] for key, item in old.items()}
    if origin is not None:
        origins[name] = origin
    available = {key: value for key, value in roots.items() if key not in pending}
    text = lockfile.lock_text(project, available, origins, staged={name: stage} if stage else None)
    pins = lockfile.read_lock_text(text)
    for key in pending:
        pins[key] = old[key]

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
        if changed and replay:
            raise ValueError(f"{name} cache differs from crank.lock")
        if changed and not update:
            raise ValueError(f"{name} changed, review its sources and pass --update")
    if not pins[name]["files"]:
        raise ValueError(f"no Crank sources in {root}")
    for relative, digest in pins[name]["files"].items():
        source = source_root / relative
        raw = source.read_bytes()
        if not source.resolve().is_relative_to(source_root) or lockfile.bytes_digest(raw) != digest:
            raise ValueError(f"unstable source or link outside {root}: {relative}")
        if (not package or name not in package.allow_unsafe) and lockfile.unsafe_word(raw.decode("utf-8")):
            raise ValueError(f"{name}:{relative} needs review under [package] allow-unsafe")
    if pins[name]["inputs"] and (not package or name not in package.allow_c):
        from crank_lang.frontend.c_inputs import acceptance, read_inputs
        entry_line = "" if name in roots_before else f'write {name} = "{lockfile.relative_root(root, project) or root.as_posix()}" in [collections], then '
        raise ValueError(f"{name} links C code into the program: {'; '.join(read_inputs(root).texts())}. After reviewing it, "
                         f"{entry_line}{acceptance(package, name, config)}, and run crank lock")
    diagnostics = []
    if previous is not None and lockfile._parse_lock(lock, previous.decode("utf-8"))[0] != lockfile.compiler_identity():
        # A compiler refresh needs all roots present. Permit only a verified
        # missing snapshot to be restored without publishing any edits.
        if not (restoring and replay and lockfile.snapshot_revision(name, old[name])):
            raise ValueError("compiler pin changed, review and run crank lock first")
        diagnostics.append("Compiler pin changed. After restoring all caches, run crank lock --check "
                           "and review the changes before running crank lock.")
    # The inventory used for checking may omit pending roots. A replay
    # never publishes that inventory or normalizes the lock's original bytes.
    proposed = previous if replay else text.encode("utf-8")
    return _Edit(config, before, after), _Edit(lock, previous, proposed), old.get(name), pins[name], pending, diagnostics


def _print_pending(items):
    for item in items:
        command = lockfile.restore_command(**item)
        print(lockfile.plain(f"  Still missing {item['name']}. Restore with {command}"))


def add_command(name, path, *, update=False, origin=None, restoring=False):
    manifest, lock, _, pin, pending, diagnostics = _prepare_add(name, path, update, origin, restoring=restoring)
    if manifest.changed or lock.changed:
        _publish(manifest.path, manifest.before, manifest.after, lock.path, lock.before, lock.after)
    print(f"{name} {pin['tree']}")
    _print_pending(lockfile.pending_caches(pending))
    for message in diagnostics:
        print(message)
    return 0


def _preview(name, path, update, *, diff=False):
    return _preview_report(*_prepare_add(name, path, update, None), diff=diff)


def _preview_report(manifest, lock, old, pin, pending, diagnostics, *, diff=False):
    changes = []
    for field, kind in (("files", "source"), ("inputs", "c_input")):
        before, after = old[field] if old else {}, pin[field]
        for key in sorted(before.keys() | after.keys()):
            if before.get(key) != after.get(key):
                changes.append({"kind": kind, "path": key, "before": before.get(key), "after": after.get(key)})
    report = {"status": "changed" if manifest.changed or lock.changed else "current",
              "manifest": manifest.report(), "lock": lock.report(), "changes": changes,
              "previous_tree": old["tree"] if old else None, "tree": pin["tree"]}
    if diagnostics:
        report["diagnostics"] = diagnostics
    if pin["origin"] and pin["origin"].startswith(("git+", "registry+")):
        report["pending_caches"] = lockfile.pending_caches(pending)
    if diff:
        report["diff"] = manifest.diff() + lock.diff()
    return report


def preview_command(args):
    """Preview project edits without publishing files or contacting Git remotes."""
    import json
    from crank_lang.frontend.frontend import Fault
    result = dict(schema="crank.add.preview", schema_version=1, name=args.name, ok=False,
                  status="error", diagnostics=[])
    try:
        diff = getattr(args, "diff", False)
        if diff and not args.dry_run: raise ValueError("--diff requires --dry-run")
        if not args.dry_run: raise ValueError("--json requires --dry-run")
        if args.rev is not None and args.git is None: raise ValueError("--rev requires --git")
        if args.version is not None and args.registry is None: raise ValueError("--version requires --registry")
        if args.git is not None:
            from crank_lang.tooling.git_collection import add_git
            report = add_git(args.name, args.git, args.rev, update=args.update, preview=True, diff=diff)
        elif args.registry is not None:
            from crank_lang.tooling.registry import add_registry
            report = add_registry(args.name, args.registry, args.version, update=args.update, preview=True, diff=diff)
        else:
            report = _preview(args.name, args.path, args.update, diff=diff)
        result.update(report, ok=True)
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
        if "cache" in result:
            print(lockfile.plain(f"  {result['cache']} {result['origin']}"))
            _print_pending(result["pending_caches"])
        for message in result["diagnostics"]:
            print(message)
        for key in ("manifest", "lock"):
            item = result[key]
            if item["changed"]:
                print(lockfile.plain(f"Would write {item['path']} ({item['after']})"))
        for change in result["changes"]:
            action = "add" if change["before"] is None else "remove" if change["after"] is None else "update"
            print(lockfile.plain(f"  {action} {change['path']}"))
        if result.get("diff"):
            for line in result["diff"].removesuffix("\n").split("\n"):
                print(lockfile.plain(line.removesuffix("\r")))
    return 0 if result["ok"] else 1


def _check_cache(root, pin, *, installed=None):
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
        message = "collection cache differs from crank.lock"
        # A staged tree can also disagree with the lock. Only an installed
        # cache can contain local edits that need setting aside.
        if installed is not None:
            revision = lockfile.snapshot_revision(installed, pin)
            if revision:
                command = lockfile.restore_command(installed, *revision)
                message += (f". Preserve local changes by moving {pin['path']} outside the project, "
                            f"then restore the pinned cache with {command}")
        raise ValueError(message)


def _snapshot_target(name, kind, origin, update):
    entry = Path.cwd() / "main.crk"
    project, lock, config = lockfile.lock_place(entry)
    if config is None or config.is_symlink() or lock.is_symlink():
        raise ValueError("expected a project manifest and no linked project files")
    _, document = permissions.read_config(config)
    check_snapshot_mode(permissions.transitive_resolution(document))
    modules._checked_collection_table({name: project})
    cache = project / f".crank-{kind}"
    root = cache / name
    for part in (cache, root):
        exists = part.exists()
        if part.is_symlink() or (exists and part.resolve() != part):
            raise ValueError("linked cache directory")
        # A preview stages elsewhere, so it never calls mkdir at the destination.
        if exists and not part.is_dir():
            raise ValueError(f"{part.relative_to(project).as_posix()} must be a directory")
    pin = lockfile.read_lock(lock).get(name) if lock.exists() else None
    if pin:
        if not (pin["origin"] or "").startswith(kind + "+") or pin["path"] != root.relative_to(project).as_posix():
            raise ValueError("existing pin is not a matching cache for this collection")
        if root.exists():
            _check_cache(root, pin, installed=name)
            if pin["origin"] == origin:
                return root, pin, "reuse"
        if pin["origin"] != origin and not update:
            raise ValueError("pass --update to change a source pin")
    elif root.exists() or update:
        raise ValueError("expected a clean location for a new source pin")
    action = "install" if not pin else "restore" if pin["origin"] == origin else "replace"
    return root, pin, action


def preview_snapshot(name, kind, origin, update, snapshot, *, diff=False):
    """Reuse a verified cache or inspect a temporary source tree without replacing it."""
    root, pin, action = _snapshot_target(name, kind, origin, update)
    if action == "reuse":
        plan = _prepare_add(name, str(root), False, origin)
    else:
        if snapshot is None:
            raise ValueError("Git preview is offline. Supply a local repository or restore the exact locked HTTPS cache.")
        scratch = Path(gettempdir()).resolve()
        if scratch.is_relative_to(root.parent.parent):
            raise ValueError("select a temporary directory outside the project for the preview")
        with TemporaryDirectory(dir=scratch, prefix="crank-preview-") as tmp:
            stage, repo = Path(tmp) / "sources", Path(tmp) / "git"
            stage.mkdir()
            repo.mkdir()
            snapshot(repo, stage)
            if action == "restore":
                _check_cache(stage, pin)
            plan = _prepare_add(name, str(root), update, origin, stage=stage, restoring=action == "restore")
    report = _preview_report(*plan, diff=diff)
    report.update(cache=action, origin=origin, previous_origin=pin["origin"] if pin else None)
    if action != "reuse":
        report["status"] = "changed"
    return report


@contextmanager
def _snapshot_folder(cache):
    """Roll back an empty cache created by a failed first install."""
    try:
        cache.mkdir()
        created = True
    except FileExistsError:
        if not cache.is_dir():
            raise
        created = False
    try:
        with TemporaryDirectory(dir=cache) as tmp:
            yield Path(tmp)
    except BaseException:
        if created:
            # rmdir leaves any other entries alone. Keep the original error.
            with suppress(OSError):
                cache.rmdir()
        raise


def install_snapshot(name, kind, origin, update, snapshot):
    root, pin, action = _snapshot_target(name, kind, origin, update)
    if action == "reuse":
        return add_command(name, str(root), origin=origin)
    with _snapshot_folder(root.parent) as folder:
        stage, repo, previous = folder / "sources", folder / "git", folder / "previous"
        stage.mkdir()
        repo.mkdir()
        snapshot(repo, stage)
        if pin and pin["origin"] == origin:
            _check_cache(stage, pin)
        if root.exists():
            if not pin:
                raise ValueError("cache appeared during add")
            _check_cache(root, pin, installed=name)
            root.rename(previous)
        try:
            stage.rename(root)
            try:
                return add_command(name, str(root), update=update, origin=origin, restoring=action == "restore")
            except BaseException:
                root.rename(stage)
                raise
        except BaseException:
            if previous.exists():
                previous.rename(root)
            raise
