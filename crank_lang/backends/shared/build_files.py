"""Small helpers for the files of a build that every backend writes; they import no backend."""
from hashlib import sha256
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

# crank build puts a build_receipt.Tools here, which hears what C compiler a build ran and what that read.
TOOLS = [None]


def digest_file(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def driver_trace(compiler):
    """What clang -### says about compiling a C file and linking it with the C library, on Linux.

    The name of the temporary object is taken out. It runs in a folder that is always the same,
    since the trace names it."""
    from crank_lang.backends.c.compiler_process import run
    trace = run([compiler, "-###", "-x", "c", "-", "-lm"], input="", check=True,
                capture_output=True, text=True, timeout=60, cwd=os.sep).stderr
    objects = re.findall(r' "-o" "([^"]*)" "-x" "c" "-"$', trace, re.MULTILINE)
    return trace.replace(objects[0], "unit.o") if len(objects) == 1 else trace


def split_trace(trace):
    """(what a trace says about compiling, the command that links)."""
    compiling, _, link = trace.rstrip("\n").rpartition("\n")
    return compiling + "\n", link


def umask():
    """The umask of this process, or None where only setting it tells. Linux says it without a change."""
    try:
        with open("/proc/self/status", encoding="utf-8") as stream:
            return next((line.split()[1] for line in stream if line.startswith("Umask:")), None)
    except OSError: return None


def write_atomic(path, text):
    """Publish complete text; readers never observe a partial cache receipt."""
    with NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def release_source_name(file, folder, collections):
    """A source path that names nothing of this machine: from the root file's directory, else COLLECTION:path, else the name."""
    path = Path(file).resolve()
    if folder is not None and path.is_relative_to(folder): return path.relative_to(folder).as_posix()
    bundled = Path(__file__).resolve().parents[3]
    roots = [(name, Path(root).resolve()) for name, root in (*collections, ("core", bundled / "core"), ("base", bundled / "base"))]
    owners = [(name, root) for name, root in roots if path.is_relative_to(root)]
    if not owners: return path.name
    name, root = max(owners, key=lambda owner: len(owner[1].parts))  # one root may lie in another
    return f"{name}:{path.relative_to(root).as_posix()}"
