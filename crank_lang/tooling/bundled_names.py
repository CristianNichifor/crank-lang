"""Bundled module names for the read-only tools: crank api core:fs, crank doc base:mem.

A FILE argument that starts with core: or base: is a module name, never a path.
It resolves with the rules of an import (parse_import, resolve_import), so it
reads the same file that import "core:fs" reads and nothing else: no project
table, no named collection, no file beside the working directory. Every other
spelling stays a path. Write ./core:fs for a file of that literal name.
"""
import difflib
import os
import re

from crank_lang.frontend.frontend import Fault, Node, Token
from crank_lang.frontend.modules import (BASE_MODULES, BUNDLED_CORE, COMPILER_MODULES, SOURCE_SUFFIX,
                                         bundled_root, in_bundled_folder, parse_import, resolve_import)
from crank_lang.frontend.target_files import TARGETS, module_stem

BUNDLED_PREFIXES = ("core:", "base:")
# The spelling an import accepts between its quotes, in ASCII and without an alias.
_NAME = re.compile(r"(?:core|base):[A-Za-z_]\w*(?:/[A-Za-z_]\w*)*", re.ASCII)
_SPELLING_HINT = "Write a bundled module as core:name or base:name, for example core:fs. Write ./NAME for a file whose name starts that way."


def is_bundled_name(spelling):
    """Whether a FILE argument names a bundled module instead of a path."""
    return isinstance(spelling, str) and spelling.startswith(BUNDLED_PREFIXES)


def _token(spelling):
    return Token("str", spelling, 0, len(spelling), 1, 1)


def _present(root, module_path):
    """Whether each component exists with this exact spelling, also on a file system that folds case."""
    folder, parts = root, module_path.split("/")
    for depth, part in enumerate(parts):
        last = depth == len(parts) - 1
        try: names = os.listdir(folder)
        except OSError: return False
        if last: return any(module_stem(name) == part and name.endswith(SOURCE_SUFFIX) for name in names)
        if part not in names: return False
        folder = folder / part
    return False


def bundled_names(collection=None):
    """The names that resolve, sorted: core:fs, base:mem. Compiler modules have no file and are left out."""
    core = sorted({module_stem(name) for name in os.listdir(BUNDLED_CORE) if name.endswith(SOURCE_SUFFIX)})
    names = [f"core:{name}" for name in core] + [f"base:{name}" for name in sorted(BASE_MODULES)]
    return [name for name in names if collection is None or name.startswith(collection + ":")]


def bundled_file(spelling, target=None):
    """The file that import "spelling" reads for target; a Fault with the import's code otherwise.

    E290 for a malformed name, E292 for a module outside base:, E202 for a name
    without a source file, E297 and E298 as for a module with files per target.
    """
    token = _token(spelling)
    if target is not None and target not in TARGETS: raise ValueError(f"Unknown target {target!r}")
    if not _NAME.fullmatch(spelling):
        raise Fault("E290", f"Malformed bundled module name {spelling!r}", token, _SPELLING_HINT)
    # The rules of an import decide what the name means; only base: and core: exist here.
    module_name, _, _ = parse_import(Node("import", token, f'"{spelling}"'))
    collection, module_path = module_name.split(":", 1)
    if module_name in COMPILER_MODULES:
        raise Fault("E202", f"Module {module_name} has no source file: the compiler provides it", token,
                    "Its operations are described in SPEC.md. Names with a source file: crank api core:fs, crank doc base:mem.")
    root = bundled_root(collection, module_path)
    path = resolve_import(None, module_name, target=target or "native", token=token)
    if not _present(root, module_path) or not path.is_file() or not in_bundled_folder(path):
        known = bundled_names(collection)
        close = difflib.get_close_matches(module_path, [name.split(":", 1)[1] for name in known], n=3, cutoff=0.7)
        raise Fault("E202", f"Unknown bundled module {module_name}", token,
                    ("Did you mean " + ", ".join(f"{collection}:{name}" for name in close) + "? " if close else "")
                    + f"{collection}: has {len(known)} modules with a source file in this toolchain.")
    return path


def fault_text(fault):
    """A fault of a command-line name on one or two lines; it has no source excerpt."""
    diagnostic = fault.diagnostic
    text = f"error[{diagnostic.code}]: {diagnostic.message}"
    return f"{text}\n  help: {diagnostic.hint}" if diagnostic.hint else text


def fault_issue(fault):
    """The same fault for a JSON document."""
    diagnostic = fault.diagnostic
    issue = {"code": diagnostic.code, "message": diagnostic.message}
    if diagnostic.hint: issue["hint"] = diagnostic.hint
    return issue
