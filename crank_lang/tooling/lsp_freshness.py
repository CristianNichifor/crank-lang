"""Inputs of published open entries when the client sends no watcher events."""
from functools import wraps
from pathlib import Path
from stat import S_ISREG

from crank_lang.frontend import target_files
from crank_lang.frontend.lockfile import bytes_digest
from crank_lang.frontend.modules import nearest_config


def _state(file, documents, *, pending=None):
    # A missing target sibling is an input too. Do not follow a replacement
    # device or pipe, and keep the original bytes for newline-sensitive pins.
    # didChange and queued edits already refresh every open importer.
    # An overlay supplies the text, but target selection tests disk
    # presence independently, including for a newly saved sibling.
    try:
        if str(file) in documents: return "buffer", file.is_file()
        # These probes run before the compiler checks C input containment,
        # type and aggregate size. Only the compiler may open those files.
        if file.name == "c-inputs.toml" or file.suffix in {".o", ".a"}:
            link = file.lstat()
            try: info = file.stat()
            except OSError as error: return "unresolved", link.st_ino, link.st_ctime_ns, error.errno
            return ("linked input", link.st_ino, link.st_ctime_ns, info.st_dev, info.st_ino,
                    info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        info = file.stat()
        if not S_ISREG(info.st_mode) or file.suffix not in {".crk", ".toml", ".lock"}:
            return "other", info.st_dev, info.st_ino, info.st_mode
        if pending is not None and file.suffix == ".crk":
            # Record the identity at discovery. Use the bytes actually parsed
            # to finish this stamp once the loader or store has checked them.
            pending.append(file)
            return info.st_dev, info.st_ino
        return info.st_dev, info.st_ino, bytes_digest(file.read_bytes())
    except OSError as error:
        return "missing", error.errno


def _finish_sources(files, pending, analysis):
    digests = analysis.digests or {}
    for file in pending:
        name = str(file)
        digest = digests.get(name)
        if digest is None:
            # ModuleLoader keeps raw digests for every translated newline.
            # Only ordinary untranslated ASCII can safely supply its bytes
            # here without knowing the process's default source encoding.
            text = analysis.sources.get(name)
            if analysis.digests is not None and text is not None and text.isascii():
                digest = bytes_digest(text.encode("ascii"))
            else:
                # A rejected sibling or an unresolved spelling may have no
                # corresponding source. Recheck the file type before reading.
                files[file] = _state(file, {})
                continue
        files[file] = (*files[file], digest)


def _project(path, seen, checked=None):
    try:
        config = nearest_config(path, seen)
    except ValueError as error:
        return "invalid", str(error)
    if config is None: return None
    if checked is None: return config, _state(config, {})
    if config not in checked: checked[config] = _state(config, {})
    return config, checked[config]


def track_inputs(update):
    """Observe actual loader probes, including a failed import's absent path."""
    @wraps(update)
    def tracked(server, path, *args, **kwargs):
        files, pending = {}, []
        previous = target_files.ASKED[0]

        def note(file):
            if previous is not None: previous(file)
            # Config discovery has its own nearest-file and transitive
            # graph comparisons. Collection directories can be retargeted.
            if file.name != "crank.toml" and file not in files:
                files[file] = _state(file, server.documents, pending=pending)

        project = _project(path, {})
        target_files.ASKED[0] = note
        try:
            result = update(server, path, *args, **kwargs)
        finally:
            target_files.ASKED[0] = previous
        if path in server.documents:
            analysis = server.analyses.unfinished(path)
            _finish_sources(files, pending, analysis)
            # When a broken buffer falls back to its last good locations,
            # keep validating the imports it may no longer reach.
            if path in server.last_good and not analysis.loaded:
                old_project, old = server.entry_inputs.get(path, (project, {}))
                if old_project != project or any(file in files and files[file] != state
                                                  for file, state in old.items() if str(file) != path):
                    server.last_good.pop(path, None)
                else:
                    files = old | files
            server.entry_inputs[path] = project, files
        return result

    return tracked


def stale_entries(server):
    """One read per input shared by any number of open entries per request."""
    checked, seen, projects, stale = {}, {}, {}, set()
    for path, (project, files) in server.entry_inputs.items():
        folder = Path(path).parent
        if folder not in projects:
            projects[folder] = _project(path, seen, checked)
        if projects[folder] != project:
            stale.add(path)
            continue
        for file, state in files.items():
            if file not in checked:
                checked[file] = _state(file, server.documents)
            if checked[file] != state:
                stale.add(path)
                break
    return stale
