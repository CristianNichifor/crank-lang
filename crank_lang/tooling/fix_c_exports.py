"""crank fix c-exports: export fn NAME in an entry file -> export extern "C" fn NAME.

The emitted code changes on purpose: C callers use NAME where they used
uni_NAME, and a Wasm module no longer exports it. So the rule is its own
command and takes entry files, not directories.
"""
import difflib
from pathlib import Path

from crank_lang.frontend.c_interop import implicit_c_symbols
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader


def checked(path, text):
    class Loader(ModuleLoader):
        def read_source(self, wanted): return text if Path(wanted).resolve() == path else super().read_source(wanted)
    _, checker, diagnostics, _ = Loader().load(path)
    return checker, diagnostics


def rewritten(path, text):
    """(new text, [names], [(line, reason)] of the functions left as they are)."""
    checker, diagnostics = checked(path, text)
    if diagnostics: raise ValueError(f"does not compile ({diagnostics[0].code}: {diagnostics[0].message})")
    done, left = [], []
    for fn in reversed(implicit_c_symbols(checker.program)):
        name, at = fn.attrs.get("public_name", fn.value), fn.token.start
        trial = text[:at] + 'extern "C" ' + text[at:]
        _, diagnostics = checked(path, trial)
        if diagnostics: left.append((fn.token.line, f"{name}: {diagnostics[0].code}: {diagnostics[0].message}"))
        else:
            text = trial
            done.append(name)
    return text, done[::-1], left[::-1]


def fix_c_exports(paths, *, check=False, diff=False, out=print):
    """Exit status: 0 done, 1 files to rewrite (--check), 2 a file was refused."""
    if not paths: raise ValueError("the c-exports rule needs the entry file of each program")
    pending = failed = 0
    for path in paths:
        entry = Path(path).resolve()
        if not entry.is_file(): raise ValueError(f"the c-exports rule takes entry files, and {path} is not a file")
        old = entry.read_text()
        try: new, done, left = rewritten(entry, old)
        except (Fault, OSError, ValueError) as error:
            failed += 1
            out(f"refused: {path}: {error}; file left unchanged")
            continue
        for line, reason in left: out(f"{path}:{line}: E816 c-exports: left unchanged, {reason}")
        if not done: continue
        pending += 1
        if diff: out("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), str(path), str(path))), end="")
        if check or diff: out(f"to rewrite: {path} ({', '.join(done)})")
        else:
            entry.write_text(new)
            out(f"rewritten: {path} ({', '.join(done)}); C callers drop the uni_ prefix, and Wasm hosts lose these exports")
    return 2 if failed else 1 if check and pending else 0
