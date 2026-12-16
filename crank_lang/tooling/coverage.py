"""Line and branch coverage of user modules for crank test --coverage.

The interpreter records the line of every statement it executes and the side of every branch it
enters; what could have run is read from the lowered program. Bundled modules (base:, core:) are
left out.
"""
from pathlib import Path

from crank_lang.frontend.frontend import Node
from crank_lang.frontend.modules import BUNDLED_CORE
from crank_lang.interpreter.runtime import Interpreter

# The kinds that Interpreter.execute_statement runs. drop is left out: the compiler places it.
STATEMENT_KINDS = frozenset({"bind", "destructure", "assign", "return", "expr", "if", "while", "for",
                             "unsafe", "with", "break", "continue"})


def is_arm_test(node):
    """A match arm after lowering: an if that tests the tag or the literal, with the later arms as its else."""
    return node.kind == "if" and bool(node.children) and (node.children[0].kind == "enum_is" or bool(node.attrs.get("literal_arm")))


def is_branch(node):
    """An if that the source wrote as a choice: not the scope of a match or the step of a range loop."""
    return (node.kind == "if" and not node.attrs.get("latched") and not node.attrs.get("match_scope")
            and bool(node.children) and node.children[0].kind != "literal")


def place(token): return (token.file, token.line)


class Sites:
    """What the lowered program could run, and what its tests did run.

    lines and branches hold every (file, line) and (file, line, side); executed and taken hold the
    ones that ran. side is "then" or "else" of an if, or "arm" of a match."""
    def __init__(self, typed):
        self.lines, self.branches, self.executed, self.taken = set(), set(), set(), set()
        # A body list by identity names the branch that enters it; the lowered program keeps each alive.
        self.entered = {}
        # The expression of a defer names its line: it runs when its block ends, not as a statement.
        self.deferred = {}
        self.arm_tests = set()
        seen = set()
        pending = [*typed.functions.values(), *typed.tests]
        while pending:
            item = pending.pop()
            if isinstance(item, Node):
                if id(item) in seen: continue
                seen.add(id(item))
                if item.token is not None: self.visit(item)
                pending.extend(item.children)
                pending.extend(item.attrs.values())
            elif isinstance(item, (list, tuple)): pending.extend(item)
            elif isinstance(item, dict): pending.extend(item.values())

    def visit(self, node):
        if node.kind in STATEMENT_KINDS: self.lines.add(place(node.token))
        if node.kind == "defer" and node.children:
            self.lines.add(place(node.token))
            self.deferred[id(node.children[0])] = place(node.token)
        if is_arm_test(node):
            # The line of an arm runs when the arm is chosen, not when its tag is tested.
            self.arm_tests.add(id(node))
            self.branch(node.attrs["body"], node.token, "arm")
            # The last arm (or the wildcard) has no test of its own: it is what the else holds.
            if "rest_arm" in node.attrs: self.branch(node.attrs["else"], node.attrs["rest_arm"], "arm")
        elif is_branch(node):
            self.branch(node.attrs["body"], node.token, "then")
            self.branch(node.attrs["else"], node.token, "else")

    def branch(self, body, token, side):
        key = (*place(token), side)
        self.branches.add(key)
        self.entered[id(body)] = key
        if side == "arm": self.lines.add(place(token))


class CoverageInterpreter(Interpreter):
    """An interpreter that marks in self.sites each statement, defer and branch that it runs."""
    sites = None

    def execute_statement(self, n):
        if n.kind in STATEMENT_KINDS and id(n) not in self.sites.arm_tests: self.sites.executed.add(place(n.token))
        return super().execute_statement(n)

    def block(self, body, *args, **kwargs):
        key = self.sites.entered.get(id(body))
        if key is not None:
            self.sites.taken.add(key)
            if key[2] == "arm": self.sites.executed.add(key[:2])
        return super().block(body, *args, **kwargs)

    def expr(self, n):
        line = self.sites.deferred.get(id(n))
        if line is not None: self.sites.executed.add(line)
        return super().expr(n)


def is_user_file(path):
    return not path or BUNDLED_CORE not in Path(path).resolve().parents


def report(sites, name):
    """The coverage of each user file, with the totals beside the list of files.

    A token of the root file may carry no file name; name stands in for it."""
    def user(found): return {(shown(file or name), *rest) for file, *rest in found if is_user_file(file)}
    name = shown(name)
    executed, taken = user(sites.executed), user(sites.taken)
    # A lowering may give a statement a line that no walk finds; a line that ran is a line.
    lines, branches = user(sites.lines) | executed, user(sites.branches) | taken
    files = []
    for file in sorted({file for file, _ in lines}, key=lambda file: (file != name, file)):
        own = sorted(line for path, line in lines if path == file)
        missed = [line for line in own if (file, line) not in executed]
        sides = sorted((line, side) for path, line, side in branches if path == file)
        untaken = [{"line": line, "side": side} for line, side in sides if (file, line, side) not in taken]
        files.append({"file": file, "lines": len(own), "covered": len(own) - len(missed),
                      "percent": percent(len(own) - len(missed), len(own)), "missed": missed,
                      "branches": len(sides), "branches_taken": len(sides) - len(untaken), "untaken": untaken})
    total, covered = sum(f["lines"] for f in files), sum(f["covered"] for f in files)
    return {"files": files, "lines": total, "covered": covered, "percent": percent(covered, total),
            "branches": sum(f["branches"] for f in files), "branches_taken": sum(f["branches_taken"] for f in files)}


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
    """The lines crank test --coverage prints: a summary, then each file with what did not run."""
    out = [f"coverage: {found['covered']}/{found['lines']} lines ({found['percent']}%), "
           f"branches: {found['branches_taken']}/{found['branches']}"]
    for entry in found["files"]:
        text = f"  {entry['file']}: {entry['covered']}/{entry['lines']} ({entry['percent']}%)"
        if entry["missed"]: text += f"; not run: {ranges(entry['missed'])}"
        text += f"; branches: {entry['branches_taken']}/{entry['branches']}"
        if entry["untaken"]: text += "; not taken: " + ", ".join(f"{b['line']} {b['side']}" for b in entry["untaken"])
        out.append(text)
    return out
