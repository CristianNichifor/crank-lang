"""Line coverage of user modules for crank test --coverage.

The interpreter records the line of every statement it executes; the lines that could have run
are the statement lines of the lowered program. Bundled modules (base:, core:) are left out.
"""
from pathlib import Path

from crank_lang.frontend.frontend import Node
from crank_lang.frontend.modules import BUNDLED_CORE
from crank_lang.interpreter.runtime import Interpreter

# The kinds that Interpreter.execute_statement runs. drop is left out: the compiler places it.
STATEMENT_KINDS = frozenset({"bind", "destructure", "assign", "return", "expr", "if", "while", "for",
                             "unsafe", "with", "break", "continue"})


class CoverageInterpreter(Interpreter):
    """An interpreter that adds the (file, line) of each executed statement to self.executed."""
    executed = None

    def execute_statement(self, n):
        if n.kind in STATEMENT_KINDS: self.executed.add((n.token.file, n.token.line))
        return super().execute_statement(n)


def statement_lines(typed):
    """Every (file, line) that holds a statement of a function or test of the lowered program."""
    found, seen = set(), set()
    pending = [*typed.functions.values(), *typed.tests]
    while pending:
        item = pending.pop()
        if isinstance(item, Node):
            if id(item) in seen: continue
            seen.add(id(item))
            if item.kind in STATEMENT_KINDS and item.token is not None: found.add((item.token.file, item.token.line))
            pending.extend(item.children)
            pending.extend(item.attrs.values())
        elif isinstance(item, (list, tuple)): pending.extend(item)
        elif isinstance(item, dict): pending.extend(item.values())
    return found


def is_user_file(path):
    return not path or BUNDLED_CORE not in Path(path).resolve().parents


def report(typed, executed, name):
    """The coverage of each user file: {"files": [{file, lines, covered, percent, missed}], "lines", "covered", "percent"}.

    A token of the root file may carry no file name; name stands in for it."""
    def user(lines): return {(shown(file or name), line) for file, line in lines if is_user_file(file)}
    name = shown(name)
    executed = user(executed)
    # A lowering may give a statement a line that no walk finds; a line that ran is a line.
    possible = user(statement_lines(typed)) | executed
    files = []
    for file in sorted({file for file, _ in possible}, key=lambda file: (file != name, file)):
        lines = sorted(line for path, line in possible if path == file)
        missed = [line for line in lines if (file, line) not in executed]
        files.append({"file": file, "lines": len(lines), "covered": len(lines) - len(missed),
                      "percent": percent(len(lines) - len(missed), len(lines)), "missed": missed})
    total, covered = sum(f["lines"] for f in files), sum(f["covered"] for f in files)
    return {"files": files, "lines": total, "covered": covered, "percent": percent(covered, total)}


def shown(path):
    """A path as the report prints it: relative to the working directory when it lies below it."""
    try: return str(Path(path).resolve().relative_to(Path.cwd()))
    except ValueError: return str(path)


def percent(covered, total):
    return round(100 * covered / total, 1) if total else 100.0


def ranges(lines):
    """Sorted line numbers as text, runs joined: [3, 4, 5, 9] is "3-5, 9"."""
    runs = []
    for line in lines:
        if runs and line == runs[-1][1] + 1: runs[-1][1] = line
        else: runs.append([line, line])
    return ", ".join(str(first) if first == last else f"{first}-{last}" for first, last in runs)


def render(found):
    """The lines crank test --coverage prints: a summary, then each file with the lines that did not run."""
    out = [f"coverage: {found['covered']}/{found['lines']} lines ({found['percent']}%)"]
    for entry in found["files"]:
        missed = f"; not run: {ranges(entry['missed'])}" if entry["missed"] else ""
        out.append(f"  {entry['file']}: {entry['covered']}/{entry['lines']} ({entry['percent']}%){missed}")
    return out
