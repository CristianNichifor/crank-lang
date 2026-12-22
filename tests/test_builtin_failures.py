"""BUILTIN_FAILURES against the messages the sources of every backend can give.

A compiled try tells the messages of a builtin apart by their first byte and
takes an unknown one for the first; the interpreter looks the message up. So
the table must hold every message, and no two with one first byte.
"""
import ast
import builtins
import functools
import inspect
import re
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.direct_wasm import direct_wasm_io
from crank_lang.backends.c import os_host
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.error_handlers import BUILTIN_FAILURES
from crank_lang.interpreter.runtime import Interpreter

# The method of each backend that turns a call into its result, by the name.
DISPATCH = {"interpreter": (Interpreter, "dispatch_call"), "c": (CBackend, "call"), "direct": (MemoryEmitter, "invoke_call")}
# These evaluate an operand or run a destructor: what fails there is another call.
OPERANDS = {"expr", "eager", "ref", "place", "base_place", "capture_place", "borrow", "release", "destroy", "invoke"}
# These refuse the program at compile time; their text is a diagnostic.
DIAGNOSTICS = {"fail", "reject_trap_site"}
# Helpers that a backend calls through a table it filled earlier.
TABLES = {"os_collect": direct_wasm_io.install_os_helpers, "read_all": direct_wasm_io.read_all_helper}
MESSAGE = re.compile(r"[a-z]+(?: [a-z0-9]+)+")
UNKNOWN = object()
CALL = "<call>"  # stands for the node of the call, wherever it is passed


@functools.cache
def tree(function):
    return ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]


@functools.cache
def c_functions():
    """Each C runtime function with its body: the headers, the provider's too, and os_host."""
    text = "\n".join([*(path.read_text() for path in sorted((ROOT / "runtime/c").glob("*.h"))),
                      *(value for value in vars(os_host).values() if isinstance(value, str))])
    bodies = {}
    for name, body in re.findall(r"^[^\n#/ ][^\n;]*?\b(uni_\w+)\([^;{}]*\)\s*\{(.*?)(?:^\}|\}$)", text, re.M | re.S):
        bodies[name] = bodies.get(name, "") + body
    for name, body in re.findall(r"^#define (UNI_\w+_BODY)\([^)]*\)((?:[^\n]*\\\n)*[^\n]*)", text, re.M):
        bodies[name] = bodies.get(name, "") + body
    return bodies


def c_messages(code, seen):
    found = set()
    for name in set(re.findall(r"\b(?:uni_\w+|UNI_\w+_BODY)", code)) & c_functions().keys() - seen:
        seen.add(name)
        body = c_functions()[name]
        found |= set(re.findall(r'\(uni_str\)\{"([^"]*)"', body)) | c_messages(body, seen)
    return found


class Reach:
    """The messages in the code that runs for a call of one builtin.

    A test that its name or a constant argument decides selects its branch; any
    other test keeps both. Calls are followed into the backend's own methods
    and the functions of this repository.
    """
    def __init__(self, owner, builtin):
        self.owner, self.builtin, self.found, self.seen, self.c_seen = owner, builtin, set(), set(), set()

    def enter(self, function, bound):
        key = function, tuple(sorted(bound.items()))
        if key not in self.seen:
            self.seen.add(key)
            self.block(tree(function).body, dict(bound), function)

    def value(self, node, env, function):
        """The constant a node stands for, or UNKNOWN."""
        if isinstance(node, ast.Constant): return node.value
        if isinstance(node, ast.Name):
            if node.id in env: return env[node.id]
            # A local of the function is not the global of that name.
            return UNKNOWN if node.id in function.__code__.co_varnames else function.__globals__.get(node.id, UNKNOWN)
        if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
            items = [self.value(item, env, function) for item in node.elts]
            return UNKNOWN if UNKNOWN in items else tuple(items)
        return UNKNOWN

    def test(self, node, env, function):
        """True, False, or None for a test that the source does not decide."""
        if isinstance(node, ast.BoolOp):
            results = [self.test(value, env, function) for value in node.values]
            decided = isinstance(node.op, ast.Or)
            if decided in results: return decided
            return None if None in results else not decided
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            result = self.test(node.operand, env, function)
            return None if result is None else not result
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left, right = (self.value(side, env, function) for side in (node.left, node.comparators[0]))
            if not isinstance(left, str) or right is UNKNOWN: return None
            if isinstance(node.ops[0], (ast.Eq, ast.NotEq)): return (left == right) == isinstance(node.ops[0], ast.Eq)
            if isinstance(node.ops[0], (ast.In, ast.NotIn)): return (left in right) == isinstance(node.ops[0], ast.In)
        return None

    def block(self, statements, env, function):
        """Walk statements; True when none after them runs."""
        for statement in statements:
            if isinstance(statement, ast.If):
                taken = self.test(statement.test, env, function)
                if taken is None: self.scan(statement.test, env, function)
                ends = [self.block(branch, env, function)
                        for branch, runs in ((statement.body, taken is not False), (statement.orelse, taken is not True)) if runs]
                if all(ends): return True
            elif isinstance(statement, ast.ImportFrom):
                # Ask Python to load the named submodules even on a cold import.
                # Importing just the package made this depend on test order.
                module = builtins.__import__(statement.module or "", function.__globals__,
                                             fromlist=tuple(alias.name for alias in statement.names),
                                             level=statement.level)
                env.update({alias.asname or alias.name: getattr(module, alias.name) for alias in statement.names})
            elif isinstance(statement, ast.Raise): return True
            elif isinstance(statement, ast.Try):
                # The body may stop anywhere, so each handler and what follows can run.
                for part in (statement.body, *(handler.body for handler in statement.handlers), statement.orelse, statement.finalbody):
                    self.block(part, env, function)
            elif isinstance(statement, (ast.For, ast.While, ast.With)):
                for field in ("iter", "test"):
                    if hasattr(statement, field): self.scan(getattr(statement, field), env, function)
                self.block(statement.body, env, function)
                self.block(getattr(statement, "orelse", []), env, function)
            elif isinstance(statement, ast.FunctionDef): self.block(statement.body, env, function)
            elif not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)):
                self.scan(statement, env, function)
                # name, args = call_parts(n)
                if (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call)
                        and getattr(statement.value.func, "attr", None) == "call_parts"
                        and self.value(statement.value.args[0], env, function) == CALL):
                    env[statement.targets[0].elts[0].id] = self.builtin
                if isinstance(statement, ast.Return): return True
        return False

    def scan(self, node, env, function):
        if isinstance(node, ast.IfExp):
            taken = self.test(node.test, env, function)
            if taken is not False: self.scan(node.body, env, function)
            if taken is not True: self.scan(node.orelse, env, function)
            return
        if isinstance(node, ast.Compare): return
        if isinstance(node, (ast.Constant, ast.Name)):
            value = self.value(node, env, function)
            for text in value if isinstance(value, tuple) else (value,):
                if isinstance(text, str):
                    if MESSAGE.fullmatch(text): self.found.add(text)
                    self.found |= c_messages(text, self.c_seen)
            return
        if isinstance(node, ast.Attribute) and node.attr in TABLES: self.enter(TABLES[node.attr], {})
        if isinstance(node, ast.Call):
            if getattr(node.func, "attr", getattr(node.func, "id", None)) in DIAGNOSTICS and not self.local(node.func, function): return
            self.call(node, env, function)
        for child in ast.iter_child_nodes(node): self.scan(child, env, function)

    @staticmethod
    def local(callee, function):
        return isinstance(callee, ast.Name) and callee.id in function.__code__.co_varnames + function.__code__.co_cellvars

    def call(self, node, env, function):
        callee = node.func
        if isinstance(callee, ast.Attribute):
            own = isinstance(callee.value, ast.Name) and callee.value.id == "self"
            target = getattr(self.owner, callee.attr, None) if own and callee.attr not in OPERANDS else None
        else: target = self.value(callee, env, function)
        if not inspect.isfunction(target) or ROOT / "crank_lang" not in Path(target.__code__.co_filename).parents: return
        target = inspect.unwrap(target)
        # Exit verification can stop compilation with I001. Its invariant
        # descriptions are never emitted as guest failure values. Keep
        # walking the caller and the actual cleanup emission in both modes.
        if target.__module__ == "crank_lang.ir.exit_verify":
            return
        try: arguments = inspect.signature(target).bind(*([None] if isinstance(callee, ast.Attribute) else []), *node.args,
                                                        **{keyword.arg: keyword.value for keyword in node.keywords if keyword.arg})
        except TypeError: arguments = None  # a starred argument
        bound = {}
        if arguments:
            for name, parameter in arguments.signature.parameters.items():
                given = arguments.arguments.get(name)
                value = self.value(given, env, function) if isinstance(given, ast.AST) else parameter.default
                if isinstance(value, str): bound[name] = value
        self.enter(target, bound)


@functools.cache
def messages(backend, builtin):
    owner, method = DISPATCH[backend]
    reach = Reach(owner, builtin)
    reach.enter(getattr(owner, method), {"n": CALL})
    return frozenset(reach.found)


class BuiltinFailureTests(unittest.TestCase):
    def test_first_bytes_tell_the_messages_of_a_builtin_apart(self):
        for builtin, (_, _, variants) in BUILTIN_FAILURES.items():
            with self.subTest(builtin=builtin):
                self.assertEqual(len({message.encode()[0] for message in variants}), len(variants))

    def test_the_table_has_exactly_the_messages_of_the_sources(self):
        for builtin, (_, _, variants) in BUILTIN_FAILURES.items():
            with self.subTest(builtin=builtin):
                found = {backend: messages(backend, builtin) for backend in DISPATCH}
                self.assertEqual(set().union(*found.values()), set(variants), found)
                for backend, texts in found.items():
                    # Direct Wasm has no arena at a raw address; only C has the native allocator.
                    if (backend, builtin) not in {("direct", "arena_from_address"), ("direct", "native_allocator"),
                                                  ("interpreter", "native_allocator")}:
                        self.assertTrue(texts, f"{backend} names no message: the walk lost the builtin")


if __name__ == "__main__":
    unittest.main()
