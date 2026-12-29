"""Materialize a Git commit as plain Crank sources, only during explicit add."""
import os
from pathlib import Path
import re
import subprocess

from crank_lang.frontend import lockfile
from crank_lang.frontend.package_origins import HTTPS_REPOSITORY
from crank_lang.tooling.add_collection import install_snapshot, preview_snapshot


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
        if path.lower() == b"c-inputs.toml":
            raise ValueError("this library brings C inputs (c-inputs.toml), which crank add copies from no repository: keep it in a local folder")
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


def add_git(name, url, rev, *, update=False, preview=False, diff=False):
    if not re.fullmatch("[0-9a-fA-F]{40}", rev or ""):
        raise ValueError("--git requires --rev with a full 40-hex commit ID")
    rev = rev.lower()
    if HTTPS_REPOSITORY.fullmatch(url):
        origin = f"git+{url}#{rev}"
    elif url and "://" not in url and ":" not in url[len(Path(url).drive):] and not url.startswith(("//", "\\\\")):
        origin = f"git+local#{rev}"
    else:
        raise ValueError("use a plain HTTPS Git URL or local directory")

    def snapshot(repo, stage):
        _snapshot(url, rev, repo, stage)

    if preview:
        return preview_snapshot(name, "git", origin, update, None if url.startswith("https://") else snapshot, diff=diff)
    return install_snapshot(name, "git", origin, update, snapshot)
