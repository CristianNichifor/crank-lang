"""Publish one Linux watch build, with rollback for ordinary install errors."""
import os
from pathlib import Path
import shutil
import stat
import tempfile

from crank_lang.backends.shared.resource_profile import PROFILE_ARTIFACT
from crank_lang.tooling.check_watch import stamp


_INTERFACES = frozenset(("module.h", "module.hpp", "module.imports.h", "module_ctypes.py"))


def _same_interface(path, source, seen):
    """Keep small, unchanged bindings stable for make and Python bytecode caches."""
    # The watcher owns the output directory. Never follow an output link
    # or retain a file whose ownership has lapsed since the last round.
    if not stat.S_ISREG(seen[0]) or seen[3] > 65536: return False
    try:
        staged = source.lstat()
        return (staged.st_mode == seen[0] and staged.st_size == seen[3]
                and source.read_bytes() == path.read_bytes())
    except OSError:
        return False  # let the ordinary journal handle replacement or failure


def install(staged, output, previous):
    """Replace individual files atomically, publishing the receipt last.

    The output has one writer. Readers can observe a mix during installation.
    This journal handles synchronous failures, not crashes or power loss.
    """
    sources = {output / path.name: path for path in staged}
    owned = {path for path, seen in previous.items()
             if path.parent == output and seen is not None and stamp(path) == seen and not path.is_symlink()}
    # A previous build can leave bindings for an export that no longer
    # exists. Only retire those we still own. The ordinary hosted build
    # always removes obsolete facts and profile evidence.
    obsolete = (owned | {output / "build.json", output / PROFILE_ARTIFACT}) - sources.keys()
    # Keep these in the result and ownership table, but leave the staged
    # copies to the caller's temporary directory cleanup. Always publish the
    # image and receipt even if the interface is unchanged.
    updates = {path: source for path, source in sources.items()
               if path not in owned or path.name not in _INTERFACES
               or not _same_interface(path, source, previous[path])}
    journal = Path(tempfile.mkdtemp(dir=output, prefix=".watch-rollback-"))
    changed = []
    saved = set()
    try:
        # Keep the original inodes available even if a later rename fails.
        # Hard links leave the old image accessible until its replacement.
        for path in updates.keys() | obsolete:
            try: mode = path.lstat().st_mode
            except FileNotFoundError: continue
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise ValueError(f"Cannot replace non-file output {path}")
            os.link(path, journal / path.name, follow_symlinks=False)
            saved.add(path)
        for path in sorted(obsolete & saved):
            path.unlink()
            changed.append(path)
        order = {"module.so": 1, "build.json": 2}
        for path in sorted(updates, key=lambda p: order.get(p.name, 0)):
            updates[path].replace(path)
            changed.append(path)
    except BaseException as error:
        failed = []
        for path in reversed(changed):
            try:
                if path in saved: os.replace(journal / path.name, path)
                else: path.unlink(missing_ok=True)
            except OSError:
                failed.append(path.name)
        if failed:
            # Leave any unrestored originals available for manual recovery.
            raise ValueError(f"Could not restore {', '.join(failed)} after {error}. "
                             f"Recovery files are in {journal}") from error
        shutil.rmtree(journal, ignore_errors=True)
        # Creating and dropping the backup links changed the original
        # files' ctimes. Keep ownership across a failed save and repair.
        for path in owned & saved:
            previous[path] = stamp(path)
        raise
    shutil.rmtree(journal, ignore_errors=True)
    return list(sources)
