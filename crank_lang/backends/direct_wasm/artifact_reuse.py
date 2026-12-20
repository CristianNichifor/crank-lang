"""One checked Direct Wasm release build in a caller-owned output directory."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from crank_lang.backends.c import build_facts
from crank_lang.backends.shared.build_files import digest_file, write_atomic


# Exactly the outputs of a hosted release without components or resource limits.
FILES = ("module.wasm", "module.json", "module.ir.json", "build.json")
REMOVED = ("module.features.json", "module.no-trap.json", "module.profile.json", "module.memory.json")
RECEIPT = ".direct-reuse"


def identity(args, checker):
    """Use the inputs the loader actually read, including the implicit formatter."""
    sources = [(name, sha256(text.encode()).hexdigest()) for name, text in checker.source_inputs.items()]
    request = {
        "compiler": (build_facts.compiler_version(), build_facts.compiler_sha256()),
        "runtime": (sys.version, os.linesep, build_facts.host_triple()),
        "options": vars(args),
        "folder": str(checker.source_folder),
        "collections": checker.source_collections,
        "sources": sources,
        "imports": [(owner, name, target) for owner, name, target, _ in checker.module_imports[1]],
        "lock": checker.lock_sha256,
        "permissions": checker.permissions.identity if checker.permissions else None,
    }
    return sha256(json.dumps(request, sort_keys=True, default=os.fspath).encode()).hexdigest()


def receipt(key, artifacts):
    # No paths, source text or executable cache data are read from the receipt.
    return key + "".join(digest_file(path) for path in artifacts)


def lookup(output, key):
    directory = Path(output).resolve()
    artifacts = [directory / name for name in FILES]
    marker = directory / RECEIPT
    try:
        if marker.is_symlink() or not marker.is_file(): return None
        if any(os.path.lexists(directory / name) for name in REMOVED): return None
        if any(path.is_symlink() or not path.is_file() for path in artifacts): return None
        with marker.open("rb") as stream:
            saved = stream.read((len(FILES) + 1) * 64 + 1)
        if saved.startswith(key.encode()) and saved == receipt(key, artifacts).encode():
            return artifacts
    except OSError:
        pass
    return None


def remember(output, key, artifacts):
    if tuple(path.name for path in artifacts) == FILES:
        write_atomic(Path(output) / RECEIPT, receipt(key, artifacts))
