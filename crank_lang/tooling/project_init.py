"""Create a runnable project without replacing existing directory entries."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat

from crank_lang.frontend.lockfile import _NAME


_MAIN = '''fn double(value: i32) -> i32 { return value * 2 }

fn main() {
    print(double(21))
}

test "double" {
    assert_equal(double(21), 42)
}
'''


@contextmanager
def _directory(path, new):
    """Pin each directory on POSIX. On Windows reject reparse points."""
    if os.name == "nt":
        for part in reversed(path.parents):
            if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError(f"refusing linked directory {part}")
        if new:
            path.mkdir()
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"refusing linked directory {path}")
        yield path, None
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for index, part in enumerate(path.parts[1:], 1):
            if new and index == len(path.parts) - 1:
                os.mkdir(part, dir_fd=fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield Path("."), fd
    finally:
        os.close(fd)


def create_project(directory, name=None, *, new):
    path = Path(directory).absolute()
    if not directory or not path.name or ".." in path.parts:
        raise ValueError("use a project directory below a root without '..'")
    if name is None:
        name = path.name
    if not _NAME.fullmatch(name):
        raise ValueError(f"invalid package name {name!r}, use --name my_package")
    manifest = f'[package]\nname = "{name}"\n\n[permissions]\nproject = ["output"]\n'
    with _directory(path, new) as (base, fd):
        targets = {base / "main.crk": _MAIN, base / "crank.toml": manifest}
        for entry in (*targets, base / "crank.lock"):
            try:
                os.stat(entry, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError(f"refusing to initialize over {path / entry.name}")

        created = {}
        try:
            for entry, content in targets.items():
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(entry, flags, 0o666, dir_fd=fd), "wb") as stream:
                    created[entry] = os.fstat(stream.fileno())
                    stream.write(content.encode("utf-8"))
        except (OSError, KeyboardInterrupt):
            for entry, original in created.items():
                try:
                    current = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                    if os.path.samestat(original, current):
                        os.unlink(entry, dir_fd=fd)
                except OSError:
                    pass
            raise


def _shell_word(text):
    """One argument for the shell the user most likely pastes into."""
    if text.startswith("-"):
        text = os.path.join(".", text)
    if os.name == "nt":
        # cmd.exe and PowerShell both take double quotes; neither can carry one inside a name.
        return text if text and not any(c.isspace() or c in "&|<>^%$`;()'" for c in text) else f'"{text}"'
    import shlex
    return shlex.quote(text)


def next_commands(directory):
    """The commands to try after creation, in order. The interpreter runs each without other tools."""
    path = Path(directory)
    enter = [] if path == Path(".") or path.absolute() == Path.cwd() else [f"cd {_shell_word(str(path))}"]
    return [*enter, "crank check", "crank run", "crank test"]
