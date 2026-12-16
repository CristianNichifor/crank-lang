"""Small helpers for the files of a build that every backend writes; they import no backend."""
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile


def digest_file(path):
    digest = sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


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
