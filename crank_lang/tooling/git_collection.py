"""Materialize a Git commit as plain Crank sources, only during explicit add."""
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from crank_lang.frontend import lockfile, modules
from crank_lang.tooling.add_collection import add_command


def _snapshot(url, rev, repo, stage):
    # Never check out a worktree or run the source repository's configuration.
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP", "WINDIR"}}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https",
               GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", HOME=str(repo))

    def git(*args):
        try:
            return subprocess.run(["git", *args], env=env, cwd=repo, check=True, timeout=120,
                                  stdin=subprocess.DEVNULL, capture_output=True).stdout
        except subprocess.SubprocessError:
            raise ValueError(f"Git {args[0]} failed for pinned commit {rev}") from None

    git("init", "--bare", "--template=")
    if url.startswith("https://"):
        git("-c", "http.followRedirects=false", "-c", "fetch.fsckObjects=true",
            "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1", "--", url, rev)
    else:
        source = Path(url).resolve(strict=True)
        if (source / ".git").is_dir():
            source = source / ".git"
        objects = source / "objects"
        if not objects.is_dir() or objects.is_symlink():
            raise ValueError("expected a local Git repository")
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
    if git("cat-file", "-t", rev).strip() != b"commit":
        raise ValueError("--rev must identify a commit")
    seen = set()
    for entry in git("ls-tree", "-rz", rev).split(b"\0"):
        if not entry:
            continue
        header, path = entry.split(b"\t", 1)
        mode, kind, oid = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("Git collections cannot contain symlinks or submodules")
        if not path.lower().endswith(b".crk"):
            continue
        name = path.decode()
        lockfile._check_file_path(name, "Git source")
        if any(part.endswith((" ", ".")) or re.fullmatch(r"(?i)(?:aux|con|nul|prn|com[0-9]|lpt[0-9])(?:\..*)?", part)
               for part in name.split("/")):
            raise ValueError("nonportable Git source path")
        if name.casefold() in seen:
            raise ValueError("ambiguous Git source paths")
        seen.add(name.casefold())
        target = stage / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(git("cat-file", "blob", oid.decode("ascii")))


def _check_cache(root, pin):
    # An update may replace this directory only when every file belongs to the pin.
    pending = [root]
    files = {}
    while pending:
        for path in pending.pop().iterdir():
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("linked Git cache entry")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                files[path.relative_to(root).as_posix()] = lockfile.bytes_digest(path.read_bytes())
            else:
                raise ValueError("unexpected Git cache entry")
    if files != pin["files"] or lockfile.tree_digest(files) != pin["tree"]:
        raise ValueError("Git cache differs from crank.lock")


def add_git(name, url, rev, *, update=False):
    if not re.fullmatch("[0-9a-fA-F]{40}", rev or ""):
        raise ValueError("--git requires --rev with a full 40-hex commit ID")
    rev = rev.lower()
    if re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?/[a-zA-Z0-9._~/-]+", url):
        origin = f"git+{url}#{rev}"
    elif url and "://" not in url and ":" not in url[len(Path(url).drive):] and not url.startswith(("//", "\\\\")):
        origin = f"git+local#{rev}"
    else:
        raise ValueError("use a plain HTTPS Git URL or local directory")
    entry = Path.cwd() / "main.crk"
    project, lock, config = lockfile.lock_place(entry)
    if config is None or config.is_symlink() or lock.is_symlink():
        raise ValueError("expected a project manifest and no linked project files")
    modules._checked_collection_table({name: project})
    cache = project / ".crank-git"
    root = cache / name
    for part in (cache, root):
        if part.is_symlink() or (part.exists() and part.resolve() != part):
            raise ValueError("linked Git cache directory")
    pin = lockfile.read_lock(lock).get(name) if lock.exists() else None
    if pin:
        if not (pin["origin"] or "").startswith("git+") or pin["path"] != root.relative_to(project).as_posix():
            raise ValueError("existing pin is not a Git cache for this collection")
        if root.exists():
            _check_cache(root, pin)
            if pin["origin"] == origin:
                return add_command(name, str(root), origin=origin)
        if pin["origin"] != origin and not update:
            raise ValueError("pass --update to change a Git pin")
    elif root.exists() or update:
        raise ValueError("expected a clean location for a new Git pin")
    cache.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=cache) as tmp:
        folder = Path(tmp)
        stage, repo, previous = folder / "sources", folder / "git", folder / "previous"
        stage.mkdir()
        repo.mkdir()
        _snapshot(url, rev, repo, stage)
        if pin and pin["origin"] == origin:
            _check_cache(stage, pin)
        if root.exists():
            if not pin:
                raise ValueError("Git cache appeared during add")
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
