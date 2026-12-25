"""Line and branch coverage of user modules for crank test --coverage.

The interpreter records the line of every statement it executes and the side of every branch it
enters; what could have run is read from the lowered program. Bundled modules (base:, core:) are
left out.
"""
from pathlib import Path

from crank_lang.frontend.frontend import Node
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.modules import BUNDLED_CORE
from crank_lang.interpreter.runtime import Interpreter, Propagate

# The kinds that Interpreter.execute_statement runs. drop is left out: the compiler places it.
STATEMENT_KINDS = frozenset({"bind", "destructure", "assign", "return", "expr", "if", "while", "for",
                             "unsafe", "with", "break", "continue"})


def is_arm_test(node):
    """A match arm after lowering: an if that tests the tag or the literal, with the later arms as its else."""
    return (node.kind == "if" and bool(node.children) and not is_catch_test(node)
            and (node.children[0].kind == "enum_is" or bool(node.attrs.get("literal_arm"))))


def is_catch_test(node):
    """The if that catch |e| lowers to: it asks the held result whether it is the error."""
    return (node.kind == "if" and bool(node.children) and node.children[0].kind == "enum_is"
            and node.children[0].attrs.get("tag") == "error")


def is_branch(node):
    """An if that the source wrote as a choice: not the scope of a match or the step of a range loop."""
    return (node.kind == "if" and not node.attrs.get("latched") and not node.attrs.get("match_scope")
            and not node.attrs.get("range_exit") and not node.attrs.get("text_search")
            and not is_catch_test(node) and bool(node.children) and node.children[0].kind != "literal")


def place(token): return (token.file, token.line)


class Sites:
    """What the lowered program could run, and what its tests did run.

    lines and branches hold every (file, line) and (file, line, side); executed and taken hold the
    ones that ran. side is "then" or "else" of an if, "arm" of a match, "loop" with "exit" or "skip"
    of a loop, or "and@COLUMN right" and "and@COLUMN short" (or likewise) of a short-circuit operator, or
    "try@COLUMN error" and "try@COLUMN value" (catch likewise) of an error exit."""
    def __init__(self, typed):
        self.lines, self.branches, self.executed, self.taken = set(), set(), set(), set()
        # A body list by identity names the branch that enters it; the lowered program keeps each alive.
        self.entered = {}
        # The expression of a defer names its line: it runs when its block ends, not as a statement.
        self.deferred = {}
        self.arm_tests = set()
        # A while by identity names the side its false condition takes; a for, the side of no item.
        self.exits, self.skips = {}, {}
        # The right operand of an and/or names the side that evaluates it; the operator, the other side.
        self.rights, self.shorts = {}, {}
        self.right_runs = {}
        # A try names the side that propagates and the side that goes on; its operand tells them
        # apart, since a try inside the operand propagates through this one without ending it.
        self.tries, self.operands, self.operand_ends = {}, set(), {}
        # Written by a lowering, not by the source: the test of a range arm, the loop of a range for.
        self.synthetic, self.range_loops = set(), set()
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
        if node.kind == "if" and node.attrs.get("range_scope"):
            self.range_loops.update(id(inner) for inner in node.attrs["body"] if inner.kind == "while")
        if node.kind == "while" or node.kind == "for": self.loop(node)
        if node.kind == "binary" and node.value in {"and", "or", "catch"} and id(node) not in self.synthetic and len(node.children) == 2:
            at = f"{node.value}@{node.token.col}"
            # The fallback of a catch runs for an error as the right operand of an and runs for true.
            right, short = ("error", "value") if node.value == "catch" else ("right", "short")
            self.rights[id(node.children[1])] = self.side(node.token, f"{at} {right}")
            self.shorts[id(node)] = (id(node.children[1]), self.side(node.token, f"{at} {short}"))
        if node.kind == "prefix" and node.value == "try" and node.children:
            at = f"try@{node.token.col}"
            self.operands.add(id(node.children[0]))
            self.tries[id(node)] = (id(node.children[0]), self.side(node.token, f"{at} error"), self.side(node.token, f"{at} value"))
        if is_catch_test(node):
            at = f"catch@{node.token.col}"
            self.branch(node.attrs["body"], node.token, f"{at} error")
            self.branch(node.attrs["else"], node.token, f"{at} value")
        if is_arm_test(node):
            if node.attrs.get("literal_arm"): self.synthetic.update(id(part) for part in nodes_of(node.children))
            # The line of an arm runs when the arm is chosen, not when its tag is tested.
            self.arm_tests.add(id(node))
            self.branch(node.attrs["body"], node.token, "arm")
            # The last arm (or the wildcard) has no test of its own: it is what the else holds.
            if "rest_arm" in node.attrs: self.branch(node.attrs["else"], node.attrs["rest_arm"], "arm")
        elif node.attrs.get("text_search"):
            # The search of a match on text (text_match.py): only the bodies of the arms are in the source.
            if "first_arm" in node.attrs: self.branch(node.attrs["body"], node.attrs["first_arm"], "arm")
            if "rest_arm" in node.attrs: self.branch(node.attrs["else"], node.attrs["rest_arm"], "arm")
        elif is_branch(node):
            self.branch(node.attrs["body"], node.token, "then")
            self.branch(node.attrs["else"], node.token, "else")

    def loop(self, node):
        """loop: the body ran. exit: the condition of a while was false. skip: a for ran no item."""
        self.branch(node.attrs["body"], node.token, "loop")
        if node.kind == "for" or id(node) in self.range_loops: self.skips[id(node)] = self.side(node.token, "skip")
        # while true leaves only by break or return: it has no false side to take.
        elif not (node.children[0].kind == "literal" and node.children[0].value is True):
            self.exits[id(node.children[0])] = self.side(node.token, "exit")

    def side(self, token, name):
        """token is a Token, or the (file, line) that a lowering kept of one."""
        key = (*(token if isinstance(token, tuple) else place(token)), name)
        self.branches.add(key)
        return key

    def branch(self, body, token, side):
        key = self.side(token, side)
        self.entered[id(body)] = key
        if side == "arm": self.lines.add(key[:2])


class CoverageInterpreter(Interpreter):
    """An interpreter that marks in self.sites each statement, defer and branch that it runs."""
    sites = None

    loop_runs = 0

    def execute_statement(self, n):
        sites = self.sites
        if n.kind in STATEMENT_KINDS and id(n) not in sites.arm_tests: sites.executed.add(place(n.token))
        skip = sites.skips.get(id(n))
        if skip is None: return super().execute_statement(n)
        before = self.loop_runs
        super().execute_statement(n)
        # A return or a fault in the body does not come here, and neither means that no item ran.
        if self.loop_runs == before: sites.taken.add(skip)

    def loop_condition(self, n):
        result = super().loop_condition(n)
        if not result and id(n) in self.sites.exits: self.sites.taken.add(self.sites.exits[id(n)])
        return result

    # Named parameters: CPython keeps a call with *args on the thread's stack, not on the heap (ProgramFrames).
    def block(self, body, initial=None, owned_values=(), drop_cells=()):
        key = self.sites.entered.get(id(body))
        if key is not None:
            self.sites.taken.add(key)
            if key[2] == "arm": self.sites.executed.add(key[:2])
            elif key[2] == "loop": self.loop_runs += 1
        return super().block(body, initial, owned_values, drop_cells)

    def expr(self, n):
        sites = self.sites
        line = sites.deferred.get(id(n))
        if line is not None: sites.executed.add(line)
        right = sites.rights.get(id(n))
        if right is not None:
            sites.taken.add(right)
            sites.right_runs[id(n)] = sites.right_runs.get(id(n), 0) + 1
        short, tried = sites.shorts.get(id(n)), sites.tries.get(id(n))
        if short is not None:
            before = sites.right_runs.get(short[0], 0)
            value = super().expr(n)
            if sites.right_runs.get(short[0], 0) == before: sites.taken.add(short[1])
        elif tried is not None:
            before = sites.operand_ends.get(tried[0], 0)
            try: value = super().expr(n)
            except Propagate:
                if sites.operand_ends.get(tried[0], 0) != before: sites.taken.add(tried[1])
                raise
            sites.taken.add(tried[2])
        else: value = super().expr(n)
        if id(n) in sites.operands: sites.operand_ends[id(n)] = sites.operand_ends.get(id(n), 0) + 1
        return value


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
