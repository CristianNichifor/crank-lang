"""Experimental language frontend: lossless tokens, AST, structured diagnostics."""
from __future__ import annotations
from dataclasses import dataclass, field
import copy
import functools
import operator
import re
import sys
import weakref
from itertools import islice
from crank_lang.frontend.builtin_registry import BUILTINS, having
from crank_lang.semantics import affine
from array import array
from copy import deepcopy, _keep_alive
from crank_lang.frontend.interner import Interner, NO_ID
from crank_lang.integer_types import (FIXED_WIDTH_INTEGERS, INTEGER_RANGES, INTEGER_TYPES,
                                      LANGUAGE_INTEGERS)

_NONE_TYPE = type(None)


def _deepcopy_atomics_ignore_memo():
    sentinel = object()
    representatives = ("crank", 987654321, True, 1.25, b"crank", None)
    return all(deepcopy(value, {id(value): sentinel}) is value
               for value in representatives)


_COPY_ATOMICS_IGNORE_MEMO = _deepcopy_atomics_ignore_memo()


def _copy_ast_record(value, memo):
    """Copy the compiler's dict-backed AST records without reconstruction overhead.

    Register first so shared tokens, metadata aliases and cycles retain their
    identity within the new graph. Types remain immutable through Ty's hook.
    """
    if type(value) is Node and _COPY_ATOMICS_IGNORE_MEMO and id(value) not in memo:
        return _copy_value(value, memo)  # the same registrations, on the inlined path
    result = object.__new__(type(value))
    memo[id(value)] = result
    state = vars(value)
    # Inlined copying assumes atomics bypass the memo, as deepcopy does here.
    result.__dict__ = (_copy_value(state, memo) if _COPY_ATOMICS_IGNORE_MEMO
                       else deepcopy(state, memo))
    return result


_MISSING = object()
_NEW = object.__new__
_TOKEN_FIELDS = ("kind", "text", "start", "end", "line", "col", "file")
_AFFINE = affine.Affine


def _copy_value(value, memo):
    """deepcopy(value, memo) with the AST's container and record types inlined.

    The memo is shared with copy.deepcopy, which still handles every other
    type, so aliasing across the whole graph is unchanged: node and token
    identities, state dict aliases and cycles are memoized exactly as deepcopy
    does. Originals stay reachable from the root being copied, so their ids
    cannot be reused and they need no keep-alive entries. Atomic types are
    recognised by identity, never by hashing a value's type.

    A node copies its own token, lists and dicts (children, attrs) in place,
    in field order and with the registrations the separate branches make, so
    a node costs one frame per nesting level. A lexer token is still built by
    its constructor, so a copy has the layout the Token branch gives it.
    """
    cls = type(value)
    # Callers filter the common atomics, so test the record types first.
    if not (cls is Node or cls is Token or cls is list or cls is dict) and (
            cls is str or cls is int or cls is bool or cls is _NONE_TYPE
            or cls is float or cls is bytes):
        return value
    key = id(value)
    result = memo.get(key, _MISSING)
    if result is not _MISSING:
        return result
    if cls is Node:
        result = memo[key] = _NEW(Node)
        state = value.__dict__
        copied = memo.get(id(state), _MISSING)
        if copied is _MISSING:
            # Populate the new instance's own dictionary so it can share
            # field names with other nodes. Register it before descending:
            # metadata may point back to the live state dictionary.
            copied = memo[id(state)] = result.__dict__
            for k, v in state.items():
                if type(k) is not str: k = _copy_value(k, memo)
                kind = type(v)
                if kind is str or kind is int or kind is bool or kind is _NONE_TYPE:
                    copied[k] = v
                    continue
                if kind is list:
                    held = memo.get(id(v), _MISSING)
                    if held is _MISSING:
                        held = memo[id(v)] = []
                        for item in v:
                            kind = type(item)
                            held.append(item if kind is str or kind is int or kind is bool
                                        or kind is _NONE_TYPE else _copy_value(item, memo))
                    copied[k] = held
                elif kind is dict:
                    held = memo.get(id(v), _MISSING)
                    if held is _MISSING:
                        held = memo[id(v)] = {}
                        for name, item in v.items():
                            if type(name) is not str: name = _copy_value(name, memo)
                            kind = type(item)
                            if kind is str or kind is int or kind is bool or kind is _NONE_TYPE:
                                held[name] = item
                            elif kind is Ty or kind is _AFFINE:
                                held[name] = memo.get(id(item), item)
                            else:
                                held[name] = _copy_value(item, memo)
                    copied[k] = held
                elif kind is Token:
                    held = memo.get(id(v), _MISSING)
                    if held is _MISSING:
                        fields = v.__dict__
                        if len(fields) == 7 and id(fields) not in memo:
                            kind, text, start, end, line, col, file = fields.values()
                            if (type(kind) is str and type(text) is str and type(start) is int
                                    and type(end) is int and type(line) is int and type(col) is int
                                    and type(file) is str and tuple(fields) == _TOKEN_FIELDS):
                                # Built as the Token branch builds it: a copied state dict
                                # is cheaper to make, but larger and slower to read later.
                                held = memo[id(v)] = Token(kind, text, start, end, line, col, file)
                                memo[id(fields)] = held.__dict__
                            else:
                                held = _copy_value(v, memo)
                        else:
                            held = _copy_value(v, memo)
                    copied[k] = held
                else:
                    copied[k] = _copy_value(v, memo)
        else:
            result.__dict__ = copied
        return result
    if cls is list:
        result = memo[key] = []
        append = result.append
        for item in value:
            kind = type(item)
            append(item if kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                   else _copy_value(item, memo))
        return result
    if cls is dict:
        result = memo[key] = {}
        for k, v in value.items():
            if type(k) is not str: k = _copy_value(k, memo)
            kind = type(v)
            result[k] = (v if kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                         else _copy_value(v, memo))
        return result
    if cls is Token:
        state = value.__dict__
        if id(state) not in memo:
            if len(state) == 7:
                # Lexer tokens: seven atomic fields in declaration order.
                kind, text, start, end, line, col, file = state.values()
                if (type(kind) is str and type(text) is str and type(start) is int
                        and type(end) is int and type(line) is int and type(col) is int
                        and type(file) is str and tuple(state) == _TOKEN_FIELDS):
                    result = memo[key] = Token(kind, text, start, end, line, col, file)
                    memo[id(state)] = result.__dict__
                    return result
            for k, v in state.items():
                kind = type(v)
                if type(k) is not str or not (
                        kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                        or kind is float or kind is bytes):
                    break
            else:
                result = memo[key] = object.__new__(Token)
                result.__dict__ = memo[id(state)] = state.copy()
                return result
        return _copy_ast_record(value, memo)
    if cls is Ty or cls is _AFFINE:
        return value  # Types and their affine lengths are immutable.
    return deepcopy(value, memo)


def clone_ast(value):
    """Return copy.deepcopy(value) for compiler AST graphs without its dispatch.

    This is the entry for call sites that own a fresh memo; copy.deepcopy
    reaches the same copier through the Node and Token hooks.
    """
    if not _COPY_ATOMICS_IGNORE_MEMO:
        return deepcopy(value)
    return (_copy_owned if _PRIVATE_REFERENCES else _copy_value)(value, {})


def forget_declaration(function):
    """Take the identity of the source declaration from a function made out of it.

    A session numbers bindings by that identity, so two copies that hold it
    collide. A copy without one is compiled again on each request."""
    for key in ("source_declaration_id", "function_instance_id", "source_signature_sha256",
                "source_body_sha256", "source_location_sha256", "source_spelling_sha256"):
        function.attrs.pop(key, None)


def _private_references():
    """What sys.getrefcount reports for a container that only its owner and one local hold.

    CPython 3.14 lends a local to a call; earlier versions pass a reference of
    their own. Zero, where counts say nothing about aliases, keeps _copy_value.
    A larger count than this only means that the copier registers the container."""
    if sys.implementation.name != "cpython" or not getattr(sys, "_is_gil_enabled", lambda: True)():
        return 0
    return 2 if sys.version_info >= (3, 14) else 3


_PRIVATE_REFERENCES = _private_references()
_NODE_FIELDS = ("kind", "token", "value", "children", "attrs")
_references = sys.getrefcount


class _TemplateMemo(dict):
    """For private syntax snapshots whose source positions are read-only."""


def _snapshot_template(declaration):
    """Keep separate syntax before checking writes into a declaration.

    Closure templates and editor-private generic expansion can share plain
    lexer tokens. Generated tokens with a made_at link or extra state still
    take the ordinary graph copier. Specializations get their own tokens.
    """
    if not (_COPY_ATOMICS_IGNORE_MEMO and _PRIVATE_REFERENCES):
        return clone_ast(declaration)
    return _copy_owned(declaration, _TemplateMemo())


def _copy_owned(value, memo):
    """_copy_value for a memo that clone_ast made, which holds nothing its caller put there.

    A state dictionary, children list or attrs dictionary that nothing but its
    node refers to cannot be met again, so it needs no memo entry. Leaving out
    the entry of a state dictionary also leaves the copy without a dictionary
    object of its own: its fields stay inline. Anything that has another holder
    or an unusual shape takes _copy_value's path with the same memo.
    """
    cls = type(value)
    key = id(value)
    result = memo.get(key, _MISSING)
    if result is not _MISSING:
        return result
    if cls is Node:
        state = value.__dict__
        if _references(state) > _PRIVATE_REFERENCES or tuple(state) != _NODE_FIELDS:
            return _copy_value(value, memo)
        kind, token, held, children, attrs = value.kind, value.token, value.value, value.children, value.attrs
        if type(kind) is not str or type(children) is not list or type(attrs) is not dict:
            return _copy_value(value, memo)
        result = memo[key] = _NEW(Node)
        result.kind = kind
        # The recursive copy already checks this token in the memo.
        result.token = _copy_owned(token, memo)
        kind = type(held)
        result.value = (held if kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                        else _copy_owned(held, memo))
        shared = _references(children) > _PRIVATE_REFERENCES
        copied = memo.get(id(children), _MISSING) if shared else _MISSING
        if copied is _MISSING:
            copied = []
            if shared: memo[id(children)] = copied
            result.children = copied
            for item in children:
                kind = type(item)
                copied.append(item if kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                              else _copy_owned(item, memo))
        else:
            result.children = copied
        shared = _references(attrs) > _PRIVATE_REFERENCES
        copied = memo.get(id(attrs), _MISSING) if shared else _MISSING
        if copied is _MISSING:
            copied = {}
            if shared: memo[id(attrs)] = copied
            result.attrs = copied
            for name, item in attrs.items():
                if type(name) is not str: name = _copy_owned(name, memo)
                kind = type(item)
                copied[name] = (item if kind is Ty or kind is str or kind is int or kind is bool
                                or kind is _NONE_TYPE or kind is _AFFINE else _copy_owned(item, memo))
        else:
            result.attrs = copied
        return result
    if cls is Token:
        state = value.__dict__
        if _references(state) <= _PRIVATE_REFERENCES and len(state) == 7:
            kind, text, start, end, line, col, file = state.values()
            if (type(kind) is str and type(text) is str and type(start) is int
                    and type(end) is int and type(line) is int and type(col) is int
                    and type(file) is str and tuple(state) == _TOKEN_FIELDS):
                if type(memo) is _TemplateMemo:
                    memo[key] = value
                    return value
                result = memo[key] = Token(kind, text, start, end, line, col, file)
                return result
        return _copy_value(value, memo)
    if cls is list:
        result = memo[key] = []
        for item in value:
            kind = type(item)
            result.append(item if kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                          else _copy_owned(item, memo))
        return result
    if cls is dict:
        result = memo[key] = {}
        for name, item in value.items():
            if type(name) is not str: name = _copy_owned(name, memo)
            kind = type(item)
            result[name] = (item if kind is str or kind is int or kind is bool or kind is _NONE_TYPE
                            else _copy_owned(item, memo))
        return result
    return _copy_value(value, memo)

@dataclass
class Token:
    kind: str
    text: str
    start: int
    end: int
    line: int
    col: int
    file: str = ""
    made_at = None  # of a token in text the compiler wrote: the token of the source it was written for

    def __deepcopy__(self, memo):
        if type(self) is not Token:
            return _copy_ast_record(self, memo)
        if id(self) in memo:
            return memo[id(self)]
        state = vars(self)
        if type(state) is not dict or id(state) in memo:
            return _copy_ast_record(self, memo)
        for k, v in state.items():
            kind = type(v)
            if (type(k) is not str
                    or not (kind is str or kind is int or kind is bool or kind is float
                            or kind is bytes or kind is _NONE_TYPE)
                    or not (_COPY_ATOMICS_IGNORE_MEMO
                            or (id(k) not in memo and id(v) not in memo))):
                return _copy_ast_record(self, memo)
        result = object.__new__(Token)
        memo[id(self)] = result
        result.__dict__ = state.copy()
        memo[id(state)] = result.__dict__
        _keep_alive(state, memo)
        return result

def made_token(program):
    """A new token for what the compiler makes once for a whole program: the first declaration of the entry.

    The token of the program is that of its first module, which another import can change. Without
    a loader there is one source, and its token serves."""
    return copy.copy(program.attrs.get("made_at", program.token))

def entry_place(entry, declarations):
    """The token of the first of declarations in the file entry, else its start."""
    return next((node.token for node in declarations if node.token.file == entry), None) or Token("id", "", 0, 0, 1, 1, entry)

@dataclass
class Diagnostic:
    code: str
    message: str
    token: Token
    hint: str = ""
    notes: tuple[tuple[str, Token], ...] = ()
    # Only a consequence of an error that was reported before: closures.report drops it then.
    follows: bool = False

    def __post_init__(self):
        # Text the compiler wrote is no source a user can open.
        def written(token): return token.made_at or token if token is not None else None  # some faults have no place
        self.token = written(self.token)
        if self.notes: self.notes = tuple((message, written(token)) for message, token in self.notes)

    def issue(self):
        def location(token):
            return {"line": token.line, "column": token.col, "start": token.start, "end": token.end}
        result = {"code": self.code, "message": self.message, **location(self.token), "hint": self.hint}
        if self.notes:
            result["notes"] = [{"message": message, "file": token.file, **location(token)}
                               for message, token in self.notes]
        return result

    @staticmethod
    def excerpt(token, source, filename, label):
        if token.file:
            from pathlib import Path
            filename = token.file
            source = Path(filename).read_text()
        lines = source.splitlines()
        line = lines[token.line - 1] if token.line <= len(lines) else ""
        caret = " " * (token.col - 1) + "^" * max(1, min(len(token.text), 30))
        return f"{filename}:{token.line}:{token.col}: {label}\n  {line}\n  {caret}"

    def render(self, source, filename):
        severity = "warning" if self.code.startswith("W") else "error"
        lines = [self.excerpt(self.token, source, filename, f"{severity}[{self.code}]: {self.message}")]
        lines.extend(self.excerpt(token, source, filename, f"note: {message}") for message, token in self.notes)
        if self.hint: lines.append(f"  help: {self.hint}")
        return "\n".join(lines)

def in_source_order(diagnostics):
    """Each diagnostic once, by its place. The copies of a generic function repeat what is at one place."""
    placed = {(d.token.file or "", d.token.line, d.token.col, d.code, d.message, d.hint): d for d in diagnostics}
    return [placed[place] for place in sorted(placed)]

class Fault(Exception):
    def __init__(self, code, message, token, hint="", *, notes=()):
        message = message.replace("@c.", "c.")  # the symbol that the c namespace binds
        self.diagnostic = Diagnostic(code, message, token, hint, notes)
        self.more = ()  # further diagnostics that one pass found together
        super().__init__(message)
    @property
    def diagnostics(self): return [self.diagnostic, *self.more]

@dataclass
class Node:
    kind: str
    token: Token
    value: object = None
    children: list = field(default_factory=list)
    attrs: dict = field(default_factory=dict)
    def __deepcopy__(self, memo):
        return _copy_ast_record(self, memo)
    def dump(self):
        token = self.token
        record = {"kind": self.kind, "line": token.line, "column": token.col, "file": token.file,
                  "start": token.start, "end": token.end, "value": _dump_ast_value(self.value),
                  "children": _dump_ast_value(self.children)}
        for name, value in self.attrs.items():
            record[name] = _dump_ast_value(value)
        return record


def _dump_ast_value(value):
    kind = type(value)
    if kind is str or kind is int or kind is bool or kind is float or kind is _NONE_TYPE:
        return value
    if isinstance(value, Node):
        return value.dump()
    if isinstance(value, (list, tuple)):
        return [_dump_ast_value(item) for item in value]
    if isinstance(value, Token):
        return {"line": value.line, "column": value.col, "file": value.file}
    if isinstance(value, dict):
        return {key: _dump_ast_value(item) for key, item in value.items()}
    if isinstance(value, (Ty, affine.Affine)):
        return str(value)
    if isinstance(value, StaticTable):
        return value.symbol
    return value


@dataclass(frozen=True)
class Ty:
    name: str
    elem: Ty | None = None
    size: int | affine.Affine | None = None
    args: tuple[Ty, ...] = ()
    def __deepcopy__(self, memo):
        return self  # Types and their affine lengths are immutable.

    def __str__(self):
        if self.name == "@simd.Vector": return f"simd.Vector({self.elem}, {self.size})"
        if self.name == "array": return f"[{self.size}]{self.elem}"
        if self.name == "slice": return f"[]{self.elem}"
        if self.name == "buffer": return f"{'Slab' if self.size == 'slab' else 'Buffer'}({self.elem})"
        if self.size == "id": return f"Id({self.elem})"
        if self.size in {"task.Cancel", "task.Executor", "time.Clock", "time.Instant", "time.Duration"}: return self.size
        if self.name == "error": return f"{self.size or ''}!{self.elem}"
        if self.name == "ref": return f"ref {self.elem}"
        if self.name == "fn" and self.size == "own": return f"own fn({', '.join(map(str, self.args))})" + ("" if self.elem == VOID else f" -> {self.elem}")
        if self.name == "fn": return f"fn({', '.join(map(str, self.args))})" + ("" if self.elem == VOID else f" -> {self.elem}")
        if self.args: return f"{self.name}({', '.join(map(str, self.args))})"
        return self.name


VOID = Ty("void")
BOOL = Ty("bool")
# task.Cancel: an i64 at run time, nominal in the checker, so no integer passes
# where a token is expected. 0 running, 1 cancelled, 2 deadline exceeded; from 4
# up a deadline still running, read live by task.check: (deadline + 2) * 2 + the
# raw time.Clock (see task_forms.live_deadline).
TASK_CANCEL = Ty("i64", None, "task.Cancel")
# time.Clock: a u8 at run time (0 test clock reading 0, 1 host monotonic), nominal.
TIME_CLOCK = Ty("u8", None, "time.Clock")
# time.Instant: a reading of a time.Clock, an i64 of nanoseconds at run time, nominal. Only time.now makes one.
TIME_INSTANT = Ty("i64", None, "time.Instant")
# time.Duration: a span between two instants, an i64 of nanoseconds at run time, nominal.
TIME_DURATION = Ty("i64", None, "time.Duration")
# task.Executor: a u8 at run time (0 runs tasks on the caller, 1 may use the thread pool), nominal.
TASK_EXECUTOR = Ty("u8", None, "task.Executor")
# The types that are numbers at run time and names in the checker: a value comes only from the
# functions of its own module. No literal, constant, cast, zero value or C function makes one, and no
# operator, index or builtin for numbers reads one (is_token). size -> the error of an attempt.
TOKEN_NUMBERS = {
    "id": ("E249", "An Id is not a number: use id_index to read it; only slab_push creates one"),
    "task.Cancel": ("E103", "task.Cancel is not a number: a token comes only from task.cancel_token or task.never_cancelled"),
    "time.Clock": ("E103", "time.Clock is not a number: a clock comes only from time.monotonic(host) or time.test_clock"),
    "task.Executor": ("E103", "task.Executor is not a number: an executor comes only from task.sequential() or task.parallel(host)"),
    "time.Instant": ("E103", "time.Instant is not a number: an instant comes only from time.now(clock); subtract two for a time.Duration"),
    "time.Duration": ("E103", "time.Duration is not a number: make one with time.from_nanos, time.from_millis or time.from_seconds and read it with time.as_nanos"),
}
_TIME_ORDERING = frozenset({"<", "<=", ">", ">="})
_TIME_COUNT = Ty("i64")  # what scales a time.Duration


def time_assignment(operator, place):
    """The type of the right side of place operator= value for a time.Instant or time.Duration place, else None."""
    if operator in {"+=", "-="} and place in (TIME_INSTANT, TIME_DURATION): return TIME_DURATION
    if operator in {"*=", "/="} and place == TIME_DURATION: return _TIME_COUNT
    return None


def time_arithmetic(operator, left, right):
    """The type of left operator right when the operator is one that time.Instant and time.Duration have, else None.

    Instant - Instant = Duration, Instant +/- Duration = Instant, Duration + Instant = Instant, Duration +/- Duration = Duration,
    Duration * i64 = i64 * Duration = Duration / i64 = Duration.
    """
    if operator == "*" and (left, right) in ((TIME_DURATION, _TIME_COUNT), (_TIME_COUNT, TIME_DURATION)): return TIME_DURATION
    if operator == "/" and (left, right) == (TIME_DURATION, _TIME_COUNT): return TIME_DURATION
    if operator == "-":
        if left == TIME_INSTANT: return TIME_DURATION if right == TIME_INSTANT else TIME_INSTANT if right == TIME_DURATION else None
        return TIME_DURATION if left == right == TIME_DURATION else None
    if operator == "+":
        if left == TIME_DURATION: return right if right in (TIME_INSTANT, TIME_DURATION) else None
        return TIME_INSTANT if left == TIME_INSTANT and right == TIME_DURATION else None
    return None


def is_token(ty):
    """True for a number type whose values only its own module makes: Id, task.Cancel, time.Clock, time.Instant, time.Duration, task.Executor."""
    return ty.size is not None and ty.size in TOKEN_NUMBERS


def cell_element(ty):
    """An element of atomic.AtomicCell; not a token, because wrapping_add would make another one."""
    return ty.name in ATOMIC_CELL_TYPES and not is_token(ty)


INT = Ty("i32")
FLOAT = Ty("f64")
STRING = Ty("str")
BYTE_BUILDER = Ty("ByteBuilder")
_USIZE = Ty("usize")
_TYPE_TYPE = Ty("Type")
NUMBERS = LANGUAGE_INTEGERS | {"f32", "f64"}
TYPES = NUMBERS | {"bool", "str", "void", "Type", "ByteBuilder", "Arena", "NativeAllocator", "Allocator", "SystemAllocator", "EnvPtr"}
# EnvPtr is a compiler-only, non-owning address. It points into a closure
# arena for own fn, or at the receiver of a call-scoped trait view.
# The paired code word determines the exact type when reading the address.
ENV_POINTER = "EnvPtr"
CLOSURE_ENV_INTRINSICS = frozenset({"closure_env_address", "closure_env_read"})
BUFFER_TYPE_OPERANDS = {"buffer", "buffer.reserve", "slab_reserve"}
SLAB_INTRINSICS = {"slab_reserve", "slab_push", "slab_clear", "id_index"}
# Checker membership tests on hot paths; spelled once instead of per call.
_SCALAR_NAMES = frozenset(NUMBERS | {"bool"})
_VIEWED_NAMES = frozenset({"array", "buffer", "slice"})
ATOMIC_CELL_TYPES = NUMBERS | {"bool"}
ATOMIC_ORDERS = frozenset({"relaxed", "sequentially_consistent", "acquire", "release", "acquire_release"})
ATOMIC_SAFE_ORDERS = frozenset({"relaxed", "sequentially_consistent"})
_ATOMIC_OPERATION_NAME = re.compile(r"(load|store|swap|compare_exchange|wrapping_add)$")
_ATOMIC_ORDER_TYPE = re.compile(r"(^|_)MemoryOrder$")
_PRINTABLE_SCALARS = frozenset(NUMBERS | {"bool", "str"})
_NUMERIC_LITERAL_TYPES = frozenset({int, float})


def _numeric_literal(node):
    if node.kind == "prefix" and node.value == "-" and node.children: node = node.children[0]
    return node.kind == "literal" and type(node.value) in _NUMERIC_LITERAL_TYPES


_BYTE_VIEW = Ty("slice", Ty("u8"))


def _string_literal(node):
    return node.kind == "literal" and type(node.value) is str


def _place_text(node):
    """A place as the source writes it, with ... for a part that is not a plain name or number."""
    if node.kind == "name": return re.sub(r"\bm\d+__", "", str(node.value))
    if node.kind == "literal" and type(node.value) is int: return str(node.value)
    if node.kind == "deref": return _place_text(node.children[0])
    if node.kind == "member": return f"{_place_text(node.children[0])}.{node.value}"
    if node.kind == "index": return f"{_place_text(node.children[0])}[{_place_text(node.children[1])}]"
    return "..."


def _untyped_argument(parameter, arg):
    """Whether arg takes its type from the parameter: a literal, or a constructor without type arguments."""
    return _numeric_literal(arg) or "open_data" in arg.attrs or parameter.attrs["type"].name == "slice" and _string_literal(arg)


def _static_view(node):
    """Whether node is a view of static data: view(s) of a str, also of a literal written alone, or TABLE[a..b] of a constant."""
    if node.kind == "slice": return node.children[0].kind == "static_table" or _static_view(node.children[0])
    if node.kind != "call" or node.children[0].value != "view" or len(node.children) != 2: return False
    return _string_literal(node.children[1]) or node.children[1].attrs.get("resolved") == STRING


KEY_POLICY_INTRINSICS = frozenset({"key_hash", "key_equal", "key_policy_check"})
OS_INTRINSIC_MEMBERS = {"args", "env"}
OS_INTRINSICS = {"os." + member for member in OS_INTRINSIC_MEMBERS}
TYPE_OPERAND_POSITIONS = {"buffer": 0, "buffer.reserve": 0, "slab_reserve": 0, "arena_reserve": 1, "allocator_reserve": 1,
                          "allocator_buffer": 1, "allocator_slab_reserve": 1, "closure_env_read": 1, "int.truncate": 0, "int.convert": 0, "load_little_endian": 1, "store_little_endian": 1}
# The builtins that make fresh storage, with the allocator's place among the arguments: after the
# type, before the values. The operation beside each name is the IR's, for any provider but the
# system heap (ir/allocator_lowering.py).
ALLOCATOR_FORMS = {"buffer": "allocator_buffer", "buffer.fill": "allocator_buffer_fill", "buffer.reserve": "allocator_reserve",
                   "clone": "allocator_clone", "slab_reserve": "allocator_slab_reserve", "byte_builder.with_capacity": "allocator_byte_builder_with_capacity"}
ALLOCATOR_NAMES = {**{operation: name for name, operation in ALLOCATOR_FORMS.items()}, "arena_reserve": "buffer.reserve",
                   "byte_builder.with_capacity_in": "byte_builder.with_capacity"}
ALLOCATOR_POSITIONS = {"buffer": 1, "buffer.fill": 0, "buffer.reserve": 1, "clone": 0, "slab_reserve": 1, "byte_builder.with_capacity": 0}
_ALLOCATING_CALLS = {"buffer": "buffer(T, mut allocator, length)", "buffer.fill": "buffer.fill(mut allocator, length, value)",
                     "buffer.reserve": "buffer.reserve(T, mut allocator, capacity)", "clone": "clone(mut allocator, value)",
                     "slab_reserve": "slab_reserve(T, mut allocator, capacity)",
                     "byte_builder.with_capacity": "byte_builder.with_capacity(mut allocator, capacity)"}
ALLOCATOR_TYPES = {"Arena", "NativeAllocator", "Allocator", "SystemAllocator"}
# Traps that all four backends report, by the name a test expects them with
# (test "..." traps index_out_of_bounds); reports keep the code. The others are
# interpreter limits (R001, R003, R099) and interpreter-only raw pointer checks.
PORTABLE_TRAPS = {"integer_overflow": "R002", "index_out_of_bounds": "R004", "division_by_zero": "R005",
                  "wrong_variant": "R006", "invalid_shift": "R007",
                  "identities_exhausted": "R009", "assertion_failed": "R010", "stack_overflow": "R011",
                  "invalid_pointer": "R030", "pointer_out_of_bounds": "R031"}
ALLOCATOR_INTRINSICS = {"native_allocator", "system_allocator", "allocator_of", "allocator_read_stdin", "allocator_read_file"} | set(ALLOCATOR_FORMS.values())
# Core-only host I/O primitives (HOST-ABI.md).
HOST_CANCELLABLE_IO = {
    "host_file_read_cancel": "host_file_read",
    "host_file_read_at_cancel": "host_file_read_at",
    "host_file_write_cancel": "host_file_write",
    "host_stdin_read_cancel": "host_stdin_read",
    "host_stream_write_cancel": "host_file_write",
}
HOST_NETWORK_GRANT_INTRINSICS = frozenset({'host_net_grant_claim', 'host_net_grant_read', 'host_net_grant_write', 'host_net_grant_close', 'host_net_grant_wait'})
# Operations on the listener that the launcher bound (core/listener.crk). Its own permission: listen.
HOST_NETWORK_LISTEN = 'host_net_listen'
# Operations on the table of core/server.crk, which holds the sockets: anything but a transfer, a read, a write.
HOST_NETWORK_SERVE = frozenset({'host_net_serve', 'host_net_serve_read', 'host_net_serve_write'})
HOST_FILE_INTRINSICS = frozenset({"host_net_read_cancel", "host_net_write_cancel", "host_net_take", "host_net_read", "host_net_write", "host_net_close",
                                  "host_file_writeback", "host_file_sync_data",
                                  "host_path_open", "host_file_sync", "host_file_modified_ns", "host_file_size", "host_file_kind", "host_file_truncate", "host_dir_create", "host_dir_change", "host_dir_rename", "host_dir_mode", "host_file_read", "host_file_read_at", "host_file_write", "host_file_close", "host_stdin_read", "host_random_fill",
                                  "host_dir_open", "host_dir_open_file", "host_dir_lock", "host_dir_list", "host_process_pipeline", "host_process_run", "host_process_inherit", "host_process_start", "host_process_stop", "host_process_wait_any", "host_process_read", "host_process_close"}) | frozenset(HOST_CANCELLABLE_IO)
HOST_LEAVES = {"stdin", "stdout", "stderr", "files", "anywhere", "process"}
def is_host(declaration):
    """Whether this is the Host record of core.host: the capability type with these fields."""
    return (declaration.kind == "type" and bool(declaration.attrs.get("capability"))
            and {f.value for f in declaration.children} == HOST_LEAVES)
# For a local of type Arena the IR has direct operations: buffer.reserve is arena_reserve there.
ARENA_FORMS = {"buffer.reserve": "arena_reserve", "byte_builder.with_capacity": "byte_builder.with_capacity_in"}
ARENA_INTRINSICS = {"arena", "arena_from_slice", "arena_from_address", "arena_remaining", "arena_reset"} | set(ARENA_FORMS.values())
BUFFER_INDEXED_MUTATION_INTRINSICS = {"buffer.replace", "buffer.swap_remove", "buffer.swap"}
BUFFER_MUTATION_INTRINSICS = {"buffer.push", "buffer.pop", "buffer.grow", "buffer.append", "buffer.extend", "buffer.truncate"} | BUFFER_INDEXED_MUTATION_INTRINSICS
# buffer.f and byte_builder.f operations, spelled qualified at the call site like int.f.
BUFFER_INTRINSICS = frozenset(BUFFER_MUTATION_INTRINSICS | {"buffer.capacity", "buffer.fill", "buffer.reserve"})
BYTE_BUILDER_MUTATION_INTRINSICS = {"byte_builder.reserve", "byte_builder.append_slice", "byte_builder.clear"}
BYTE_BUILDER_INSPECTION_INTRINSICS = {"byte_builder.len", "byte_builder.capacity"}
BYTE_BUILDER_INTRINSICS = BYTE_BUILDER_MUTATION_INTRINSICS | BYTE_BUILDER_INSPECTION_INTRINSICS | {
    "byte_builder.with_capacity", "byte_builder.into_bytes",
}
# base:int and base:float operations, spelled qualified at the call site.
INT_BINARY_INTRINSICS = frozenset({"int.wrapping_add", "int.wrapping_sub", "int.wrapping_mul", "int.rotate_left", "int.rotate_right",
                                   "int.wrapping_shift_left", "int.saturating_add", "int.saturating_sub", "int.saturating_mul",
                                   "int.floor_div", "int.floor_rem", "int.checked_add", "int.checked_sub", "int.checked_mul"})
CONSTANT_OPERATORS = frozenset({"+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>"})
def combine_constants(op, a, b):
    """The exact value of a op b, or None where the operation traps in every type."""
    if op == "+": return a + b
    if op == "-": return a - b
    if op == "*": return a * b
    if op == "&": return a & b
    if op == "|": return a | b
    if op == "^": return a ^ b
    if op in {"<<", ">>"}: return None if not 0 <= b < 64 else a << b if op == "<<" else a >> b
    if b == 0: return None
    quotient = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)
    return quotient if op == "/" else a - b * quotient
def constant_integer(n):
    """The exact value of an integer literal expression that has one in every type (so without ~), else None."""
    if n.kind == "literal": return n.value if type(n.value) is int else None
    if n.kind == "prefix" and n.value == "-":
        value = constant_integer(n.children[0])
        return None if value is None else -value
    if n.kind == "binary" and n.value in CONSTANT_OPERATORS:
        a, b = (constant_integer(child) for child in n.children)
        return None if a is None or b is None else combine_constants(n.value, a, b)
    return None
def literal_arithmetic(n, ty=None):
    """Whether n is arithmetic on integer literals alone, which takes its type from where it stands.
    A named constant has a type of its own and counts only where that is ty."""
    # Most arithmetic chains have a nonliteral leftmost operand. Descend
    # to it without a generator or recursive call per operator. Inspect
    # right operands in source order only if the left side passed.
    pending = None
    while True:
        if n.kind == "literal":
            if type(n.value) is not int or n.attrs.get("constant_type") not in (None, ty): return False
            if not pending: return True
            n = pending.pop()
        elif n.kind == "prefix" and n.value in {"-", "~"}:
            n = n.children[0]
        elif n.kind == "binary" and n.value in CONSTANT_OPERATORS:
            if pending is None: pending = []
            pending.append(n.children[1])
            n = n.children[0]
        else:
            return False
# Return number.Error!T, failing with Overflow where the exact result leaves the type.
# int.convert(T, x) is the same for a value of another integer type: x itself, or Overflow.
INT_CHECKED_INTRINSICS = frozenset({"int.checked_add", "int.checked_sub", "int.checked_mul", "int.convert"})
# Return a checker-owned record per unsigned type: int.Carry(T) {value, carry}, int.Wide(T) {low, high}.
INT_WIDE_INTRINSICS = frozenset({"int.add_carry", "int.mul_wide"})
INT_WIDE_RECORDS = {"Carry": (("value", None), ("carry", "bool")), "Wide": (("low", None), ("high", None))}
INT_WIDE_RECORD_NAME = re.compile(r"int\.(Carry|Wide)\((u32|u64)\)")
INT_UNARY_INTRINSICS = frozenset({"int.count_ones", "int.leading_zeros", "int.trailing_zeros", "int.byte_swap"})
# Take a type operand and fold to a constant in the checker, so no backend sees them.
INT_TYPE_INTRINSICS = frozenset({"int.min_value", "int.max_value"})
# The second operand is a count that must be in 0..width-1, or a divisor that must be nonzero.
INT_COUNT_INTRINSICS = frozenset({"int.rotate_left", "int.rotate_right", "int.wrapping_shift_left"})
INT_DIVISION_INTRINSICS = frozenset({"int.floor_div", "int.floor_rem"})
TRAPPING_NUMERIC_INTRINSICS = INT_COUNT_INTRINSICS | INT_DIVISION_INTRINSICS
FLOAT_INTRINSICS = frozenset({"float.sqrt"})
NUMERIC_INTRINSICS = INT_BINARY_INTRINSICS | INT_UNARY_INTRINSICS | INT_TYPE_INTRINSICS | FLOAT_INTRINSICS | INT_WIDE_INTRINSICS | {"int.truncate", "int.convert"}
# Builtins that only compute a scalar from their scalar arguments: no allocation, output, state or
# owner effect (some trap). Every pass that sorts builtins by effect takes them from here, so a
# new one cannot be known to one pass and missing from another (tests/test_builtin_registry.py).
FLOAT_BITS_INTRINSICS = frozenset({"f64_to_bits", "f32_to_bits", "f64_from_bits", "f32_from_bits"})
PURE_SCALAR_INTRINSICS = NUMERIC_INTRINSICS | FLOAT_BITS_INTRINSICS
# What a plain argument beside a mut argument of the same variable may be built from (Checker.mark_settled_read).
SETTLED_READ_KINDS = frozenset({"literal", "name", "member", "index", "slice", "deref", "binary", "prefix", "cast", "call"})
# The literals of a new value, which may stand there when their type is plain_data.
_NEW_VALUES = frozenset({"record", "array", "variant"})
SETTLED_READ_INTRINSICS = having("settled_read")
RESERVED_DECLARATIONS = TYPES | having("reserved")


def _named_type(types, name):
    """Ty(name), built once per name in the table of the Parser or Checker that asks.

    The table belongs to that one parser or checker and is dropped with it, so no
    type outlives the compilation that made it and none is kept for the process.
    Only a bare name is shared: without an element, size or arguments the name is
    all there is to a type, and two of them were already equal and hashed alike.
    """
    ty = types.get(name)
    if ty is None:
        if type(name) is not str: return Ty(name)
        ty = types[name] = Ty(name)
    return ty


def function_type(params, result):
    """fn(P...) -> R: a non-capturing function value (a code address)."""
    return Ty("fn", result, None, params)


def is_function_type(ty):
    return ty.name == "fn" and ty.size is None


# Thin function values use the callee's ordinary calling convention.
# EnvPtr is internal to compiler-generated dispatch slots.
FUNCTION_VALUE_SCALARS = frozenset(NUMBERS | {"bool", ENV_POINTER})
# Match full types so an Id, timer or task token cannot pass as its integer representation.
_FUNCTION_FIELD_TYPES = frozenset(Ty(name) for name in _SCALAR_NAMES)


def slab_type(element):
    """Slab(T): a Buffer(T) layout with a distinct, append-only type."""
    return Ty("buffer", element, "slab")


def id_type(element):
    """Id(T): a u32 layout that only slab_push can mint."""
    return Ty("u32", element, "id")


# The id value that encodes the payload-less variant of a niche enum. No slab
# mints it: a capacity is at most the 64 MiB allocation limit in elements.
NICHE_EMPTY = 0xFFFFFFFF


def niche_tag(record):
    """The 1-based tag of the Id payload variant of a niche enum, else 0.

    A niche enum has exactly one payload-less variant and one Id(T) variant.
    """
    if record is None or record.kind != "enum" or len(record.children) != 2:
        return 0
    types = [v.attrs["type"] for v in record.children]
    for tag, (ty, other) in enumerate(zip(types, reversed(types)), 1):
        if ty.name == "u32" and ty.size == "id" and other == VOID:
            return tag
    return 0


def is_slab(ty):
    return ty.name == "buffer" and ty.size == "slab"


def is_id(ty):
    return ty.name == "u32" and ty.size == "id"


# Nullable forms carry null as their empty state (docs/design/interop-design.md section 1.4).
RAW_POINTER_TYPES = frozenset(("Ptr", "MutPtr", "NullablePtr", "NullableMutPtr"))
_PLAIN_SCALARS = frozenset(INTEGER_TYPES) | {"f32", "f64", "bool"}


# base:ptr operations (docs/design/unsafe-model-design.md section 5.2). The import binds the
# ptr namespace to these intrinsic symbols; "@" keeps them out of source.
PTR_INTRINSIC_PREFIX = "@ptr."
PTR_OPERATIONS = ("null", "is_null", "address", "equal", "size_of", "align_of", "read", "write", "offset",
                  "of", "of_mut", "from_address", "read_volatile", "write_volatile")
# Operations that access memory through a pointer and need lexical unsafe.
PTR_UNSAFE_OPERATIONS = frozenset(("read", "write", "offset", "of", "of_mut", "from_address", "read_volatile", "write_volatile"))
# Pointer sources over existing storage: ptr.of(ref place), ptr.of_mut(mut place).
PTR_SOURCE_OPERATIONS = {"of": ("ref", "Ptr"), "of_mut": ("mut", "MutPtr")}
# Device registers are integers; a volatile access is exactly one access of that width.
VOLATILE_SCALARS = FIXED_WIDTH_INTEGERS
# Target layout of plain scalars; identical on native64 and wasm32 because the
# language fixes usize at 64 bits.
_SCALAR_LAYOUT = {name: row.bits // 8 for name, row in INTEGER_TYPES.items()} | {"bool": 1, "f32": 4, "f64": 8}


def plain_layout(ty):
    """(size, alignment) of plain data, or None when it depends on the target."""
    if ty.name == "array" and isinstance(ty.size, int):
        element = plain_layout(ty.elem)
        return element and (element[0] * ty.size, element[1])
    size = _SCALAR_LAYOUT.get(ty.name) if not ty.args and ty.elem is None else None
    return size and (size, size)


def pointer_words(ty):
    """(words, alignment in words) of data made only of raw pointers, or None.

    A pointer is one target word: 4 bytes on wasm32, 8 on native. Its size is
    therefore a count of words that each backend scales by its own word.
    """
    if ty.name == "array" and isinstance(ty.size, int):
        element = pointer_words(ty.elem)
        return element and (element[0] * ty.size, element[1])
    return (1, 1) if ty.name in RAW_POINTER_TYPES else None


def mentions_raw_pointer(ty):
    """True when ty is or contains Ptr, MutPtr, their nullable forms, or CFn."""
    if not isinstance(ty, Ty): return False
    if ty.name in RAW_POINTER_TYPES or ty.name == "CFn": return True
    return mentions_raw_pointer(ty.elem) or any(mentions_raw_pointer(arg) for arg in ty.args)


def check_exported_pointers(checker):
    """E214: no exported signature or exported record field mentions a pointer.

    Pointers carry no origin, so the checker cannot reason about them across
    a module boundary; a wrapper exposes slices, owners or extern "C" values
    (docs/design/interop-design.md A.2, docs/design/unsafe-model-design.md 4). extern "C" declarations are
    the C boundary itself and keep their pointers.

    The loader clears "export" of an imported declaration, which is not part of
    the program's surface; public_names has those of every module.

    A private field of a type with a Cleanup impl may hold one: no other module can
    read it or make such a value, and none can copy it, so it is released once.
    """
    public = getattr(checker, "public_names", ())
    for n in checker.program.children:
        if not (n.attrs.get("export") or n.value in public) or n.attrs.get("foreign"): continue
        if n.kind == "fn":
            for p in n.attrs.get("params", []):
                if mentions_raw_pointer(p.attrs.get("type")):
                    checker.fail("E214", f"Exported function {checker.type_name(n.value)} takes a raw pointer in {p.value}", p,
                                 "Keep the pointer inside the module: export a function over slices or owners.")
            if mentions_raw_pointer(n.attrs.get("return")):
                checker.fail("E214", f"Exported function {checker.type_name(n.value)} returns a raw pointer", n,
                             "Keep the pointer inside the module: export a function over slices or owners.")
        elif n.kind == "type" and not n.attrs.get("c_layout"):
            for field in n.children:
                if mentions_raw_pointer(field.attrs.get("type")) and not (field.attrs.get("private") and n.attrs.get("drop")):
                    checker.fail("E214", f"Exported type {checker.type_name(n.value)} has the raw pointer field {field.value}", field,
                                 "Make the field private and implement cleanup.Cleanup for the type to release what it points to, "
                                 "or keep the record private to the module.")


def plain_pointee(ty):
    """Plain data a raw pointer may address (docs/design/unsafe-model-design.md section 5.1)."""
    if not isinstance(ty, Ty): return False
    if ty.name in RAW_POINTER_TYPES:
        return len(ty.args) == 1 and plain_pointee(ty.args[0])
    if ty.name == "array": return plain_pointee(ty.elem)
    if ty.args or ty.size is not None: return False
    return ty.elem is None and (ty.name == "Opaque" or ty.name in _PLAIN_SCALARS)


def in_core_collection(token):
    """True for a source file anywhere under the compiler's core: collection root.

    import "core:a/b" reads core/a/b.crk, so a nested file is as much core: as a direct one.
    """
    path = getattr(token, "file", None)
    return bool(path) and _under_core(str(path))


@functools.lru_cache(maxsize=None)
def _under_core(path):
    """in_core_collection for one file path; a compile asks it for every checked node of a file."""
    from pathlib import Path
    try:
        return Path(__file__).resolve().parents[2] / "core" in Path(path).resolve().parents
    except OSError:
        return False


def core_module_path(token):
    """The a/b of import "core:a/b" for a source file under the core: root, else None."""
    if not in_core_collection(token): return None
    from pathlib import Path
    relative = Path(token.file).resolve().relative_to(Path(__file__).resolve().parents[2] / "core")
    return "/".join([*relative.parts[:-1], relative.stem])


def qualified_name(node):
    """The namespace.Name spelling of a member of a plain name, else None."""
    if node.kind == "member" and node.children[0].kind == "name":
        return f"{node.children[0].value}.{node.value}"
    return None


def enum_path(node):
    """True for Name, namespace.Name and either applied to types: what may precede .Variant {."""
    if node.kind == "call" and len(node.children) > 1: node = node.children[0]
    if node.kind == "member": return node.children[0].kind == "name" and node.value[:1].isupper()
    return node.kind == "name" and node.value[:1].isupper()


def construct_unit(node, is_enum):
    """Turn Enum.Variant, a member of a name that is_enum accepts, into a constructor call without arguments.

    Such a call in the source is refused: the parentheses say nothing.
    """
    member = node.children[0] if node.kind == "call" else node
    if member.kind != "member": return
    head = member.children[0]
    if head.kind == "call": head = head.children[0]
    if head.kind != "name" or not is_enum(head.value): return
    if member is not node:
        raise Fault("E190", f"The parentheses after {member.value} are empty", node.token,
                    f"Write {member.value} alone, or {member.value}(value) when the variant has a payload.")
    node.children = [Node("member", node.token, node.value, node.children)]
    node.kind, node.value, node.attrs = "call", None, {}


def construct_units(program):
    """Apply construct_unit to a program that is checked without the module loader."""
    enums = {n.value for n in program.children if n.kind == "enum"}
    pending = [(program, False)] if enums else []
    while pending:
        node, callee = pending.pop()
        if node.kind == "member" and not callee or node.kind == "call" and len(node.children) == 1:
            construct_unit(node, enums.__contains__)
        pending.extend((child, node.kind == "call" and i == 0) for i, child in enumerate(node.children))
        # Trait declarations share their bodies with the expanded dispatchers.
        # Visit those bodies only through the executable program children.
        for key, value in node.attrs.items():
            if node is program and key == "traits": continue
            if isinstance(value, dict): value = list(value.values())
            elif isinstance(value, Node): value = [value]
            if isinstance(value, list): pending.extend((item, False) for item in value if isinstance(item, Node))


def type_operand(node, qualified=False, *, parameters=(), types=None):
    """Read an explicit named type operand from call-shaped syntax.

    The parser passes qualified=True to accept namespace.Type before module
    resolution; afterwards a namespace member is already a plain name.
    T.Item remains a member and is a type only for a type parameter T.
    The caller checks the associated name against the parameter's bounds.
    types is the caller's own table of bare named types (_named_type).
    """
    if "projected_operand" in node.attrs:
        return node.attrs["projected_operand"]
    if "alias_type_operand" in node.attrs:
        return node.attrs["alias_type_operand"]
    if node.kind == "name":
        return Ty(node.value) if types is None else _named_type(types, node.value)
    member = qualified_name(node)
    if member and (qualified or node.children[0].value in parameters):
        return Ty(member)
    if node.kind == "call" and (node.children[0].kind == "name" or qualified and qualified_name(node.children[0])):
        name = qualified_name(node.children[0]) if node.children[0].kind == "member" else node.children[0].value
        if name == "@simd.Vector":
            if len(node.children) != 3:
                raise Fault("E108", "simd.Vector expects two arguments", node.token)
            size = affine.expression(node.children[2])
            element = type_operand(node.children[1], qualified, parameters=parameters, types=types)
            return Ty(name, element, size if size.symbols else size.constant)
        args = tuple(type_operand(arg, qualified, parameters=parameters, types=types) for arg in node.children[1:])
        if name == "Buffer" and len(args) == 1:
            return Ty("buffer", args[0])
        if name == "[]" and len(args) == 1:
            return Ty("slice", args[0])
        if name == "Slab" and len(args) == 1:
            return slab_type(args[0])
        if name == "Id" and len(args) == 1:
            return id_type(args[0])
        if args:
            return Ty(name, args=args)
    raise Fault("E130", "Expected a named type or explicit type application", node.token)


def slice_operand(item, token):
    """[]T in call-shaped syntax, which type_operand reads back."""
    if item.name == "slice": return Node("call", token, children=[Node("name", token, "[]"), slice_operand(item.elem, token)])
    if item.name == "buffer" and item.size in {None, "slab"}:
        return Node("call", token, children=[Node("name", token, "Slab" if item.size else "Buffer"), slice_operand(item.elem, token)])
    if item.size == "id": return Node("call", token, children=[Node("name", token, "Id"), slice_operand(item.elem, token)])
    if item.elem is not None or item.size is not None:
        raise Fault("E130", f"[]{item} cannot be written as a compile-time argument", token, "Name the element type.")
    namespace, _, name = item.name.rpartition(".")
    head = Node("member", token, name, [Node("name", token, namespace)]) if namespace else Node("name", token, name)
    return Node("call", token, children=[head, *(slice_operand(arg, token) for arg in item.args)]) if item.args else head


def mentions_arena(ty):
    if ty.elem is None and not ty.args:
        return ty.name in ALLOCATOR_TYPES
    pending = [ty]
    while pending:
        item = pending.pop()
        if item.name in ALLOCATOR_TYPES: return True
        if item.elem is not None: pending.append(item.elem)
        pending.extend(item.args)
    return False


def fallible_view(ty):
    """An error union whose success payload is a read-only view: E![]T."""
    return isinstance(ty, Ty) and ty.name == "error" and isinstance(ty.elem, Ty) and ty.elem.name == "slice"


def dyn_loan_result(ty):
    """Scalar loans may cross one typed failure boundary without changing lender."""
    if isinstance(ty, Ty) and ty.name == "error" and ty.size:
        ty = ty.elem
    return (isinstance(ty, Ty) and ty.name in {"ref", "slice"} and isinstance(ty.elem, Ty) and ty.elem.name in _PLAIN_SCALARS
            and ty == Ty(ty.name, Ty(ty.elem.name)))


def dyn_slice_argument(ty):
    """Only plain scalar slices may cross a generated slot as a typed descriptor."""
    return (ty.name == "slice" and isinstance(ty.elem, Ty) and ty.elem.name in _PLAIN_SCALARS
            and ty == Ty("slice", Ty(ty.elem.name)))


def borrowed_type(ty):
    """The two ephemeral borrowed descriptor forms the checker admits."""
    return isinstance(ty, Ty) and (ty.name == "ref" or (
        ty.name == "error" and isinstance(ty.elem, Ty) and ty.elem.name == "ref"))


@dataclass(frozen=True)
class SliceBound:
    form: affine.Affine
    ranges: dict[str, tuple[int, int]]


def slice_guard_operand(node):
    """Recognize a stable name plus a checked constant displacement."""
    if node.kind == "name":
        return node.value, 0
    if node.kind != "binary" or node.value not in {"+", "-", "*"}:
        return None
    try:
        form = affine.expression(node)
    except Fault as error:
        if error.diagnostic.code != "E180": raise
        return None
    # Even canceled terms must mention only the same immutable name.
    if len(form.symbols) != 1 or len(form.terms) != 1 or form.terms[0][1] != 1:
        return None
    return form.terms[0][0], form.constant


def transitive_orders(orders):
    """Compose x + gap <= y edges, adding one per strict comparison."""
    if len(orders) < 2 or len(orders) > affine.MAX_TERMS:
        return orders
    # Bounded longest paths. Zero cycles preserve equality. A positive
    # cycle means an unreachable edge, so fall back to direct facts.
    paths = {}
    for x, y, gap in orders:
        row = paths.setdefault(x, {})
        row[y] = max(row.get(y, 0), gap)
    for via, outgoing in paths.items():
        for start, row in paths.items():
            if start == via or via not in row:
                continue
            for end, gap in outgoing.items():
                distance = row[via] + gap
                if end == start and distance > 0:
                    return orders
                row[end] = max(row.get(end, 0), distance)
    return [(x, y, gap) for x, edges in paths.items() for y, gap in edges.items()]


def bound_at_most(low, high, orders=()):
    """Bound high - low using guard facts and stable integer ranges.

    Compute with exact integers. The original operations and bounds checks
    still run in source order, so only nontrapping evaluations need to agree.
    The compile-time solver's 31-bit unsigned domain does not apply here.
    """
    coefficients = dict(high.form.terms)
    for name, coefficient in low.form.terms:
        coefficients[name] = coefficients.get(name, 0) - coefficient
    minimum = high.form.constant - low.form.constant
    # For each known x + gap <= y, cancel matching copies of y - x
    # and keep their minimum contribution. Never count a coefficient twice.
    for x, y, gap in orders:
        copies = min(-coefficients.get(x, 0), coefficients.get(y, 0))
        if copies > 0:
            minimum += copies * gap
            coefficients[x] += copies
            coefficients[y] -= copies
    for name, coefficient in coefficients.items():
        first, last = low.ranges.get(name) or high.ranges[name]
        minimum += coefficient * (first if coefficient > 0 else last)
    return minimum >= 0


def disjoint_spans(a, b, orders=()):
    """Two checked ranges of one root, [start, end) each, that cannot overlap."""
    return bound_at_most(a[2], b[1], orders) or bound_at_most(b[2], a[1], orders)


def open_slice_base(n):
    """A base read twice by x[a..]: names, fields and literal-indexed elements."""
    if n.kind == "name": return True
    if n.kind == "member": return open_slice_base(n.children[0])
    if n.kind == "index": return n.children[1].kind in {"int", "name"} and open_slice_base(n.children[0])
    return False


def mentions_ref(ty):
    if type(ty) is Ty and ty.elem is None and not ty.args:
        return ty.name == "ref"
    pending = [ty]
    while pending:
        item = pending.pop()
        if not isinstance(item, Ty): continue
        if item.name == "ref": return True
        if item.elem is not None: pending.append(item.elem)
        pending.extend(item.args)
    return False


def expression_children(node):
    """Return runtime operands of a lowered expression, including record fields."""
    if node.kind == "call":
        children = node.children
        callee = children[0].value
        type_index = 0 if callee == "native_allocator" else TYPE_OPERAND_POSITIONS.get(callee)
        # One fresh list per call: the callee is sliced off and the type operand deleted in place.
        children = children[1:]
        if type_index is not None and type_index < len(children):
            del children[type_index]
        fields = node.attrs.get("fields")
        if fields:
            children.extend(fields.values())
        return children
    # Any other node without fields returns its own list, as it always has.
    if "fields" in node.attrs:
        fields = node.attrs["fields"]
        if fields:
            return [*node.children, *fields.values()]
    return node.children


# A let ends the read of a number, but a view that is bound still refers to the storage.
KEPT_VIEW = "A let does not help here: the view would still refer to this storage. Pass only the field that is read, or copy what the view shows first."


def operand_nodes(node):
    """The children of a checked expression, and the values of the fields of a record literal."""
    fields = node.attrs.get("fields") if node.kind == "record" else None
    return [*node.children, *fields.values()] if fields else node.children


# Token kinds in match order, each with the pattern of its spellings.
# A quoted spelling is a run of plain characters, then escapes each followed by
# a run: the same texts as one alternation per character, read a run at a time.
_LEXEMES = (
    ("space", r"[ \t\r]+"),
    ("comment", r"//[^\n]*"),
    ("nl", r"\n"),
    ("number", r"0[xXbB]\w*|[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|'(?:[ -&(-\[\]-~]|\\[nrt0\\']|\\x[0-9A-Fa-f]{2})'"),
    ("string", r'"[^"\\\n]*(?:\\.[^"\\\n]*)*"'),
    ("id", r"[A-Za-z_][A-Za-z_0-9]*"),
    ("op", r"->|==|!=|<=|>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|<<=|>>=|<<|>>|\.\.|[{}()\[\],:;.+=*/%<>!&|^~\-]"),
    ("bad", r"'[^'\\\n]*(?:\\.[^'\\\n]*)*'|."),
)
_PATTERN = re.compile("|".join(f"(?P<{kind}>{pattern})" for kind, pattern in _LEXEMES))

# Spellings the parser matches by SymbolId. Every symbol table starts with
# them in this order, so their ids are the same in every parse. Each must lex
# as exactly one "id" or "op" token; other token kinds carry NO_SYMBOL.
_FIXED_SPELLINGS = (
    "->", "==", "!=", "<=", ">=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "<<", ">>", "..",
    "{", "}", "(", ")", "[", "]", ",", ":", ";", ".", "+", "=", "*", "/", "%",
    "<", ">", "!", "&", "|", "^", "~", "-",
    "and", "as", "borrow", "break", "catch", "comptime", "context", "continue",
    "else", "enum", "export", "extern", "false", "fn", "for", "if", "import",
    "in", "keypolicy", "let", "module", "move", "mut", "or", "private", "ref",
    "return", "test", "true", "try", "type", "unsafe", "while",
    "allocator", "defer", "match", "using", "where", "with", "trait", "impl",
    "traps",
)
# The same alternatives without names: findall then returns plain spellings,
# which are contiguous because "bad" takes any other character. The kind is
# read from the first character, so no match object is built per token.
# The alternatives are tried most frequent first. A kind may move ahead of
# another only when no spelling of one starts with a first character of the
# other, so the first alternative that matches at a position is the same as in
# _PATTERN: "comment" stays ahead of "op" (both start with "/") and "number"
# and "string" stay ahead of "bad" (quotes). _LONE_OPERATORS are the operators
# that begin no longer operator and no comment, tried ahead of the other "op" spellings.
_LONE_OPERATORS = r"[{}()\[\],:;~]"
_SPELLING_ORDER = ("id", "space", _LONE_OPERATORS, "nl", "number", "string", "comment", "op", "bad")
_SPELLINGS = re.compile("|".join(dict(_LEXEMES).get(kind, kind) for kind in _SPELLING_ORDER))
# lex scans this many characters and then on to the end of that line before it
# scans again, so the spellings of one stretch are released before the next is
# read. No spelling but "nl" holds a newline, so a stretch that ends after one
# splits no token.
_SCAN_CHARS = 4096
_CLASSIFIED_CARRY = 256  # maximum distinct interned spellings carried into another stretch
_KIND_BY_FIRST = dict.fromkeys(" \t\r", "space")
_KIND_BY_FIRST["\n"] = "nl"
_KIND_BY_FIRST.update(dict.fromkeys("0123456789", "number"))
_KIND_BY_FIRST.update(dict.fromkeys("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_", "id"))
_KIND_BY_FIRST.update(dict.fromkeys("{}()[],:;.+=*%<>!&|^~-", "op"))


_BYTE_ESCAPES = {"n": 10, "r": 13, "t": 9, "0": 0, "\\": 92, "'": 39}


def byte_literal(text):
    """The value of a byte literal such as 'a', or None for any other number."""
    if text[0] != "'": return None
    if text[1] != "\\": return ord(text[1])
    return int(text[3:5], 16) if text[2] == "x" else _BYTE_ESCAPES[text[2]]


_PREFIXED_INTEGER = re.compile(r"0x[0-9A-Fa-f]+|0b[01]+", re.ASCII)


def integer_literal(t):
    """The value of a number token that spells an integer, or None for a float."""
    text = t.text
    if text[0] == "'": return byte_literal(text)
    if text[1:2] in {"x", "X", "b", "B"}:
        if _PREFIXED_INTEGER.fullmatch(text): return int(text, 0)
        raise Fault("E001", f"{text} is not a number", t,
                    "Write hexadecimal digits after 0x, as in 0x1f, or 0 and 1 after 0b, as in 0b1010, without separators.")
    return int(text) if text.isdigit() else None


# "\\x" is a backslash and an x, so every escape is read whole.
_STRING_PARTS = re.compile(r'\\x([0-9A-Fa-f]{2})|(\\0)|((?:\\[^x0]|[^\\])+)')


def _string_value(t):
    r"""The text of a string token: JSON escapes, \0, and \xNN for one byte of its UTF-8."""
    import json
    if "\\x" not in t.text and "\\0" not in t.text: return json.loads(t.text)
    parts, at, body = [], 0, t.text[1:-1]
    while at < len(body):
        part = _STRING_PARTS.match(body, at)
        if part is None:
            raise Fault("E001", "Invalid string escape", t, "Write two hexadecimal digits after \\x, as in \\x1b.")
        byte, nul, text = part.groups()
        parts.append(bytes([int(byte, 16)]) if byte else b"\0" if nul else json.loads(f'"{text}"').encode("utf-8", "surrogatepass"))
        at = part.end()
    data = b"".join(parts)
    try: return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Fault("E001", f"The string is not valid UTF-8: byte {error.start} is \\x{data[error.start]:02x}", t,
                    "A str always holds UTF-8. Write the character itself, or an array of bytes: [2]u8 { '\\xc3', '\\xa9' }.") from None


def _unexpected(t):
    if t.text[0] != "'": return Diagnostic("E001", f"Unexpected character {t.text!r}", t)
    return Diagnostic("E001", f"{t.text} is not a byte literal", t,
                      "Write one printable ASCII character, or \\n \\r \\t \\0 \\\\ \\' \\xNN, between single quotes; "
                      "write other text as a string in double quotes.")


def _kind_of(text):
    """Return the kind of a spelling whose first character is ambiguous."""
    first = text[0]
    if first == "/": return "comment" if text[:2] == "//" else "op"
    if first == '"': return "string" if len(text) > 1 else "bad"
    return _PATTERN.match(text).lastgroup


NO_SYMBOL = NO_ID
_BASE_SYMBOLS = Interner()
_FIXED_SYMBOLS = {text: _BASE_SYMBOLS.intern(text) for text in _FIXED_SPELLINGS}
FIXED_SYMBOL_COUNT = len(_BASE_SYMBOLS)   # ids below this are fixed spellings


def new_symbol_table():
    """Return a symbol table holding only the parser's fixed spellings."""
    return _BASE_SYMBOLS.clone()


def lex(source, *, symbols=None, file="", _view=None, _lossless=True):
    """Return the lossless token stream and lexical diagnostics.

    "id" and "op" spellings are interned in `symbols`: equal spellings share
    one string object and one SymbolId. Numbers, strings, comments, whitespace,
    bad characters and EOF are not interned, so arbitrary literal text never
    enters the symbol table. The parser passes `_view`, a token list and a
    u32 array, to receive its significant tokens and their symbols from the
    same pass. Module loads that only need this view can set _lossless=False
    to skip allocating trivia tokens and return None for the full stream.
    """
    if symbols is None: symbols = new_symbol_table()
    tokens, diagnostics = [], []
    if _view is not None:
        add_significant, add_symbol = _view[0].append, _view[1].append
    find, intern, texts = symbols.find, symbols.intern, symbols.texts
    add_token = tokens.append
    kind_by_first = _KIND_BY_FIRST.get
    # A column is start - line_base: only a newline updates the line state.
    line, start, line_base = 1, 0, -1
    length, find_newline = len(source), source.find
    scan = _SPELLINGS.findall
    # Both views use the same bounded classifications. Only interned
    # identifiers and operators can be carried into the next stretch.
    classified = {}
    lookup = classified.get
    while start < length:
        cut = find_newline("\n", start + _SCAN_CHARS) + 1 or length
        if len(classified) > _CLASSIFIED_CARRY: classified.clear()
        for text in scan(source, start, cut):
            if text == " " and not _lossless:
                start += 1
                continue
            end = start + len(text)
            known = lookup(text)
            if known is not None:
                kind, symbol, text = known
            else:
                kind = kind_by_first(text[0]) or _kind_of(text)
                if kind == "id" or kind == "op":
                    symbol = find(text)
                    if symbol is None: symbol = intern(text)
                    text = texts[symbol]
                    classified[text] = kind, symbol, text
                elif kind == "space" or kind == "comment" or kind == "nl":
                    if _lossless: add_token(Token(kind, text, start, end, line, start - line_base, file))
                    if kind == "nl":
                        line += 1; line_base = start
                    start = end
                    continue
                else:
                    symbol = NO_SYMBOL
            # A standalone lex has no parser view. With neither output
            # requested only a diagnostic needs its token.
            if _lossless or _view is not None or kind == "bad":
                t = Token(kind, text, start, end, line, start - line_base, file)
                if _lossless: add_token(t)
                if _view is not None:
                    add_significant(t); add_symbol(symbol)
                if kind == "bad": diagnostics.append(_unexpected(t))
            start = end
    if _lossless or _view is not None:
        t = Token("eof", "<eof>", start, start, line, start - line_base, file)
        if _lossless: add_token(t)
        if _view is not None:
            add_significant(t); add_symbol(NO_SYMBOL)
    return tokens if _lossless else None, diagnostics

# Set by the first parsed task_scope or spawn, so a program without them
# never loads task_forms.
_TASK_FORMS_PARSED = [False]
# Set once any source names error_message or error_name (error_handlers).
_ERROR_TEXT_PARSED = [False]
# Set once an error enum includes another (error_handlers).
_ERROR_INCLUDE_PARSED = [False]
# Set once any source names closure_in or writes an own fn type, so a program
# without them is not searched for escaping closures (closures_escaping).
_ESCAPING_PARSED = [False]

_MODULE_CONSTANT_KINDS = frozenset({"const", "type_alias"})
_CONSTANT_OWNING_NAMES = frozenset({"buffer", "ByteBuilder", "Slab", "IO"}) | ALLOCATOR_TYPES


_CONSTANT_OPERATORS = {"+": "add", "-": "sub", "*": "mul", "&": "and_", "|": "or_", "^": "xor", "<<": "lshift", ">>": "rshift"}

def _evaluate_constant(node, ty, values, evaluate):
    """Fold a constant initialiser with checked semantics in type ty."""
    kind = node.kind
    if kind == "literal" and type(node.value) in (int, bool):
        value = node.value
    elif kind == "name" and node.value in values:
        value = evaluate(node.value, node)
    elif kind == "member" and qualified_name(node) in values:
        value = evaluate(qualified_name(node), node)
    elif kind == "literal" and type(node.value) is str:
        value = node.value
    elif kind == "prefix" and node.value == "-" and len(node.children) == 1:
        operand = node.children[0]
        # A minus and its literal are one number: the lowest value of a type has no positive counterpart.
        value = (operand.value if operand.kind == "literal" and type(operand.value) is int
                 else _evaluate_constant(operand, ty, values, evaluate))
        if type(value) is not int:
            raise Fault("E705", f"Operator - is not a constant {'operation on text' if type(value) is str else 'bool operation'}", node.token)
        value = -value
    elif kind == "prefix" and node.value == "~" and ty.name in INTEGER_RANGES:
        value = sum(INTEGER_RANGES[ty.name]) - _evaluate_constant(node.children[0], ty, values, evaluate)
    elif kind == "binary" and len(node.children) == 2:
        left = _evaluate_constant(node.children[0], ty, values, evaluate)
        right = _evaluate_constant(node.children[1], ty, values, evaluate)
        op = node.value
        if str in {type(left), type(right)}:
            raise Fault("E705", f"Operator {op} is not a constant operation on text", node.token)
        if type(left) is bool or type(right) is bool:
            if type(left) is not type(right) or op not in {"and", "or", "==", "!="}:
                raise Fault("E705", f"Operator {op} is not a constant bool operation", node.token)
            value = {"and": left and right, "or": left or right, "==": left == right, "!=": left != right}[op]
            return value
        if op in {"/", "%"} and right == 0:
            raise Fault("E706", "Constant evaluation divides by zero", node.token)
        if op in {"==", "!=", "<", ">", "<=", ">="}:
            raise Fault("E705", "A comparison does not produce a constant of an integer type", node.token)
        if op in {"<<", ">>"} and not 0 <= right < INTEGER_TYPES[ty.name].bits:
            raise Fault("E706", f"Constant shift by {right} is outside {ty}", node.token)
        if op == "/": value = abs(left) // abs(right) * (1 if (left < 0) == (right < 0) else -1)
        elif op == "%": value = left - right * (abs(left) // abs(right) * (1 if (left < 0) == (right < 0) else -1))
        elif op in {"+", "-", "*", "&", "|", "^", "<<", ">>"}:
            # Only the operator itself runs: the right side of another one may be no valid shift.
            value = getattr(operator, _CONSTANT_OPERATORS[op])(left, right)
        else:
            raise Fault("E705", f"Operator {op} is not allowed in a constant", node.token)
    else:
        raise Fault("E705", "A constant initialiser takes literals, other constants and arithmetic only", node.token)
    if type(value) is str or ty.name in {"str", "slice"}:
        if type(value) is not str or ty.name not in {"str", "slice"}:
            raise Fault("E705", f"A {ty} constant needs {'a string literal' if type(value) is not str else 'another initialiser than text'}", node.token)
        return value
    if type(value) is int:
        if ty == BOOL: raise Fault("E705", "A bool constant needs a bool initialiser", node.token)
        low, high = INTEGER_RANGES[ty.name]
        if not low <= value <= high:
            raise Fault("E706", f"Constant evaluation gives {value}, outside {ty}", node.token)
    elif ty != BOOL:
        raise Fault("E705", f"A {ty} constant needs an integer initialiser", node.token)
    return value


def _free_names(node, local):
    """Names, and namespace.NAME spellings, a constant initialiser reads that this module does not declare."""
    if node.kind == "call": return set()  # a call is E705 whatever it names
    if node.kind == "name": return {node.value} - local.keys()
    if node.kind == "member":
        name = qualified_name(node)
        if name is not None: return {name} if node.children[0].value not in local else set()
    found = set()
    for child in node.children: found |= _free_names(child, local)
    return found


def _scalar_constant(ty):
    """A type whose constants are literals at each use: an integer, bool, str or []u8."""
    return ty == BOOL or ty.name in LANGUAGE_INTEGERS and not is_token(ty) or ty == STRING or ty == Ty("slice", Ty("u8"))


def _unsupported_constant(declaration):
    return Fault("E705", f"Constants of type {declaration.attrs['type']} are not supported; use an integer, bool, str, record or enum", declaration.token)


def _aggregate_constant(ty):
    """A constant that constant_values folds: a named type, or an array that _evaluate_table does not take."""
    held = ty
    while held.name == "array": held = held.elem
    if held.name not in TYPES and held.elem is None and held.size is None and held.name not in {"error", "fn", "ref", "slice"}: return True
    return ty.name == "array" and _scalar_constant(held) and (ty.elem.name == "array" or held.name in {"str", "slice"})


def evaluate_pending_constants(pending, known):
    """Fold the constants whose initialisers read other modules' constants.

    pending maps a name to its declaration; known maps a name or namespace.NAME
    to (value, type), the constants this module can already read. The rules are
    those of a local constant. Returns name -> (value, type) for pending."""
    results, evaluating = {}, []
    names = {**known, **pending}

    def evaluate(name, site):
        if name in results: return results[name][0]
        if name in known:
            if isinstance(known[name][0], StaticTable):
                raise Fault("E705", f"Constant {name} is not a scalar; read it inside a function", site.token)
            return known[name][0]
        if name in evaluating:
            raise Fault("E707", f"Constants depend on each other: {' -> '.join([*evaluating[evaluating.index(name):], name])}", site.token)
        declaration = pending[name]
        ty = declaration.attrs["type"]
        if is_token(ty): raise Fault("E708", f"A constant cannot hold a {ty}: {TOKEN_NUMBERS[ty.size][1]}", declaration.token)
        if not _scalar_constant(ty): raise _unsupported_constant(declaration)
        evaluating.append(name)
        try: results[name] = (_evaluate_constant(declaration.children[0], ty, names, evaluate), ty)
        finally: evaluating.pop()
        return results[name][0]

    diagnostics = []
    for name, declaration in pending.items():
        try: evaluate(name, declaration)
        except Fault as e: diagnostics.append(e.diagnostic)
    evaluate = None  # it refers to itself, and would keep the declarations until a cyclic collection
    return results, diagnostics


class StaticTable:
    """Folded elements of a module-level constant array of scalars, or, with a
    key, the value of any other constant (constant_values.py): its type and
    values are known once the program is checked.

    Every reference to the constant shares this one object, so a backend
    emits the table once as read-only data and indexing it is a load.
    symbol is stable across modules: importers of an exported table name the
    same storage."""
    __slots__ = ("name", "ty", "values", "symbol", "key")
    def __init__(self, name, ty, values, key=None):
        self.name, self.key = name, key
        self.fill(ty, tuple(values))
    def fill(self, ty, values):
        import zlib
        self.ty, self.values = ty, values
        digest = zlib.crc32(repr((self.name, str(ty), self.values)).encode())
        self.symbol = f"uni_table_{self.name}_{digest:08x}"
    def __deepcopy__(self, memo): return self
    def __copy__(self): return self
    def __repr__(self): return f"StaticTable({self.name}: {self.ty})"


def static_table_node(node, table):
    """Turn a reference node into a read of a static table."""
    node.kind, node.value, node.children = "static_table", table.name, []
    node.attrs["static_table"] = table
    if table.key is None: node.attrs["type"] = table.ty
    return node


# Values that hold no node, by exact type. A liveness list of binding numbers
# or a dict of effect flags is only such values, so static_tables() never
# puts it on its stack. A type outside this set is walked as before.
_TABLE_WALK_LEAVES = frozenset((Ty, int, str, bool, float, _NONE_TYPE, StaticTable))


def static_tables(nodes):
    """Distinct static tables referenced from a node tree, in first-use order."""
    found, stack = {}, list(nodes)
    pop, push, extend = stack.pop, stack.append, stack.extend
    leaves, only_leaves = _TABLE_WALK_LEAVES, _TABLE_WALK_LEAVES.issuperset
    while stack:
        value = pop()
        kind = type(value)
        if kind is Node:
            if value.kind == "static_table":
                table = value.attrs["static_table"]
                found.setdefault(table.symbol, table)
            if value.children:
                extend(reversed(value.children))
            # Most attributes are resolved types or scalars, and most lists
            # are empty or hold binding numbers. Drop those here: a pushed
            # value costs a pop and a dispatch for it and for each element.
            for attr in value.attrs.values():
                kind = type(attr)
                if kind in leaves: continue
                if kind is list:
                    if attr and not only_leaves(map(type, attr)): push(attr)
                elif kind is Node or isinstance(attr, (Node, list, tuple, dict)):
                    push(attr)
        elif kind in leaves:
            continue
        elif kind is list or kind is tuple:
            extend(reversed(value))
        elif kind is dict:
            # A dict of lists (effects by parameter) is common; skip the
            # lists that hold no node, as for an attribute.
            for item in value.values():
                kind = type(item)
                if kind in leaves: continue
                if kind is not list or item and not only_leaves(map(type, item)): push(item)
        elif isinstance(value, Node):
            if value.kind == "static_table":
                table = value.attrs["static_table"]
                found.setdefault(table.symbol, table)
            if value.children:
                extend(reversed(value.children))
            for attr in value.attrs.values():
                if type(attr) is not Ty and isinstance(attr, (Node, list, tuple, dict)):
                    push(attr)
        elif isinstance(value, (list, tuple)):
            extend(reversed(value))
        elif isinstance(value, dict):
            extend(value.values())
    return list(found.values())


def _evaluate_table(declaration, ty, values, evaluate):
    """Fold the initialiser of a constant array of integers or bools."""
    init = declaration.children[0]
    if ty.elem is None or (ty.elem != BOOL and ty.elem.name not in LANGUAGE_INTEGERS) or is_token(ty.elem):
        raise Fault("E705", f"A constant array holds integers or bools, not {ty.elem}", declaration.token)
    if type(ty.size) is not int:
        raise Fault("E705", "A constant array needs a constant length", declaration.token)
    if init.kind != "array":
        raise Fault("E705", f"A constant array needs an array initialiser such as {ty} {{ ... }}", init.token)
    if init.attrs["type"] != ty:
        raise Fault("E103", f"Array initialiser of type {init.attrs['type']} does not match {ty}", init.token)
    if init.attrs.get("filled"):
        return StaticTable(declaration.value, ty, [_evaluate_constant(init.children[0], ty.elem, values, evaluate)] * ty.size)
    if len(init.children) != ty.size:
        raise Fault("E103", "Array initializer length does not match its type", init.token)
    return StaticTable(declaration.value, ty, [_evaluate_constant(item, ty.elem, values, evaluate) for item in init.children])


_FIELD_TAKERS = frozenset({"return", "bind"})  # a field may be moved out of a record as their whole value
_STATEMENT_BINDERS = frozenset({"bind", "param", "destructure"})  # the kinds _statement_bindings answers for


def _statement_bindings(node):
    """Names a statement binds for the rest of its block."""
    if node.kind in {"bind", "param"}: return {node.value}
    if node.kind == "destructure": return {field.value for field in node.attrs["pattern"].values()}
    return ()


# The name of the record that holds a variant's named fields. "@" is not an
# identifier character (E207), so source code can neither name nor forge it.
def variant_record_name(enum, variant): return f"{enum}@{variant}"


# An array { repeat value } is written out element by element, as if the source did it. Clang takes
# time quadratic in such an initialiser for Wasm (17 s at 8192 bytes), so the number of values is bounded.
REPEAT_LIMIT = 8192
# Above this many values the array keeps its one value as its only child (attrs["filled"]) and a backend
# fills it from that value, so no pass walks a node for each element. Written out, each value is a C
# variable, and Clang takes the array apart into that many registers.
WRITTEN_OUT_LIMIT = 64


def repeatable(node):
    """True when evaluating node again gives the same value and does nothing else, as far as syntax tells."""
    if node.kind in {"literal", "name"}: return True
    if node.kind == "prefix" and node.value not in {"-", "!", "~"} or node.kind == "binary" and node.value == "catch": return False
    # The checker decides which calls only build a value.
    if node.kind not in {"prefix", "binary", "cast", "member", "index", "record", "array", "call"}: return False
    return all(map(repeatable, node.children)) and all(map(repeatable, node.attrs.get("fields", {}).values()))


def written_values(node):
    """How many values node spells, or None while an array in it waits for a constant length."""
    if node.kind == "array" and node.attrs.get("repeat") is False: return None
    parts = [*node.children[1 if node.kind == "call" else 0:], *node.attrs.get("fields", {}).values()]
    counts = [written_values(part) for part in parts]
    if None in counts: return None
    return (sum(counts) or 1) * (node.attrs["type"].size if node.attrs.get("filled") else 1)


def expand_repeat(node):
    """Settle [N]T { repeat value } once N is a number: N elements written out, or the one value of a filled array.

    attrs["repeat"] records that it happened."""
    size = node.attrs["type"].size
    if node.attrs.get("repeat") is not False or type(size) is not int or size < 0: return
    value = node.children[0]
    count = written_values(value)
    if count is None or size * count > REPEAT_LIMIT: return
    if size * count > WRITTEN_OUT_LIMIT: node.attrs["filled"] = True
    else: node.children = [value, *(clone_ast(value) for _ in range(size - 1))] if size else []
    node.attrs["repeat"] = True


_NAMES_NO_CONSTANT = frozenset({str, int, bool, float, type(None)})


def replace_constant_names(value, constants, substitute_type, shadowed=frozenset()):
    """Rewrite constant references into typed literals under ordinary scoping.

    constants maps a name to (value, declared type). A parameter, let,
    destructuring, for or match binding of the same name hides the constant
    for the rest of its scope; substitute_type(ty, shadowed) rewrites types.
    """
    if isinstance(value, Ty): return substitute_type(value, shadowed)
    if isinstance(value, list):
        scope = shadowed
        out = []
        for item in value:
            if type(item) is Node:
                kind = item.kind
                if (kind == "literal" or kind == "name" and item.value not in constants) and not item.children and not item.attrs:
                    out.append(item)  # it names no constant, holds nothing and binds nothing
                    continue
                out.append(replace_constant_names(item, constants, substitute_type, scope))
                if kind in _STATEMENT_BINDERS:
                    bound = constants.keys() & _statement_bindings(item)
                    if bound: scope = scope | bound
            else: out.append(replace_constant_names(item, constants, substitute_type, scope))
        return out
    if isinstance(value, tuple): return tuple(replace_constant_names(v, constants, substitute_type, shadowed) for v in value)
    if isinstance(value, dict):
        return {k: v if v.__class__ in _NAMES_NO_CONSTANT else replace_constant_names(v, constants, substitute_type, shadowed) for k, v in value.items()}
    if not isinstance(value, Node): return value
    node = value
    # namespace.NAME has a dotted key; nothing shadows a namespace (E293).
    name = node.value if node.kind == "name" else qualified_name(node) if node.kind == "member" else None
    if name is not None and name in constants and name not in shadowed:
        # A constant reads as a literal of its declared type: the
        # declaration, not the use site, decides the type.
        literal, ty = constants[name]
        if isinstance(literal, StaticTable): return static_table_node(node, literal)
        if type(literal) is str and ty.name == "slice":
            node.kind, node.value = "call", None
            node.children = [Node("name", node.token, "view"), Node("literal", node.token, literal)]
            return node
        node.kind, node.value, node.children = "literal", literal, []
        if ty != BOOL: node.attrs["constant_type"] = ty
        return node
    inner = shadowed
    if not node.attrs and node.kind != "for" and node.kind != "array":
        # Most expressions: without attributes there is no type to rewrite and no name to bind.
        if node.children: node.children = replace_constant_names(node.children, constants, substitute_type, shadowed)
        return node
    if node.kind in {"fn", "type", "enum"}:
        inner = shadowed | (constants.keys() & {p.value for p in [*node.attrs.get("params", ()), *node.attrs.get("type_params", ())]})
    if node.attrs.get("payload_name") in constants: inner = inner | {node.attrs["payload_name"]}
    if node.kind == "arm" and "pattern" in node.attrs:
        inner = inner | (constants.keys() & {binding.value for binding in node.attrs["pattern"].values()})
    # A for binding is visible in the body, not in the sequence it walks.
    node.children = replace_constant_names(node.children, constants, substitute_type, shadowed if node.kind == "for" else inner)
    if node.kind == "for" and node.value in constants: inner = inner | {node.value}
    node.attrs = replace_constant_names(node.attrs, constants, substitute_type, inner)
    if node.kind == "array": expand_repeat(node)
    return node


def substitute_constant_sizes(ty, constants, token, shadowed=frozenset()):
    """Replace integer constants named in array lengths, recursively."""
    if not isinstance(ty, Ty) or ty.elem is None and ty.size is None and not ty.args: return ty
    elem = substitute_constant_sizes(ty.elem, constants, token, shadowed) if ty.elem is not None else None
    args = tuple(substitute_constant_sizes(a, constants, token, shadowed) for a in ty.args)
    size = ty.size
    if isinstance(size, affine.Affine) and (size.symbols & constants.keys()) - shadowed:
        mapping = {}
        for symbol in (size.symbols & constants.keys()) - shadowed:
            if type(constants[symbol][0]) is not int:
                raise Fault("E705", f"Constant {symbol} is not an integer", token)
            mapping[symbol] = constants[symbol][0]
        size = size.substitute(mapping, token)
        if not size.symbols: size = size.constant
    if elem is ty.elem and args == ty.args and size is ty.size: return ty
    return Ty(ty.name, elem, size, args)


def _has_vector(ty):
    return (ty.name.endswith(".Vector")
            or ty.elem is not None and _has_vector(ty.elem)
            or any(_has_vector(arg) for arg in ty.args))


def resolve_aliases_and_constants(nodes, diagnostics, exports=None, *, item_docs=None):
    """Replace transparent type aliases and module constants in one module.

    Aliases are substituted into every type; constant references become
    literals, so no initialiser code reaches a backend.
    """
    aliases = {n.value: n for n in nodes if n.kind == "type_alias"}
    declarations = {n.value: n for n in nodes if n.kind == "const"}
    resolved_aliases, resolving = {}, []

    def alias(name, token):
        if name in resolved_aliases: return resolved_aliases[name]
        if name in resolving:
            raise Fault("E709", f"Type alias {name} refers to itself", token)
        resolving.append(name)
        try: resolved_aliases[name] = substitute_type(aliases[name].attrs["type"], aliases[name].token)
        finally: resolving.pop()
        return resolved_aliases[name]

    def aggregate(declaration):
        ty, seen = declaration.attrs["type"], set()
        while ty.name in aliases and ty.name not in seen:
            seen.add(ty.name)
            ty = aliases[ty.name].attrs["type"]
        return ty.name == "array" or _aggregate_constant(ty)

    # A constant that reads a name this module does not declare may be reading an
    # imported constant, which is known only once the imports are visited. It
    # and every constant that reads it wait for modules.py.
    pending = {}
    if any(n.kind == "import" for n in nodes):
        waiting = True
        while waiting:
            waiting = False
            for name, declaration in declarations.items():
                if name in pending or aggregate(declaration): continue
                if _free_names(declaration.children[0], {k: 0 for k in declarations if k not in pending}):
                    pending[name] = declaration
                    waiting = True
        # An initialiser that names a pending constant counts as free above, but a
        # pending name that no import supplies is reported by the module pass.
        declarations = {k: v for k, v in declarations.items() if k not in pending}

    values, evaluating, tables = {}, [], {}

    def evaluate(name, site):
        if name in values: return values[name]
        if name in evaluating:
            raise Fault("E707", f"Constants depend on each other: {' -> '.join([*evaluating[evaluating.index(name):], name])}", site.token)
        declaration = declarations[name]
        if aggregate(declaration):
            raise Fault("E705", f"Constant {name} is not a scalar; read it inside a function", site.token)
        evaluating.append(name)
        # A constant may be read before the loop below reaches it, or after the loop refused it.
        try: values[name] = _evaluate_constant(declaration.children[0], scalar_type(declaration), declarations, evaluate)
        finally: evaluating.pop()
        return values[name]

    def declared_type(declaration):
        """The type of a constant without aliases, or the Fault of one that no constant can have."""
        ty = declaration.attrs["type"] = substitute_type(declaration.attrs["type"], declaration.token)
        held = ty
        while held.name == "array" and held.elem is not None: held = held.elem
        if held.name in {"array", "slice"} and held.elem is None:
            raise Fault("E102", f"Unknown type {held.name}", declaration.token)
        if is_token(held): raise Fault("E708", f"A constant cannot hold a {held}: {TOKEN_NUMBERS[held.size][1]}", declaration.token)
        if held.name in _CONSTANT_OWNING_NAMES or held.name in {"slice", "ref"} and held != Ty("slice", Ty("u8")):
            raise Fault("E708", f"A constant cannot hold the owning or capability type {held}", declaration.token)
        return ty

    def scalar_type(declaration):
        ty = declared_type(declaration)
        if not _scalar_constant(ty): raise _unsupported_constant(declaration)
        return ty

    def substitute_type(ty, token, shadowed=frozenset()):
        if not isinstance(ty, Ty): return ty
        if ty.name in aliases and ty.name not in shadowed and ty.elem is None and ty.size is None and not ty.args:
            return alias(ty.name, token)
        if ty.elem is None and ty.size is None and not ty.args: return ty
        elem = substitute_type(ty.elem, token, shadowed) if ty.elem is not None else None
        args = tuple(substitute_type(a, token, shadowed) for a in ty.args)
        size = ty.size
        if isinstance(size, affine.Affine) and (size.symbols & declarations.keys()) - shadowed:
            mapping = {}
            for symbol in (size.symbols & declarations.keys()) - shadowed:
                if aggregate(declarations[symbol]) or declarations[symbol].attrs["type"].name not in LANGUAGE_INTEGERS and declarations[symbol].attrs["type"].name not in aliases:
                    raise Fault("E705", f"Constant {symbol} is not an integer", token)
                mapping[symbol] = evaluate(symbol, declarations[symbol])
            size = size.substitute(mapping, token)
            if not size.symbols: size = size.constant
        if elem is ty.elem and args == ty.args and size is ty.size: return ty
        return Ty(ty.name, elem, size, args)

    for name, declaration in aliases.items():
        try:
            if name in TYPES or name in declarations: raise Fault("E709", f"Type alias {name} redeclares a name", declaration.token)
            alias(name, declaration.token)
        except Fault as e: diagnostics.append(e.diagnostic)
    hidden = []
    for declaration in pending.values():
        try: declaration.attrs["type"] = substitute_type(declaration.attrs["type"], declaration.token)
        except Fault as e: diagnostics.append(e.diagnostic)
    for name, declaration in declarations.items():
        try:
            ty = declared_type(declaration)
            if _aggregate_constant(ty):
                from crank_lang.frontend.constant_values import function
                tables[name] = StaticTable(name, None, (), f"{declaration.token.file}:{name}")
                hidden.append(function(declaration, tables[name]))
                continue
            if ty.name == "array":
                declaration.children[0].attrs["type"] = substitute_type(declaration.children[0].attrs.get("type"), declaration.token)
                if declaration.children[0].kind == "array": expand_repeat(declaration.children[0])
                tables[name] = _evaluate_table(declaration, ty, declarations, evaluate)
                continue
            evaluate(name, declaration)
        except Fault as e: diagnostics.append(e.diagnostic)

    constants = {name: (values[name], declarations[name].attrs["type"]) for name in values}
    constants.update({name: (table, table.ty) for name, table in tables.items()})
    if item_docs is not None:
        item_docs["constants"].update(constants)
        item_docs["aliases"].update(resolved_aliases)
    def rewrite(value, shadowed):
        # A declaration's type parameters hide matching aliases in the
        # signature and the body. Value bindings leave the type scope alone.
        if aliases and value.kind in {"fn", "type", "enum"}:
            params = value.attrs.get("type_params", ()) or value.attrs.get("params", ())
            shadowed = shadowed | {p.value for p in params
                                   if p.value in aliases and p.attrs.get("type") == Ty("Type")}
        return replace_constant_names(value, constants, lambda ty, hidden: substitute_type(ty, value.token, hidden), shadowed)

    kept = [n for n in nodes if n.kind not in _MODULE_CONSTANT_KINDS] + hidden
    for node in kept:
        try: rewrite(node, frozenset())
        except Fault as e: diagnostics.append(e.diagnostic)
    # A record literal names its record by a word, not a type, so the substitution above does not reach it.
    # An alias of a generic record carries its arguments: P { .. } is Pair(i32) { .. }.
    nominal = {name: ty for name, ty in resolved_aliases.items()
               if isinstance(ty, Ty) and ty.elem is None and ty.size is None and ty.name not in TYPES}
    if nominal:
        seen, waiting = set(), list(kept)
        while waiting:
            value = waiting.pop()
            if isinstance(value, Node):
                if id(value) in seen: continue
                seen.add(id(value))
                if value.kind == "record" and "instance_type" not in value.attrs and value.value in nominal:
                    target = nominal[value.value]
                    value.value = target.name
                    if target.args: value.attrs["instance_type"] = target
                waiting.extend(value.children); waiting.extend(value.attrs.values())
            elif isinstance(value, (list, tuple)): waiting.extend(value)
            elif isinstance(value, dict): waiting.extend(value.values())
    if exports is not None:
        # Importers read exported constants as typed literals and exported
        # aliases as their target type; nothing reaches a backend.
        constants = {name: (values[name], declarations[name].attrs["type"]) for name, node in declarations.items()
                     if node.attrs.get("export") and name in values}
        constants.update({name: (table, table.ty) for name, table in tables.items()
                          if declarations[name].attrs.get("export")})
        aliases = {name: resolved_aliases[name] for name, node in aliases.items()
                   if node.attrs.get("export") and name in resolved_aliases}
        if pending:
            exports["pending_constants"] = pending
            exports["local_constants"] = {name: (values[name], declarations[name].attrs["type"]) for name in values}
        if constants: exports["exported_constants"] = constants
        if aliases: exports["exported_aliases"] = aliases
        # Explicit type arguments are parsed as expressions. Keep aliases of
        # applied records and enums until the loader knows the callee's type slots.
        applied = {name: target for name, target in resolved_aliases.items()
                   if target.args and target.elem is None and target.size is None}
        if applied:
            exports["applied_aliases"] = applied
        # Retain candidate vector aliases even when unused. The loader binds
        # their namespace before checking the compiler-known shape.
        vector_aliases = {name: target for name, target in resolved_aliases.items() if _has_vector(target)}
        if vector_aliases:
            exports["vector_aliases"] = vector_aliases
        package_only = tuple(sorted(n.value for n in nodes if n.kind in _MODULE_CONSTANT_KINDS and n.attrs.get("export_core")))
        if package_only: exports["package_constants"] = package_only
    # These refer to themselves and to each other, and would keep the
    # declarations of the module until a cyclic collection.
    alias = evaluate = substitute_type = declared_type = scalar_type = None
    return kept


def internal_name_token(source, tokens):
    """The first token naming a closure-lowering internal (EnvPtr, closure_env_*), else None."""
    if "EnvPtr" in source or "closure_env_" in source:
        for token in tokens:
            if token.kind == "id" and (token.text == ENV_POINTER or token.text in CLOSURE_ENV_INTRINSICS):
                return token
    return None


# Words that start a statement leaving a block; each may follow catch directly.
LEAVING = frozenset({"fail", "return", "break", "continue"})


# An assignment operator is one of these or the operator in front of its =.
ASSIGNMENTS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="})


# Words that are "id" tokens yet do not start a plain name expression.
_ARM_LITERALS = frozenset({"number", "string"})  # the tokens, beside -, true and false, that start a literal arm
_EXPRESSION_WORDS = frozenset({"true", "false", "try", "mut", "move", "ref", "fn", "own"})
# Type names that typ() always reads with an operand list.
_APPLIED_TYPE_NAMES = frozenset({"Buffer", "Slab", "Id"})


class Parser:
    PRECEDENCE = {"catch": 1, "or": 2, "and": 3, "==": 4, "!=": 4,
                  "<": 5, ">": 5, "<=": 5, ">=": 5, "|": 6, "^": 7, "&": 8,
                  "<<": 9, ">>": 9, "+": 10, "-": 10, "*": 11, "/": 11, "%": 11}
    # Every spelling that continues an expression after its first operand.
    _CONTINUES = frozenset(PRECEDENCE) | {"(", "{", ".", "[", "as"}
    def __init__(self, source, *, symbols=None, file="", internal=False, _lossless=True):
        # internal: source synthesised by the closure lowering, the only
        # place EnvPtr may be named.
        self.internal = internal
        if symbols is None: symbols = new_symbol_table()
        elif type(symbols) is not Interner or not symbols.extends(_BASE_SYMBOLS):
            raise ValueError("Parser symbols must come from new_symbol_table()")
        if type(file) is not str: raise TypeError("file must be a string")
        # token_symbols[i] is the SymbolId of tokens[i], or NO_SYMBOL.
        self.symbols = symbols
        self._named_types = {}  # this parser's bare named types (_named_type)
        self.tokens, self.token_symbols = [], array("I")
        self.lossless, self.diagnostics = lex(source, symbols=symbols, file=file,
                                              _view=(self.tokens, self.token_symbols), _lossless=_lossless)
        self.source = source
        self.pos = 0
        # Binding catches of the statement being parsed, until error_handlers places them.
        self.caught = []
        # Labels of the loops around the statement being parsed.
        self.labels = []
        if "error_message" in source or "error_name" in source: _ERROR_TEXT_PARSED[0] = True
        if "closure_in" in source: _ESCAPING_PARSED[0] = True
        self.internal_name = None if internal else internal_name_token(source, self.tokens)
    @property
    def t(self): return self.tokens[self.pos]
    def take(self):
        t = self.tokens[self.pos]
        if t.kind != "eof": self.pos += 1
        return t
    def accept(self, text):
        # A fixed spelling matches by SymbolId; only "id" and "op" tokens carry
        # one, so a match is never EOF and always advances.
        symbol = _FIXED_SYMBOLS.get(text)
        pos = self.pos
        if symbol is not None:
            if self.token_symbols[pos] != symbol: return None
            self.pos = pos + 1
            return self.tokens[pos]
        if self.tokens[pos].text == text: return self.take()
        return None
    def expect(self, text):
        # accept() in place for a fixed spelling; anything else takes the general path.
        symbol = _FIXED_SYMBOLS.get(text)
        pos = self.pos
        if symbol is not None and self.token_symbols[pos] == symbol:
            self.pos = pos + 1
            return self.tokens[pos]
        t = self.accept(text)
        if t is None: raise Fault("E002", f"Expected {text!r}, found {self.t.text!r}", self.t)
        return t
    def ident(self):
        pos = self.pos
        t = self.tokens[pos]
        if t.kind != "id": raise Fault("E002", "Expected an identifier", t)
        text = t.text
        if text == "error" or text == "fail": raise Fault("E002", f"{text} is a reserved word", t)
        self.pos = pos + 1  # an "id" token is never EOF
        return t
    def typ(self, qualified=True):
        # Only the success type of a function's own result may be mut (E!mut V).
        result, self.result_position = getattr(self, "result_position", False), False
        # The head spelling is read once. A fixed spelling is always an "id" or "op"
        # token, so comparing it and stepping past is what accept() does.
        pos = self.pos
        head = self.tokens[pos]
        text = head.text
        if text == "!":
            raise Fault("E316", "!T does not exist: a fallible function names its error enum", head, NAME_THE_ERROR)
        if text == "ref":
            self.pos = pos + 1
            return Ty("ref", self.typ())
        if text == "own" and self.tokens[pos + 1].text == "fn":
            self.take()
            thin = self.typ()
            _ESCAPING_PARSED[0] = True
            return Ty("fn", thin.elem, "own", thin.args)
        if text == "fn":
            self.pos = pos + 1
            self.expect("(")
            params = []
            if not self.accept(")"):
                params.append(self.typ())
                while self.accept(","): params.append(self.typ())
                self.expect(")")
            return function_type(tuple(params), self.typ() if self.accept("->") else VOID)
        if text == "[":
            self.pos = pos + 1
            if self.accept("]"): return Ty("slice", self.typ())
            n = self.expr(record=False)
            length = affine.expression(n)
            self.expect("]")
            return Ty("array", self.typ(), length if length.symbols else length.constant)
        name = self.ident().text
        text = self.tokens[self.pos].text
        if text != "." and text != "(" and text != "!" and name not in _APPLIED_TYPE_NAMES:
            # A bare name: no form below matches without ".", "(" or "!" after it.
            return _named_type(self._named_types, name)
        if name == "task" and self.accept("."):
            member = self.ident()
            if member.text == "Error":
                name = "task.Error"
                return Ty("error", self.typ(), Ty(name)) if self.accept("!") else Ty(name)
            if member.text not in {"Cancel", "Executor"}:
                raise Fault("E309", f"task.{member.text} is not a type", member,
                            "The task types are task.Cancel, task.Error and task.Executor.")
            _TASK_FORMS_PARSED[0] = True
            return TASK_CANCEL if member.text == "Cancel" else TASK_EXECUTOR
        if name == "int" and self.t.text == ".":
            # A checker-owned base:int record, spelled qualified: int.Carry(u64), int.Wide(u32).
            self.take(); kind = self.ident().text
            self.expect("("); element = self.typ(); self.expect(")")
            return Ty(f"int.{kind}({element})")
        if name == "time" and self.accept("."):
            member = self.ident()
            time_types = {"Clock": TIME_CLOCK, "Instant": TIME_INSTANT, "Duration": TIME_DURATION}
            if member.text not in time_types:
                raise Fault("E309", f"time.{member.text} is not a type", member,
                            "The time types are time.Clock, time.Instant and time.Duration.")
            _TASK_FORMS_PARSED[0] = True
            return time_types[member.text]
        if qualified and self.tokens[self.pos].text == "." and name != "Buffer":
            # namespace.Type, bound by a collection import (docs/reference/collections.md),
            # or T.Item, an associated type of a type parameter.
            self.take(); name = f"{name}.{self.ident().text}"
        if name == "Buffer":
            self.expect("("); element = self.typ(); self.expect(")")
            return Ty("buffer", element)
        if name in {"Slab", "Id"}:
            self.expect("("); element = self.typ(); self.expect(")")
            return slab_type(element) if name == "Slab" else id_type(element)
        if self.accept("("):
            args = [self.typ()]
            size = None
            if name.endswith(".Vector") and self.accept(","):
                # Keep the second argument's type spelling if it has one.
                # Only namespace binding determines whether it is a lane count.
                start = self.pos
                try:
                    operand = self.typ()
                    if self.t.text not in {")", ","}: raise Fault("E002", "Expected ')'", self.t)
                    args.append(operand)
                    if operand.elem is None and not operand.args and operand.size is None:
                        size = affine.Affine(0, ((operand.name, 1),))
                except Fault:
                    self.pos = start
                    length = affine.expression(self.expr(record=False))
                    size = length if length.symbols else length.constant
                    args.append(Ty("@simd.count"))
                while self.accept(","): args.append(self.typ())
            else:
                while self.accept(","): args.append(self.typ())
            self.expect(")")
            return Ty(name, size=size, args=tuple(args))
        if self.accept("!"):
            if result and self.accept("mut"):
                self.mut_result_parsed = True
                return Ty("error", Ty("ref", self.typ()), _named_type(self._named_types, name))
            return Ty("error", self.typ(), _named_type(self._named_types, name))
        return _named_type(self._named_types, name)
    def type_parameters(self):
        parameters = []
        if self.accept("("):
            while True:
                self.expect("comptime")
                name = self.ident()
                self.expect(":")
                parameters.append(Node("param", name, name.text, attrs={"type": self.typ()}))
                if not self.accept(","): break
            self.expect(")")
        attrs = {"type_params": parameters} if parameters else {}
        if self.accept("where"):
            from crank_lang.frontend.traits import parse_bound
            bounds = {}
            names = {param.value for param in parameters}
            while True:
                name = self.t
                parse_bound(self, bounds)
                if name.text not in names:
                    raise Fault("E220", f"Bound on {name.text} needs a declared data type parameter", name)
                if not self.accept(","): break
            attrs["bounds"] = bounds
        return attrs
    def program(self, *, item_docs=None, _declaration_ends=None):
        if self.internal_name is not None:
            self.diagnostics.append(Fault("E236", f"{self.internal_name.text} is internal to the closure lowering", self.internal_name,
                                          "An own fn value's environment pointer is not source syntax.").diagnostic)
        nodes = []
        while self.t.kind != "eof":
            start = self.pos
            self.variant_records = []
            try:
                nodes.append(self.decl())
                if _declaration_ends is not None and nodes[-1].kind in {"fn", "type"}:
                    _declaration_ends[nodes[-1].token.start] = self.tokens[self.pos - 1].end
                if item_docs is not None:
                    item_docs["declarations"].append((self.tokens[start], nodes[-1].kind, nodes[-1].value))
                if self.caught:
                    from crank_lang.frontend.error_handlers import misplaced
                    raise misplaced(self.caught[0])
                nodes += self.variant_records
            except Fault as e:
                self.caught.clear()
                self.diagnostics.append(e.diagnostic)
                nodes.append(Node("error", e.diagnostic.token))
                if self.pos == start: self.take()
                while self.t.kind != "eof" and self.t.text not in {"fn", "extern", "export", "pub", "type", "enum", "error", "context", "test", "module", "import", "keypolicy", "const", "trait", "impl"}: self.take()
        if getattr(self, "distinct_seen", False):
            from crank_lang.frontend.distinct_types import check_operation_lists
            check_operation_lists(nodes, self.diagnostics)
        exports = {}
        if any(n.kind in _MODULE_CONSTANT_KINDS for n in nodes):
            nodes = resolve_aliases_and_constants(
                nodes, self.diagnostics, exports, item_docs=item_docs)
        from crank_lang.frontend.traits import expand
        attrs = dict(exports)
        from crank_lang.frontend.error_handlers import enums_read
        if read := enums_read(self.source, self.tokens): attrs["enums_read"] = read
        return Node("program", self.tokens[0], children=expand(nodes, self.diagnostics, attrs), attrs=attrs)
    def decl(self):
        t = self.take()
        if t.text == "keypolicy":
            from crank_lang.frontend.key_policies import parse_declaration
            return parse_declaration(self, t)
        if t.text in {"trait", "impl"}:
            from crank_lang.frontend import traits
            return traits.parse_trait(self, t) if t.text == "trait" else traits.parse_impl(self, t)
        if t.text in {"module", "import"}:
            parts = []
            while self.t.kind != "eof" and self.t.line == t.line: parts.append(self.take().text)
            return Node(t.text, t, "".join(parts))
        if t.text == "export" or (t.text == "pub" and t.kind == "id"):
            # pub is the visibility keyword (docs/reference/collections.md);
            # pub(package) limits importers to the declaring file's directory.
            pub = t.text == "pub"
            scope = None
            if self.t.text == "(":
                if not pub: raise Fault("E002", "export takes no scope", t, "Write pub(package).")
                self.take(); scope = self.ident()
                if scope.text != "package": raise Fault("E002", "The only pub scope is pub(package)", scope)
                self.expect(")")
            n = self.decl()
            if n.kind not in {"fn", "foreign_allocator", "type", "context", "enum", "const", "type_alias", "trait"}: raise Fault("E002", "Only functions, allocator descriptors, types, enums, contexts, constants, type aliases and traits can be exported", t)
            if n.attrs.get("callback"):
                if pub or scope is not None: raise Fault("E325", "Only export gives a function to C", t, f'Write export extern "C" fn {n.value}')
                # With export, a body is a C entry point and an ordinary Crank function everywhere else.
                for key in ("foreign", "foreign_abi", "callback"): del n.attrs[key]
                n.attrs["c_export"] = n.attrs.pop("c_symbol")
            if not pub and n.kind not in {"fn", "foreign_allocator"}: raise Fault("E002", "export is for functions and allocators", t, "Write pub.")
            n.attrs["export"] = True
            if scope is not None: n.attrs["export_core"] = True
            return n
        if t.text == "error":
            # An error enum: variants with optional named fields and static messages.
            name = self.ident().text
            self.expect("{"); variants = []; seen = set(); messages = set()
            while self.t.text != "}" and self.t.kind != "eof":
                v = self.ident()
                if v.text == "include" and self.t.line == v.line and self.t.text not in {"=", ",", ";", "}", "(", "{"}:
                    _ERROR_INCLUDE_PARSED[0] = True
                    variants.append(Node("include",v,attrs={"type":self.typ()}))
                    self.accept(","); self.accept(";"); continue
                if self.t.text == "(": raise Fault("E310", "The data of an error variant has named fields", v, f"Write {v.text} {{ field: T }}.")
                if v.text in seen: raise Fault("E310", f"Duplicate error variant {v.text}", v)
                attrs = self.named_variant(t, name, v, {}).attrs if self.t.text == "{" else {"type": VOID}
                seen.add(v.text); message = f"{name}.{v.text}"
                if self.accept("="):
                    literal = self.expr(record=False)
                    if literal.kind != "literal" or type(literal.value) is not str:
                        raise Fault("E310", "An error variant message must be a string literal", v)
                    message = literal.value
                if message in messages: raise Fault("E310", f"Duplicate error message {message!r}", v)
                messages.add(message)
                variants.append(Node("variant_decl",v,v.text,attrs={**attrs,"message":message}))
                self.accept(","); self.accept(";")
            self.expect("}")
            if not 1 <= len(variants) <= 65535: raise Fault("E310", "An error enum declares 1 to 65535 variants", t)
            return Node("enum",t,name,variants,{"error_enum":True})
        if t.text == "enum":
            name = self.ident().text
            attrs = self.type_parameters()
            self.expect("{"); variants = []
            while self.t.text != "}" and self.t.kind != "eof":
                v = self.ident(); payload = VOID
                if v.text == "private" and self.t.kind == "id":
                    raise Fault("E206", "Enum variants cannot be private", v)
                if self.accept("("):
                    payload = self.typ(); self.expect(")")
                    if payload == VOID: raise Fault("E190", "Omit parentheses for a payload-free variant declaration", v)
                elif self.t.text == "{":
                    variants.append(self.named_variant(t, name, v, attrs))
                    self.accept(","); self.accept(";")
                    continue
                variants.append(Node("variant_decl",v,v.text,attrs={"type":payload}))
                self.accept(","); self.accept(";")
            self.expect("}")
            return Node("enum",t,name,variants,attrs)
        if t.text == "const":
            name = self.ident()
            self.expect(":"); ty = self.typ(); self.expect("=")
            value = self.expr(); self.accept(";")
            return Node("const", name, name.text, [value], {"type": ty})
        if t.text == "distinct" and t.kind == "id" and self.t.text == "type":
            from crank_lang.frontend.distinct_types import parse_declaration
            return parse_declaration(self, t)
        if t.text in {"type", "context"}:
            name = self.ident().text
            if t.text == "type" and self.accept("="):
                target = self.typ(); self.accept(";")
                return Node("type_alias", t, name, attrs={"type": target})
            attrs = self.type_parameters() if t.text == "type" else {}
            self.expect("{")
            fields = []
            while self.t.text != "}" and self.t.kind != "eof":
                private = None
                # Contextual modifier: a field merely named `private` is followed by ':'.
                if self.t.text == "private" and self.tokens[self.pos + 1].kind == "id":
                    private = self.take()
                    if t.text == "context": raise Fault("E206", "Context fields cannot be private", private)
                alignment = None
                if self.t.text == "align":
                    from crank_lang.frontend.field_alignment import parse_field_alignment
                    alignment = parse_field_alignment(self, t.text)
                f = self.ident(); self.expect(":")
                mutable = bool(self.accept("mut"))
                exclusive = mutable and self.t.text == "dyn" and self.tokens[self.pos + 1].kind == "id"
                if exclusive or self.t.text == "ref" and self.tokens[self.pos + 1].text == "dyn":
                    from crank_lang.frontend.traits import trait_path
                    if mutable != exclusive or t.text != "type":
                        raise Fault("E171", "Trait fields require an ordinary record", f)
                    if not exclusive: self.take()
                    self.take()
                    trait = trait_path(self)
                    ty = Ty(("mutdyn$" if exclusive else "dyn$") + trait)
                    fields.append(Node("field", f, f.text, attrs={"type": ty, "mutable": False,
                                                                  "private": private is not None, "dyn_trait": trait}))
                    attrs["dyn_fields"] = True
                    if exclusive:
                        fields[-1].attrs["dyn_mut"] = True
                        attrs["exclusive_fields"] = True
                else:
                    fields.append(Node("field", f, f.text, attrs={"type": self.typ(), "mutable": mutable,
                                                                  "private": private is not None}))
                if alignment is not None: fields[-1].attrs["align"] = alignment
                self.accept(","); self.accept(";")
            self.expect("}")
            return Node(t.text, t, name, fields, attrs)
        foreign = t.text == "extern"
        if foreign:
            abi = self.take()
            if abi.kind != "string" or abi.text != '"C"':
                raise Fault("E210", 'Only extern "C" is supported', abi)
            if self.t.text == "type":
                from crank_lang.frontend.c_interop import parse_extern_type
                return parse_extern_type(self, t)
            if self.accept("allocator"):
                name = self.ident().text
                self.expect(";")
                return Node("foreign_allocator", t, name, attrs={"foreign": True, "foreign_abi": "C", "c_symbol": name})
            self.expect("fn")
        if t.text == "fn" or foreign:
            name = self.ident().text
            self.expect("(")
            params = []
            dyn_params = False
            while self.t.text != ")":
                if foreign and self.t.text == "..":
                    raise Fault("E210", f"C function {name} takes variable arguments, which Crank cannot pass", self.t,
                                "Write a C function with fixed parameters that calls it, and import that one.")
                ct = bool(self.accept("comptime"))
                p = self.ident(); self.expect(":")
                mutable = bool(self.accept("mut"))
                readonly = not mutable and bool(self.accept("ref"))
                if self.t.text == "dyn" and self.tokens[self.pos + 1].kind == "id":
                    from crank_lang.frontend.traits import trait_path
                    if not (readonly or mutable) or ct or foreign or getattr(self, "in_trait", False):
                        raise Fault("E228", "Use ref dyn Trait or mut dyn Trait on an ordinary function", self.t)
                    self.take()
                    dyn_params = True
                    trait = trait_path(self)
                    # The view itself travels by value. Only its receiver can be writable.
                    attrs = {"type": Ty(("mutdyn$" if mutable else "dyn$") + trait),
                             "mutable": False, "comptime": False, "dyn_trait": trait}
                    if mutable: attrs["dyn_mut"] = True
                else:
                    attrs = {"type": self.typ(), "mutable": mutable, "comptime": ct}
                    if readonly: attrs["readonly"] = True
                params.append(Node("param", p, p.text, attrs=attrs))
                if not self.accept(","): break
            self.expect(")")
            arrow = bool(self.accept("->"))
            mut_return = arrow and bool(self.accept("mut"))
            self.result_position, self.mut_result_parsed = arrow and not mut_return, False
            dyn_return = None
            exclusive_dyn = mut_return and self.t.text == "dyn" and self.tokens[self.pos + 1].kind == "id"
            if exclusive_dyn or (self.result_position and self.t.text == "ref" and self.tokens[self.pos + 1].text == "dyn"
                    and self.tokens[self.pos + 2].kind == "id"):
                from crank_lang.frontend.traits import trait_path
                if foreign or getattr(self, "in_trait", False):
                    raise Fault("E228", "Borrowed trait returns require an ordinary function", self.t)
                if not exclusive_dyn: self.take()
                self.take()
                dyn_return = trait_path(self)
                dyn_params = True
                ret = Ty(("mutdyn$" if exclusive_dyn else "dyn$") + dyn_return)
                mut_return = False  # The descriptor travels by value.
            else:
                ret = self.typ() if arrow else VOID
            self.result_position = False
            using = self.ident().text if self.accept("using") else None
            constraints, bounds = [], {}
            if self.accept("where"):
                while True:
                    # Name ":" Trait is a bound; anything else stays an affine constraint.
                    if self.t.kind == "id" and self.tokens[self.pos + 1].text == ":":
                        from crank_lang.frontend.traits import parse_bound
                        parse_bound(self, bounds)
                    else: constraints.append(self.expr(record=False))
                    if not self.accept(","): break
            attrs = {"params": params, "return": ret, "using": using, "constraints": constraints}
            if dyn_params: attrs["dyn_params"] = True
            if dyn_return: attrs["dyn_return"] = dyn_return
            if bounds: attrs["bounds"] = bounds
            if mut_return: attrs["mut_return"] = True
            if self.mut_result_parsed: attrs["mut_result"] = True
            if foreign:
                attrs.update(foreign=True, foreign_abi="C", c_symbol=name)
                if self.t.text == "{":
                    # A body makes a C-callable callback (docs/design/interop-design.md section 1.5).
                    attrs["callback"] = True
                    return Node("fn", t, name, self.block(), attrs)
                self.expect(";")
                return Node("fn", t, name, attrs=attrs)
            if getattr(self, "in_trait", False):
                if self.t.text != "{": return Node("fn", t, name, attrs=attrs)
                self.in_trait = False
                attrs["trait_default"] = True
            body = self.block()
            if ret.name == "error" and ret.elem == VOID and not (body and body[-1].kind == "return"):
                # The closing brace, where the checker adds the return that the body leaves out.
                attrs["body_end"] = self.tokens[self.pos - 1]
            return Node("fn", t, name, body, attrs)
        if t.text == "test":
            label = self.take()
            if label.kind != "string": raise Fault("E002", "Expected a test name string", label)
            # test "name" (host: Host) { ... } receives a Host like main; see modules.adapt_entry.
            params = []
            if self.accept("("):
                while self.t.text != ")":
                    p = self.ident(); self.expect(":")
                    params.append(Node("param", p, p.text, attrs={"type": self.typ(), "mutable": False, "comptime": False}))
                    if not self.accept(","): break
                self.expect(")")
            attrs = {"params": params} if params else {}
            # "traps" is contextual: it names nothing anywhere else.
            if self.accept("traps"):
                code = self.t
                if code.text != "{": self.take()
                if code.text in PORTABLE_TRAPS: attrs["traps"] = PORTABLE_TRAPS[code.text]
                else:
                    self.diagnostics.append(Fault("E717", f"{code.text!r} is not a trap name that every backend reports", code,
                                                  f"Use one of {', '.join(PORTABLE_TRAPS)}.").diagnostic)
            test = Node("test", t, label.text[1:-1], self.block(), attrs)
            from crank_lang.frontend.error_handlers import uses_try
            if uses_try(test): attrs["body_end"] = self.tokens[self.pos - 1]  # as for an E!void function
            return test
        raise Fault("E002", f"Expected a declaration, found {t.text!r}", t)
    def block(self):
        self.expect("{")
        stmts = []
        tokens = self.tokens
        while True:
            start = self.pos
            t = tokens[start]
            if t.kind == "eof" or t.text == "}": break
            outer_caught = len(self.caught)
            try:
                statement = self.stmt()
                if len(self.caught) > outer_caught:
                    from crank_lang.frontend.error_handlers import place_handlers
                    stmts.extend(place_handlers(statement, self.caught[outer_caught:]))
                    del self.caught[outer_caught:]
                stmts.append(statement)
            except Fault as e:
                del self.caught[outer_caught:]
                self.diagnostics.append(e.diagnostic)
                stmts.append(Node("error", e.diagnostic.token))
                self.recover_statement(start, e.diagnostic.token.line)
                if self.recovery_declaration(self.pos): break
        self.expect("}")
        return stmts
    def recovery_declaration(self, at):
        # A named function starts a declaration, unlike an anonymous fn expression.
        text = self.tokens[at].text
        if text in {"test", "extern"}: return self.tokens[at + 1].kind == "string"
        if text == "pub" and self.tokens[at + 1].text == "(": return True
        return (text in {"fn", "type", "enum", "trait", "impl", "error", "context", "const", "pub", "export", "keypolicy"}
                and self.tokens[at + 1].kind == "id")
    def recover_statement(self, start, line):
        # An unfinished argument can have consumed the block's closing brace.
        # Conversely a bad field can leave a record's closing brace unread.
        # Count from the statement start so only an unmatched brace ends the block.
        resume = max(start + 1, self.pos)
        at, depth = start, 0
        while True:
            token = self.tokens[at]
            if token.kind == "eof": break
            # A field on the next line still belongs to the broken record.
            # If braces are missing, leave the next declaration to program().
            if at > start and self.recovery_declaration(at): break
            if at >= resume and token.line > line and depth == 0: break
            if token.text == "}":
                if depth == 0 or self.recovery_declaration(at + 1): break
                depth -= 1
            elif token.text == "{": depth += 1
            at += 1
        self.pos = at
    def named_variant(self, enum_token, enum, variant, attrs):
        """Variant { field: T, ... }: a variant whose payload is a record only the compiler can name."""
        self.expect("{"); fields = []
        while self.t.text != "}" and self.t.kind != "eof":
            f = self.ident()
            if f.text == "private" and self.t.kind == "id": raise Fault("E206", "Variant fields cannot be private", f)
            self.expect(":"); ty = self.typ()
            fields.append(Node("field", f, f.text, attrs={"type": ty, "mutable": False, "private": False}))
            self.accept(","); self.accept(";")
        self.expect("}")
        if not fields: raise Fault("E190", "Omit braces for a payload-free variant declaration", variant)
        record = variant_record_name(enum, variant.text)
        parameters = attrs.get("type_params", ())
        # display_name makes print show the record under the variant's own name.
        record_attrs = {"display_name": variant.text, "variant_record": True}
        if parameters: record_attrs["type_params"] = [deepcopy(p) for p in parameters]
        self.variant_records.append(Node("type", enum_token, record, fields, record_attrs))
        payload = Ty(record, args=tuple(Ty(p.value) for p in parameters))
        # The spelled field list marks a named-field variant and serves editor tooling.
        spelled = ", ".join(f"{f.value}: {f.attrs['type']}" for f in fields)
        return Node("variant_decl", variant, variant.text, attrs={"type": payload, "named_fields": spelled})
    def field_pattern(self, ignore):
        """{field: binding, field, ...}; with ignore, field: _ leaves a field unbound."""
        self.expect("{")
        pattern = {}
        while self.t.text != "}":
            field = binding = self.ident()
            if self.accept(":"): binding = self.ident()
            if field.text in pattern: raise Fault("E753", f"Field {field.text} is bound twice", field)
            if binding.text == "_" and (not ignore or binding is field):
                raise Fault("E002", "Destructuring binds every field; '_' is not supported", binding)
            if ignore and self.t.text in {".", "(", "{"}:
                raise Fault("E703", "A field pattern binds a name; match the field's value in the arm body", self.t)
            pattern[field.text] = Node("destructure_field", binding, binding.text)
            if not self.accept(","): break
        self.expect("}")
        return pattern
    def field_pattern_follows(self):
        """True when an arm's "{" opens a field pattern rather than its body.

        No body statement starts with "name ,", and "name :" there is only a
        loop label. "{ name }" and "{ }" are patterns when a body follows, and
        "{ name }," is one when another variant of the arm follows.
        """
        tokens, pos = self.tokens, self.pos
        if tokens[pos].text != "{": return False
        if tokens[pos + 1].text == "}": return tokens[pos + 2].text == "{"
        if tokens[pos + 1].kind != "id": return False
        after = tokens[pos + 2].text
        if after == ":": return tokens[pos + 3].text not in {"while", "for"}
        if after == ",": return True
        if after != "}": return False
        return tokens[pos + 3].text == "{" or (tokens[pos + 3].text == "," and tokens[pos + 4].kind == "id"
                                               and tokens[pos + 5].text in {".", "("})
    def destructure(self, keyword):
        """let Type {field: binding, field, ...} = source"""
        head = self.t
        ty = self.typ()
        pattern = self.field_pattern(False)
        self.expect("=")
        n = Node("destructure", head, ty.name, [self.expr()], {"type": ty, "pattern": pattern})
        self.accept(";")
        return n
    def stmt(self):
        # Keyword dispatch reads the current spelling once; matching a keyword
        # and taking its token is what accept() did for each candidate.
        tokens = self.tokens
        t = tokens[self.pos]
        text = t.text
        if t.kind == "id" and tokens[self.pos + 1].text == ":":
            return self.labelled_loop()
        if (text == "let" or text == "mut") and self.pattern_head_follows():
            if text == "mut": raise Fault("E002", "Destructuring patterns use let; bindings are immutable", t)
            self.take(); return self.destructure(t)
        if text == "let" or text == "mut":
            self.take(); name = self.ident()
            typed = self.accept(":")
            if (typed and self.t.text in {"ref", "mut"} and self.tokens[self.pos + 1].text == "dyn"
                    and self.tokens[self.pos + 2].kind == "id"):
                from crank_lang.frontend.traits import trait_path
                if text != "let":
                    raise Fault("E171", "A local trait view requires a let binding", self.t)
                exclusive = self.take().text == "mut"
                self.take()
                trait = trait_path(self)
                self.expect("=")
                n = Node("bind", name, name.text, [self.expr()],
                         {"mutable": False, "type": Ty(("mutdyn$" if exclusive else "dyn$") + trait),
                          "dyn_trait": trait})
                if exclusive: n.attrs["dyn_mut"] = True
            else:
                ty = self.typ() if typed else None
                self.expect("=")
                n = Node("bind", name, name.text, [self.expr()], {"mutable": text == "mut", "type": ty})
        elif text in LEAVING:
            n = self.leave()
        elif text == "match":
            self.take()
            borrowed = self.t.text == "borrow" and self.tokens[self.pos + 1].kind == "id"
            if borrowed: self.take()
            value = self.expr(record=False); self.expect("{"); arms = []
            wildcard = wildcard_token = None
            if self.t.kind in _ARM_LITERALS or self.t.text in {"-", "true", "false"} or (self.t.text == "_" and self.tokens[self.pos + 1].text == "{"):
                if borrowed: raise Fault("E704", "match borrow requires an enum value", t)
                return self.literal_match(t, value)
            while self.t.text != "}" and self.t.kind != "eof":
                owner = self.t
                if owner.text == "_" and self.tokens[self.pos + 1].text == "{":
                    self.take(); wildcard = self.block(); self.accept(","); wildcard_token = (owner.file, owner.line)
                    if self.t.text != "}": raise Fault("E700", "The wildcard arm _ must be the single last arm", owner)
                    break
                if owner.kind in _ARM_LITERALS or owner.text in {"-", "true", "false"}:
                    raise Fault("E701", "Literal arms cannot be mixed with variant arms", owner)
                # Enum.Variant, or namespace.Enum.Variant for a qualified enum.
                enum_type = self.typ(qualified=self.arm_enum_is_qualified())
                self.expect("."); variant = self.ident()
                binding, nested, pattern, inner = self.arm_pattern()
                attrs = {"enum": enum_type.name, "payload_name": binding}
                if enum_type != Ty(enum_type.name):
                    attrs["enum_type"] = enum_type
                if pattern is not None: attrs["pattern"] = pattern
                alternatives = self.arm_alternatives(enum_type, inner)
                if alternatives: attrs["alternatives"] = alternatives
                arm = Node("arm", variant, variant.text, self.block(), attrs)
                if nested is not None: arm.attrs["nested"] = nested
                arms.append(arm)
                self.accept(",")
            self.expect("}")
            if any("nested" in arm.attrs for arm in arms):
                arms = self.group_nested_arms(arms, wildcard, borrowed)
            n = Node("match",t,children=[value],attrs={"arms":arms})
            if wildcard is not None: n.attrs.update({"wildcard": True, "else": wildcard, "wildcard_arm": wildcard_token})
            if borrowed: n.attrs["borrowed"] = True
        elif text == "if":
            self.take()
            cond = self.expr(record=False); body = self.block()
            other = []
            if self.accept("else"):
                other = [self.stmt()] if self.t.text == "if" else self.block()
            n = Node("if", t, children=[cond], attrs={"body": body, "else": other})
        elif text == "while":
            self.take()
            cond = self.expr(record=False)
            n = Node("while", t, children=[cond], attrs={"body": self.block()})
        elif text == "for":
            self.take()
            mutable = bool(self.accept("mut")); var = self.ident(); self.expect("in")
            seq = self.expr(record=False)
            if self.accept(".."):
                # a..=b includes b, spelled as in a match arm.
                inclusive = bool(self.accept("="))
                if mutable: raise Fault("E002", "The index of a range loop cannot be changed", var, "Write for " + var.text + " in a..b.")
                # Two children mark a range; its token is the index, which the lowered loop declares.
                n = Node("for", var, var.text, [seq, self.expr(record=False)], {"mutable": False, **({"inclusive": True} if inclusive else {})})
                n.attrs["body"] = self.block()
            else: n = Node("for", t, var.text, [seq], {"mutable": mutable, "body": self.block()})
        elif text == "unsafe" and self.tokens[self.pos + 1].text == "{":
            self.take()
            n = Node("unsafe", t, attrs={"body": self.block()})
        elif text == "with":
            self.take()
            cap = self.ident(); self.expect("="); value = self.expr(applied_record=False)
            n = Node("with", t, cap.text, [value], {"body": self.block()})
        elif text == "defer":
            self.take()
            n = Node("defer", t, children=[self.expr()])
        else:
            lhs = self.expr()
            op = tokens[self.pos]
            if op.text in ASSIGNMENTS:
                self.take()
                n = Node("assign", op, op.text, [lhs, self.expr()])
            else: n = Node("expr", t, children=[lhs])
        pos = self.pos
        if tokens[pos].text == ";": self.pos = pos + 1
        return n
    def leave(self, record=True, ends=("}", ";")):
        """fail X, return [x], break [label] or continue [label]: a statement, or what catch does on failure."""
        t = self.take()
        bare = self.t.kind == "eof" or self.t.text in ends or self.t.line > t.line
        if t.text == "fail":
            if bare:
                raise Fault("E002", "fail needs the error to fail with on the same line", t, "Write fail Error.Variant.")
            # A failing return of the call fail(X); no later pass sees the statement form.
            return Node("return", t, children=[Node("call", t, children=[Node("name", t, "fail"), self.expr(record=record)])])
        if t.text == "return" and self.t.text == "fail" and not bare: raise Fault("E002", "fail leaves the function without return", t, "Write fail X.")
        if t.text == "return": return Node("return", t, children=[] if bare else [self.expr(record=record)])
        # A label names the loop to leave; it sits on the keyword's line.
        label = (self.ident().text if self.t.kind == "id" and self.t.line == t.line
                 and self.t.text not in _FIXED_SPELLINGS else None)
        if label is not None and label not in self.labels and self.t.kind != "eof" and self.t.line == t.line and self.t.text not in ends:
            # What follows may not parse as a statement, which would hide that the name was read as a label.
            raise Fault("E109", f"{t.text} {label} names no enclosing loop", t,
                        f"A name on the line of {t.text} is its label. Start the next statement on a new line, or write {t.text}; {label}.")
        return Node(t.text, t, label)
    def labelled_loop(self):
        """label: while ... or label: for ...; break label and continue label name it."""
        label = self.ident(); self.expect(":")
        if self.t.text not in {"while", "for"}:
            raise Fault("E114", f"Label {label.text} must precede a while or for loop", label)
        self.labels.append(label.text)
        try: n = self.stmt()
        finally: self.labels.pop()
        n.attrs["label"] = label.text
        return n
    def pattern_head_follows(self):
        """True when let/mut starts Type {, Type(, namespace.Type { or namespace.Type(."""
        tokens, pos = self.tokens, self.pos + 1
        if tokens[pos].kind != "id": return False
        if tokens[pos + 1].text == "." and tokens[pos + 2].kind == "id":
            pos += 2
        return tokens[pos + 1].text in {"{", "("}
    def arm_enum_is_qualified(self):
        """True when a match arm starts namespace.Enum.Variant or namespace.Enum(args).Variant."""
        tokens, pos = self.tokens, self.pos
        if tokens[pos + 1].text != "." or tokens[pos + 2].kind != "id":
            return False
        if tokens[pos + 3].text == ".":
            return True
        if tokens[pos + 3].text != "(":
            return False
        depth, pos = 0, pos + 3
        while tokens[pos].kind != "eof":
            if tokens[pos].text == "(": depth += 1
            elif tokens[pos].text == ")":
                depth -= 1
                if depth == 0: return tokens[pos + 1].text == "."
            pos += 1
        return False
    def record_literal(self, token, instance=None, name=None):
        self.expect("{")
        fields = {}
        while self.t.text != "}":
            f = self.ident()
            # "field" alone is "field: field". A move stays visible, so it needs the long form.
            if f.text == "move" and self.t.kind == "id":
                raise Fault("E002", f"Write {self.t.text}: move {self.t.text}; a moved field names its source", f)
            short = self.t.text == "," or self.t.text == "}"
            if not short: self.expect(":")
            if f.text in fields: raise Fault("E002", f"Duplicate field {f.text}", f)
            fields[f.text] = Node("name", f, f.text) if short else self.expr()
            if not self.accept(","): break
        self.expect("}")
        attrs = {"fields": fields}
        if instance is not None:
            attrs["instance_type"] = instance
        return Node("record", token, name or token.text, attrs=attrs)
    def closure_literal(self, t):
        """fn [mode name, ...](p: T, ...) -> R { body }

        The list may be left out when it is empty, and so may all parameter types and
        the return type: each is None here until the callee's fn type fills it in."""
        captures, listed = [], self.accept("[")
        while listed and self.t.text != "]":
            mode = self.take()
            if mode.text not in {"ref", "copy", "mut", "move"} or self.t.kind != "id":
                raise Fault("E235", "A capture is a mode (ref, copy, mut or move) and a local name", mode)
            name = self.ident()
            captures.append(Node("capture", name, name.text, attrs={"mode": mode.text}))
            if not self.accept(","): break
        if listed: self.expect("]")
        self.expect("(")
        params = []
        while self.t.text != ")":
            p = self.ident()
            ty = self.typ() if self.accept(":") else None
            params.append(Node("param", p, p.text, attrs={"type": ty, "mutable": False, "comptime": False}))
            if (ty is None) != (params[0].attrs["type"] is None):
                bare = next(q for q in params if q.attrs["type"] is None)
                raise Fault("E002", f"Closure parameter {bare.value} has no type, but another one has", bare.token,
                            "Write the type of every parameter or of none.")
            if not self.accept(","): break
        self.expect(")")
        ret = self.typ() if self.accept("->") else None
        return Node("closure", t, None, self.block(), {"captures": captures, "params": params, "return": ret})
    def arm_pattern(self):
        """What an arm binds of its variant: (payload name, nested arm, field pattern, first token of a nested pattern)."""
        if self.field_pattern_follows(): return None, None, self.field_pattern(True), None
        if not self.accept("("): return None, None, None, None
        binding = nested = inner = None
        if self.t.kind == "id" and self.tokens[self.pos + 1].text in {".", "("}:
            inner = self.t; nested = self.nested_pattern()
        else: binding = self.ident().text
        self.expect(")")
        return binding, nested, None, inner
    def arm_alternatives(self, enum_type, inner):
        """The further variants of one arm, as in Shape.Dot(x), Shape.Ring { x, r: _ } { ... }.

        Each is written in full with the enum of the first. The checker compares what they
        bind (shared_arms.py). inner is the nested pattern of the first, which stands alone.
        """
        alternatives = []
        while self.accept(","):
            token = self.t
            if inner is None:
                if token.text == "_":
                    raise Fault("E700", "The wildcard arm _ stands alone", token)
                alternative_type = self.typ(qualified=self.arm_enum_is_qualified())
                if alternative_type != enum_type:
                    raise Fault("E190", f"One arm names variants of one enum: {alternative_type.name} is not {enum_type.name}", token)
                self.expect("."); variant = self.ident()
                binding, _, pattern, inner = self.arm_pattern()
            if inner is not None:
                raise Fault("E190", "An arm that names several variants takes no nested pattern", inner,
                            "Write a separate arm for it, or match the payload in the arm body.")
            attrs = {"payload_name": binding}
            if pattern is not None: attrs["pattern"] = pattern
            alternatives.append(Node("variant", variant, variant.text, attrs=attrs))
        return alternatives
    def nested_pattern(self):
        """Parse a payload variant. Only the terminal variant can introduce names."""
        inner_type = self.typ(qualified=self.arm_enum_is_qualified())
        self.expect("."); variant = self.ident(); binding = None
        pattern = self.field_pattern(True) if self.t.text == "{" else None
        nested = None
        if pattern is None and self.accept("("):
            if self.t.kind == "id" and self.tokens[self.pos + 1].text in {".", "("}:
                nested = self.nested_pattern()
            else: binding = self.ident().text
            self.expect(")")
        attrs = {"enum": inner_type.name, "payload_name": binding}
        if nested is not None: attrs["nested"] = nested
        if inner_type != Ty(inner_type.name): attrs["enum_type"] = inner_type
        if pattern is not None: attrs["pattern"] = pattern
        return Node("arm", variant, variant.text, [], attrs)
    def group_nested_arms(self, arms, wildcard, borrowed, path=()):
        """Fold the nested arms of one outer variant into one arm holding an inner match.

        Each nesting level stays a visible tag test; a variant the inner arms
        leave out runs the outer wildcard body, copied into the inner match.
        """
        grouped = []; inner_matches = {}
        for arm in arms:
            nested = arm.attrs.pop("nested", None)
            if nested is None: grouped.append(arm); continue
            nested.children = arm.children
            key = (arm.attrs.get("enum_type", arm.attrs["enum"]), arm.value)
            if key not in inner_matches:
                payload = f"@nested_{arm.token.start}"
                # Ownership of a generic payload is known after specialization.
                value = Node("name", arm.token, payload)
                inner = Node("match", arm.token, children=[value], attrs={"arms": []})
                inner.attrs["pattern_path"] = (*path, arm.value)
                # The copied wildcard serves the outer arms too, so it may cover no inner variant.
                if wildcard is not None: inner.attrs.update({"wildcard": True, "else": copy.deepcopy(wildcard), "inherited_wildcard": True})
                if borrowed: inner.attrs["borrowed"] = True
                inner_matches[key] = inner
                arm.attrs["payload_name"] = payload; arm.children = [inner]
                grouped.append(arm)
            inner_matches[key].attrs["arms"].append(nested)
        for inner in inner_matches.values():
            inner.attrs["arms"] = self.group_nested_arms(inner.attrs["arms"], wildcard, borrowed, inner.attrs["pattern_path"])
        return grouped
    def literal_match(self, t, value):
        """Parse literal and range arms into one scrutinee binding and an if chain.

        The checker validates the recorded arm ranges against the scrutinee type.
        """
        def bound():
            token = self.take(); negative = token.text == "-"
            number = self.take() if negative else token
            integer = integer_literal(number) if number.kind == "number" else None
            if integer is None: raise Fault("E701", "Match arms take integer or bool literals", number)
            literal = Node("literal", number, integer)
            return (-literal.value, Node("prefix", token, "-", [literal])) if negative else (literal.value, literal)
        name = f"@match_literal_{t.start}"
        def scrutinee(token): return Node("name", token, name)
        arms = []; ranges = []; wildcard = rest_arm = texts = None
        while self.t.text != "}" and self.t.kind != "eof":
            token = self.t
            if token.text == "_" and self.tokens[self.pos + 1].text == "{":
                self.take(); wildcard = self.block(); self.accept(","); rest_arm = (token.file, token.line)
                if self.t.text != "}": raise Fault("E700", "The wildcard arm _ must be the single last arm", token)
                break
            condition = None
            while True:
                # One arm may list several literals and ranges: 1, 3..=5 { ... }.
                part = self.t
                if part.kind in _ARM_LITERALS or part.text in {"-", "true", "false"}:
                    if texts is None: texts = part.kind == "string"
                    elif texts != (part.kind == "string"): raise Fault("E701", "Text arms cannot be mixed with number or bool arms", part)
                if part.kind == "string":
                    test = Node("binary", part, "==", [scrutinee(part), self.string(self.take())])
                    if self.t.text == "..": raise Fault("E701", "A text arm takes no range", self.t)
                elif part.text in {"true", "false"}:
                    self.take(); low = high = int(part.text == "true"); kind = "bool"
                    test = Node("binary", part, "==", [scrutinee(part), Node("literal", part, part.text == "true")])
                elif part.kind == "number" or part.text == "-":
                    kind = "int"; low, low_node = bound(); high = low
                    if self.t.text == "..":
                        self.take(); self.expect("=")
                        high, high_node = bound()
                        test = Node("binary", part, "and", [Node("binary", part, ">=", [scrutinee(part), low_node]),
                                                            Node("binary", part, "<=", [scrutinee(part), high_node])])
                    else:
                        test = Node("binary", part, "==", [scrutinee(part), low_node])
                elif part.text == "_" and condition is not None:
                    raise Fault("E700", "The wildcard arm _ stands alone", part)
                else:
                    raise Fault("E701", "Literal arms cannot be mixed with variant arms", part)
                if not texts: ranges.append([low, high, kind])
                condition = test if condition is None else Node("binary", part, "or", [condition, test])
                if not self.accept(","): break
            arms.append((token, condition, self.block()))
            self.accept(",")
        self.expect("}")
        chain = wildcard or []
        for token, condition, body in reversed(arms):
            chain = [Node("if", token, children=[condition], attrs={"body": body, "else": chain, "literal_arm": True})]
            # The arm whose else is the wildcard's body names the file and line of that arm, for crank test
            # --coverage. Not a Token: a walk that asks a value for .kind would take one for a node.
            if rest_arm is not None: chain[0].attrs["rest_arm"] = rest_arm; rest_arm = None
        binding = Node("bind", t, name, [value], {"mutable": False, "type": None})
        return Node("if", t, children=[Node("literal", t, True)],
                    attrs={"body": [binding, *chain], "else": [], "match_scope": True,
                           "literal_match": {"arms": ranges, "wildcard": wildcard is not None, **({"texts": True} if texts else {})}})
    @staticmethod
    def string(t):
        try: value = _string_value(t)
        except ValueError: raise Fault("E001", "Invalid string escape", t)
        # ASCII text holds no surrogate, so only other text is searched for one.
        if not value.isascii() and any(0xd800 <= ord(c) <= 0xdfff for c in value): raise Fault("E001","Strings must contain valid Unicode scalar values",t)
        return Node("literal", t, value)

    def expr(self, minimum=0, record=True, applied_record=True):
        tokens = self.tokens
        pos = self.pos
        t = tokens[pos]
        kind, text = t.kind, t.text
        if kind != "eof": self.pos = pos + 1
        if kind == "id" and text not in _EXPRESSION_WORDS:
            # A plain name, first because it is the usual operand. The words left out
            # are read by the forms below, or fall to the bare name at their end.
            if record and tokens[self.pos].text == "{" and text[:1].isupper():
                n = self.record_literal(t)
            elif text == "task_scope" and tokens[self.pos].kind == "id" and tokens[self.pos + 1].text == "=":
                scope = self.take(); self.take()
                init = self.expr(record=False)
                _TASK_FORMS_PARSED[0] = True
                return Node("task_scope", t, scope.text, [init], {"body": self.block()})
            elif text == "spawn" and tokens[self.pos].kind == "id" and tokens[self.pos + 1].text == ",":
                scope = self.take(); self.take()
                _TASK_FORMS_PARSED[0] = True
                return Node("spawn", t, scope.text, [self.expr(13, record)])
            else:
                if (text == "time" or text == "task") and tokens[self.pos].text == ".":
                    _TASK_FORMS_PARSED[0] = True  # time.* and task.* forms lower in task_forms
                n = Node("name", t, text)
        elif kind == "number" and text[0] == "'":
            # The number itself; "byte" only makes u8 its type where no other is expected.
            n = Node("literal", t, byte_literal(text), attrs={"byte": True})
        elif kind == "number":
            integer = integer_literal(t)
            n = Node("literal", t, float(text) if integer is None else integer)
        elif kind == "string":
            n = self.string(t)
        elif text == "true" or text == "false": n = Node("literal", t, text == "true")
        elif text in {"-", "!", "~", "try", "mut", "move"} or (text == "ref" and self.t.kind == "id" and self.t.text not in {"and", "or", "catch", "as"}):
            n = Node("prefix", t, text, [self.expr(13, record)])
        elif text == "(":
            n = self.expr(); self.expect(")")
        elif text == "[":
            self.pos -= 1
            ty = self.typ()
            # []T written as a compile-time argument: Option([]u8).
            if ty.name == "slice" and self.t.text in {")", ","}: return slice_operand(ty, t)
            self.expect("{")
            elems = []
            # Right after the brace "repeat" is this word; before "(" it stays a function name.
            word = self.take() if self.t.text == "repeat" and tokens[self.pos + 1].text != "(" else None
            if word is not None:
                if self.t.text in {",", "}"}:
                    raise Fault("E002", "repeat needs a value", word, "Write { repeat 0 }, or { (repeat) } for a variable of that name.")
                elems.append(self.expr())
                if not repeatable(elems[0]):
                    raise Fault("E002", "repeat takes a value that can be copied without running code again", elems[0].token,
                                "Bind it first: let value = ..., then { repeat value }.")
                self.accept(",")
                if self.t.text != "}": raise Fault("E002", "repeat takes one value and fills the whole array", self.t)
            while self.t.text != "}":
                elems.append(self.expr())
                if not self.accept(","): break
            self.expect("}")
            n = Node("array", t, children=elems, attrs={"type": ty})
            if word is not None:
                n.attrs["repeat"] = False
                expand_repeat(n)
        elif text == "fn" and self.t.text in {"[", "("}:
            n = self.closure_literal(t)
        elif text == "own" and self.t.text == "fn" and self.t.line == t.line:
            raise Fault("E130", "A function type cannot be a generic or element type argument yet", t,
                        "Put the own fn in a record field and use the record type here.")
        elif kind == "id":
            # ref, fn or own where none of their forms above applies: a variable of that name.
            n = Node("name", t, text)
        else: raise Fault("E002", f"Expected an expression, found {t.text!r}", t)
        continues = self._CONTINUES
        while True:
            pos = self.pos
            t = tokens[pos]
            text = t.text
            # Nothing below reads a spelling outside this set: its precedence is -1.
            if text not in continues and minimum >= 0: break
            if text == "(" and 14 >= minimum:
                self.pos = pos = pos + 1
                children = [n]
                while tokens[pos].text != ")":
                    # A delimiter directly after a simple operand rules
                    # out every continuation. Preserve recursive entries for
                    # subclasses and the ordinary literal decoder for escapes,
                    # prefixed numbers, bytes and floating-point values.
                    arg = tokens[pos]
                    simple = (arg.kind in {"id", "number"} and tokens[pos + 1].text in {",", ")"}
                              and type(self) is Parser)
                    if simple and arg.kind == "id" and arg.text not in _EXPRESSION_WORDS:
                        self.pos = pos = pos + 1
                        children.append(Node("name", arg, arg.text))
                    elif simple and arg.kind == "number" and arg.text.isdigit():
                        self.pos = pos = pos + 1
                        children.append(Node("literal", arg, int(arg.text)))
                    elif simple and arg.text in {"true", "false"}:
                        self.pos = pos = pos + 1
                        children.append(Node("literal", arg, arg.text == "true"))
                    else:
                        children.append(self.expr())
                        pos = self.pos
                    if tokens[pos].text != ",": break
                    self.pos = pos = pos + 1
                if tokens[pos].text == ")": self.pos = pos + 1
                else: self.expect(")")
                n = Node("call", t, children=children); continue
            if (text == "{" and record and applied_record and n.kind == "call" and len(n.children) > 1
                    and (n.children[0].kind == "name" or qualified_name(n.children[0]))):
                n = self.record_literal(n.children[0].token, type_operand(n, qualified=True),
                                        qualified_name(n.children[0]))
                continue
            if text == "." and 14 >= minimum:
                self.pos = pos + 1; name = self.ident()
                if tokens[self.pos].text == "(" and n.kind == "name":
                    qualified = f"{n.value}.{name.text}"
                    if qualified in NUMERIC_INTRINSICS or qualified in BUFFER_INTRINSICS or qualified in BYTE_BUILDER_INTRINSICS:
                        n = Node("name", name, qualified); continue
                if tokens[self.pos].text == "{" and record and name.text[:1].isupper() and enum_path(n):
                    # Enum.Variant { ... }: a constructor call on the variant's record,
                    # whose type the checker reads from the enum.
                    payload = self.record_literal(name, name="@variant")
                    payload.attrs["variant_payload"] = True
                    n = Node("call", t, children=[Node("member", name, name.text, [n]), payload]); continue
                if (tokens[self.pos].text == "{" and record and n.kind == "name"
                        and name.text[:1].isupper()):
                    # namespace.Record { ... }
                    n = self.record_literal(name, name=f"{n.value}.{name.text}"); continue
                n = Node("member", name, name.text, [n]); continue
            if text == "[" and 14 >= minimum:
                self.pos = pos + 1; idx = self.expr()
                if self.accept(".."):
                    open_end = self.accept("]")
                    if open_end:
                        # x[a..] is x[a..x.len]; the base is a side-effect-free place.
                        if not open_slice_base(n): raise Fault("E002", "An open range needs a variable, field, or element base", t)
                        end = Node("member", t, "len", [deepcopy(n)])
                    else:
                        end = self.expr(); self.expect("]")
                    n = Node("slice", t, children=[n, idx, end], attrs={"open_end": True} if open_end else {})
                else:
                    self.expect("]")
                    n = Node("index", t, children=[n, idx])
                continue
            if text == "as" and 12 >= minimum:
                self.take(); n = Node("cast", t, children=[n], attrs={"type": self.typ()}); continue
            p = self.PRECEDENCE.get(text, -1)
            if p < minimum: break
            if t.kind != "eof": self.pos = pos + 1
            if text == "catch" and (self.t.text in {"|", "{"} or self.t.text in LEAVING):
                from crank_lang.frontend.error_handlers import parse_handler
                n = parse_handler(self, t, n, record); continue
            n = Node("binary", t, text, [n, self.expr(p + 1, record)])
        return n

@dataclass
class Binding:
    ty: Ty
    mutable: bool
    borrowed_alias: bool = False
    alias_mutable: bool = False
    # For a local that holds views, the names it borrows from; none means static bytes. None: not known here.
    view_sources: frozenset | None = None
    # The declaring node for editor indexing and string-literal repair hints.
    site: object = field(default=None, compare=False, repr=False)
    # The index of a range loop: only the loop's own step changes it.
    loop_index: bool = False
    # The start of a range loop over two literals, which counts in usize for want of a type.
    literal_start: object = None
    # A local bound with let x = mut to a mut-result call.
    writable_result: bool = False
    raw_span: object = field(default=None, compare=False, repr=False)
    # Shared only by exact let copies of an immutable integer.
    slice_symbol: str | None = field(default=None, compare=False, repr=False)
    exclusive_slot: bool = False
    view_declaration: Token | None = field(default=None, compare=False, repr=False)
    # mut rest: []T. The variable may be set to another view, but nothing is written through it, so
    # `mutable` stays false: whatever asks for a writable slice finds a read-only one.
    moves: bool = False
    # E110 distinguishes parameters, loop elements and elements that shadow their collection.
    origin: str = field(default="", compare=False, repr=False)

class FailedBinding:
    """A local whose statement was refused, so that nothing is known of its type.

    Whatever needs the type stops at its statement, without a report of its own: the
    error that made the binding is in the diagnostics already."""
    mutable, borrowed_alias, alias_mutable, view_sources, site = True, False, False, None, None
    loop_index, literal_start, writable_result, raw_span = False, None, False, None
    slice_symbol, exclusive_slot, view_declaration, moves = None, False, None, False
    origin = ""
    def __init__(self, name, token): self.name, self.token = name, token
    @property
    def ty(self):
        fault = Fault("E101", f"Unknown name {self.name!r}", self.token, "The value of its declaration has an error.")
        fault.diagnostic.follows = True
        raise fault

# The hint of E316, the string error of !T and fail "text".
NAME_THE_ERROR = "Declare the errors with error Error { ... } and write Error!T, or use an enum of the library such as mem.Error."

def error_messages(records, ty):
    """Static messages of the error enum of E!T, indexed by code - 1."""
    if ty.name != "error": return None
    return [variant.attrs["message"] for variant in records[ty.size.name].children]

def entry_result(ty):
    """main returns void, i32, or an error union of either."""
    return (ty.elem if ty.name == "error" else ty) in {VOID, Ty("i32")}

def holds_view(root, declaration_of, fields_of, known):
    """Whether a record or enum reaches a slice, reference or borrowed trait field, through
    records and enums at any depth. A container is not entered: it stores no view.
    known keeps the answers per type; one that met a name without a declaration
    (a type parameter, an instance still to come) is not kept. The walk has its own
    stack: declaration chains can be deeper than the host's."""
    if root in known: return known[root]
    parents, pending, complete = {root: None}, [root], True
    while pending:
        ty = pending.pop()
        if known.get(ty) is not None:
            found = known[ty]
        else:
            found, declaration = False, declaration_of(ty)
            if declaration is None: complete = False
            elif declaration.kind in {"type", "enum"}:
                for field, held in fields_of(ty):
                    if held.name == "slice" or held.name == "ref" or field.attrs.get("dyn_trait"): found = True
                    elif (held.elem is None and held not in parents and held.name not in TYPES
                          and held.name not in RAW_POINTER_TYPES):
                        parents[held] = ty
                        pending.append(held)
        if found:
            while ty is not None: known[ty], ty = True, parents[ty]
            return True
    if complete: known.update(dict.fromkeys(parents, False))
    return False


class ViewTypes:
    """Which types carry views (docs/reference/stored-views.md).

    The checker and GenericData share these answers. Inside a generic body
    Cursor(T) has no instance yet, so its template answers with the arguments
    substituted: value_declaration gives the record or enum a type names, and
    value_fields its (field, type) pairs."""
    def view_record(self, ty):
        """A record that holds a []T, itself or in a field: it borrows from the parameters it was built from."""
        declaration = self.value_declaration(ty) if isinstance(ty, Ty) else None
        return declaration is not None and declaration.kind == "type" and self.holds_view(ty)
    def holds_view(self, ty):
        return holds_view(ty, self.value_declaration, self.value_fields, self.__dict__.setdefault("_views_held", {}))
    def holds_reference(self, ty):
        """Whether a record reaches a ref T field, through records by value at any depth. Such a record is
        no payload and no type argument, which would be an optional reference by another name."""
        known = self.__dict__.setdefault("_references_held", {})
        if ty not in known:
            found, seen, pending = False, set(), [ty]
            while pending and not found:
                held = pending.pop()
                if not isinstance(held, Ty) or held in seen: continue
                seen.add(held)
                # A container is not entered: it stores no such record (E713).
                if held.name == "ref": found = True
                elif held.elem is None and self.holds_view(held): pending += [part for _, part in self.value_fields(held)]
            known[ty] = found
        return known[ty]
    def reference_notes(self, ty):
        """Trace one reference through by-value fields only when reporting a diagnostic."""
        # Breadth first for the shortest path, in declaration order on ties.
        parents, pending = {ty: None}, [ty]
        for held in pending:
            for field, part in self.value_fields(held):
                if not isinstance(part, Ty): continue
                if part.name == "ref":
                    notes = [(f"Reference field {field.value} declared here", field.token)]
                    while held != ty:
                        held, via = parents[held]
                        notes.append((f"Field {via.value} contains the reference", via.token))
                    return tuple(reversed(notes))
                if part.elem is None and part not in parents and self.holds_view(part):
                    parents[part] = held, field
                    pending.append(part)
        return ()

    def refuse_reference_payload(self, ty, shown, site):
        raise Fault("E172", f"{shown} holds a reference and cannot be a payload", site.token,
                    "Keep the borrowing record in a local or a parameter, or store the value itself in the payload.",
                    notes=self.reference_notes(ty))

    def mut_view_record(self, ty):
        """A record with at least one writable slice field."""
        return self.view_record(ty) and any(held.name == "slice" and field.attrs.get("mutable") for field, held in self.value_fields(ty))
    def readonly_view_record(self, ty):
        """A view-carrying record with only read-only views: a ref to it borrows
        the record for the call, and the views it holds already outlive it."""
        return self.view_record(ty) and not self.mut_view_record(ty)
    def view_enum(self, ty):
        """An enum with a payload that is a read-only view or holds one."""
        declaration = self.value_declaration(ty) if isinstance(ty, Ty) else None
        return declaration is not None and declaration.kind == "enum" and self.holds_view(ty)
    def view_value(self, ty):
        declaration = self.value_declaration(ty) if isinstance(ty, Ty) else None
        return declaration is not None and declaration.kind in {"type", "enum"} and self.holds_view(ty)


def _has_try(e):
    return (e.kind == "prefix" and e.value == "try") or any(_has_try(c) for c in [*e.children,*e.attrs.get("fields",{}).values()])


def _rename(e, hidden, candidate):
    if e.kind == "name" and e.value == hidden: e.value = candidate
    for child in e.children: _rename(child, hidden, candidate)


def _function_spelling(checker):
    """How checker.chains spells a function. The chains belong to the checker, so they
    refer to it weakly: a released checker is freed at once, with the tree it holds."""
    from crank_lang.frontend.closures import display
    owner = weakref.ref(checker)
    def spell(name):
        checker = owner()
        return name if checker is None else display(checker, name)
    return spell


class Checker(ViewTypes):
    def __init__(self, program, *, _analysis_reuse=None, _source_body_reuse=None,
                 _owned_generic_data=False, _lowered=False):
        if _analysis_reuse is not None or _source_body_reuse is not None:
            from crank_lang.incremental.incremental_functions import _Transaction
            if any(value is not None and type(value) is not _Transaction
                   for value in (_analysis_reuse, _source_body_reuse)):
                raise TypeError("Analysis reuse requires the compiler's private transaction")
        self.program = program
        self._named_types = {}  # this checker's bare named types (_named_type)
        # (generic data, {substituted application -> its resolved type}) of this checker (substitute).
        self._substituted = (None, {})
        self._inference_mentions = {}  # immutable parameter type and declared comptime names -> names used
        self._type_answers = (0, {})  # (number of records, {question about a type -> its answer}) (ask_type)
        self._records_synced = (None, None, 0)
        self._enum_tags = None
        self._field_positions = {}
        self.dyn_views = {}
        self.failure_enums = None  # error_handlers.failure_enum
        self.c_library = program.attrs.get("c_library", "module")  # the root file, for the C names of its exports
        # For names that do not depend on the order of modules (ir/stable_names.py).
        self.module_names = program.attrs.get("module_names", ())
        self.made_names = dict(program.attrs.get("made_names", ()))
        self.target_restricted_imports = {}  # import tokens for E209
        self.target_files = None  # the loader's (target_files.py)
        self.native_only = False  # crank check for the native target
        self.source_folder, self.source_collections = None, ()  # the loader's: trap reports of a release library start there
        # Only the strict owned loader and lowerer may supply reuse hooks.
        self._analysis_reuse = _analysis_reuse
        self._source_body_reuse = _source_body_reuse
        self._owned_generic_data = _owned_generic_data
        self._share_source_tokens = False
        # The program came out of lowering, so a checker already rewrote the forms of its source.
        self._lowered = _lowered
        self.functions, self.records, self.contexts = {}, {}, {}
        self.native_providers = {}
        # Set to check, test or run a program: only main and its tests are entered, so an
        # export that no C or Wasm caller could use stays internal instead of an error.
        self.program_only = False
        # Lowering carries the root file's test blocks into the program. Only check and
        # test want them; build and run set this False so a program does not carry them.
        self.include_tests = True
        # Whether to leave the functions of core: modules that the program does not reach, which are then in unreached.
        self.reached_only, self.unreached = False, {}
        self.backend_entries = frozenset()  # exports of the core: modules that a backend compiles in and calls itself
        self.diagnostics = []
        self.warnings = []
        self.scopes = [{}]
        self.slice_orders = []
        self.slice_copies = 0
        self.caps = []
        self.ret = VOID
        self.generics = set()
        # Float widths (32, 64) some print call can reach, so a backend that
        # compiles core/format_float in knows before lowering that it must.
        self.printed_float_widths = set()
        self.integer_params = set()
        self.assumptions = []
        self.loop = 0
        # Labels of the enclosing loops, innermost last; None for an unlabelled loop.
        self.loop_labels = []
        self.unsafe_depth = 0
        # Operations that need lexical unsafe, counted for W370 (unused unsafe).
        self.unsafe_operations = 0
        self.warnings = []
        # Bindings that hold a c.slice_from view, by Binding identity (E371). It keeps them
        # alive: the id of a freed one can become that of a variable in a later function.
        self.raw_slice_bindings = {}
        self.raw_offsets = {}  # Checker-only addresses before ptr.offset lowers to arithmetic.
        self.pointer_operand = 0
        # True while a callback's C signature is checked (c_interop).
        self.c_boundary = False
        self.previous_statement = None
        self.current = None
        # Functions with a call that names an allocator, for ir/allocator_lowering.py.
        self.allocating = set()
        # The same set of the source checker, for a recheck that skips the bodies it already read.
        self.source_allocating = None
        # Functions whose whole body this checker accepted, and those the source checker did
        # and lowering left as they were: their recheck would find and write the same again.
        # In a rewritten body a call became another expression, which a second check reads as what it is now.
        self.checked_bodies, self.settled_bodies, self.rewritten = set(), frozenset(), False
        self.format_chain = None  # the last call of format.write, until its statement is checked (format_calls.splice)
        self.bound_allocator = None  # the allocator_of call that the binding being checked holds
        self.instances = set()
        # Names catch |e| bound in the current function, for E314 after the
        # handler; held catch results whose operand did not check.
        self.handler_names = set()
        self.failed_catches = set()
        self.failed_statements = 0
        self.active_iteration = {}
        self.frozen_iteration = frozenset()
        self._disjoint_iteration_names = set()
        # Editor tooling may set an object with definition(token, name, ty),
        # reference(token, name, site, ty), initializer(token, name, field, ty)
        # annotation(token, name, declarations) and
        # return_annotation(token, name, declarations), and is told of the declarations
        # before generic types are applied and when the bodies start; the compiler never does.
        self.index_sink = None
        # Distinct type declarations by name (distinct_types.index); empty
        # unless the program declares one, so the hooks below cost one test.
        self.distinct = {}
        # For check_generic_numbers: function -> comptime type -> (node, operator) of its arithmetic,
        # and function -> (callee, its comptime arguments, call). Filled only beside distinct types.
        self.generic_numbers, self.generic_calls = {}, {}
        self.inferred_calls = []
        # Functions without a body here: their own module was checked, and its
        # interface says what follows from the body (incremental/module_store.py).
        self.imported = {}
    def fail(self, code, message, node, hint=""): raise Fault(code, message, node.token, hint)
    def in_fallible_test(self):
        """Whether the code being checked belongs to a test that uses try."""
        from crank_lang.frontend.error_handlers import TEST_RESULT
        return self.ret is TEST_RESULT
    def error_enum(self, ty, node):
        """The declaration behind the E of an error union E!T; None for the body of a test."""
        from crank_lang.frontend.error_handlers import TEST_RESULT
        if ty == TEST_RESULT: return None
        declaration = self.records.get(ty.size.name)
        if declaration is None or not declaration.attrs.get("error_enum"):
            from crank_lang.frontend.error_handlers import declare_hint
            shown = self.type_name(ty.size)
            self.fail("E313", f"{shown} is not an error enum", node, declare_hint(shown, declaration))
        return declaration
    def index_declaration(self, name, binding, site):
        """Report a binding's declaring node to the index sink.

        Call sites store the binding themselves and call this only behind
        `if self.index_sink is not None`, so a compile without a sink pays one
        attribute test per binding and no call.
        """
        binding.site = site
        self.index_sink.definition(site.token, name, binding.ty)
        self.index_sink.annotation(site.token, name, self.nominal_declarations(binding.ty))
    def index_shared_names(self, alternatives, scope):
        """The further patterns of an arm name the bindings that its first pattern declares."""
        from crank_lang.frontend.shared_arms import bound_names
        for named in alternatives:
            for name, (ty, node) in bound_names(named).items(): self.index_sink.reference(node.token, name, scope[name].site, ty)
    def unknown_arm(self, arm, arm_type, ty, variants):
        """E190 for a match arm that names no variant of the matched enum, with the import when that is what is missing."""
        from pathlib import Path
        declaration = self.nominal_declaration(ty, arm)
        owner = self.type_display(ty).split("(")[0]
        spelled = self.type_display(arm_type)
        if arm.value in variants and arm_type.name not in self.records and arm_type.name not in self.data.templates and spelled == owner:
            module = Path(declaration.token.file).stem if declaration.token.file else "module"
            core_path = core_module_path(declaration.token)
            place = f'import "core:{core_path}"' if core_path else f"import {module}.crk, which declares it,"
            self.fail("E190", f"Enum {spelled} is not in scope; the matched value has type {self.type_display(ty)}", arm,
                      f"Write {place} and name the variant {module}.{spelled}.{arm.value}.")
        self.fail("E190", f"Unknown variant {spelled}.{arm.value} for {self.type_display(ty)}", arm)
    def nominal_declarations(self, ty):
        """The record and enum declarations a type names, including inside elements and arguments."""
        found, pending = [], [ty]
        while pending:
            t = pending.pop()
            if t is None: continue
            declaration = self.records.get(t.name)
            if declaration is not None and declaration.kind in {"type", "enum"}: found.append(declaration)
            if t.elem is not None: pending.append(t.elem)
            pending.extend(t.args)
        return found
    def value_declaration(self, ty):
        return self.data.templates.get(ty.name) if ty.args else self.records.get(ty.name)
    def exclusive_record(self, ty):
        decl = self.value_declaration(ty)
        return bool(decl and decl.attrs.get("exclusive_fields"))
    def value_fields(self, ty):
        if ty.args: return self.data.applied_fields(ty)
        return [(field, field.attrs["type"]) for field in self.records[ty.name].children]
    def view_source(self, n):
        """The binding a stored view borrows from: s, s[a..b] or s[a..] where s
        is a slice parameter, a slice local or an array local. origins.py pins
        a local source while the record is live."""
        if n.kind == "slice": return self.view_source(n.children[0])
        if n.kind != "name" or n.value == "context": return None
        binding = self.lookup(n.value, n)
        if binding.borrowed_alias or binding.ty.name not in {"slice", "array"}: return None
        return n.value
    def mut_field(self, field):
        """mut before a field type that is no view: it was read and ignored, and the spelling is kept free."""
        held = self.type_display(field.attrs["type"])
        self.fail("E172", f"A record cannot hold mut {held}", field,
                  f"Only a view may be writable, as in {field.value}: mut []T or {field.value}: mut dyn Trait. "
                  + (f"A reference field only reads: write {field.value}: {held}." if field.attrs["type"].name == "ref"
                     else f"Write {field.value}: {held} to store the value itself."))
    def reference_field(self, field, value):
        """A reference field is filled with ref and a place: the literal shows what it borrows."""
        place = value.children[0] if value.kind == "prefix" and value.value == "ref" else None
        if place is not None and self.field_path(place)[0].kind == "name": return
        if value.kind in {"name", "member", "index"} and self.root(value) is not None:
            shown = _place_text(value)
            hint = (f"Write {field.value}: ref {shown}." if "..." not in shown
                    else f"Write ref before the place supplied for {field.value}.")
        else:
            hint = f"Bind the value to a local first, as in let kept = ..., then write {field.value}: ref kept."
        self.fail("E714", f"Reference field {field.value} must borrow a named place with ref", value, hint)
    def view_result(self, ty):
        """Fallible views borrow the storage of their success value."""
        return fallible_view(ty) or isinstance(ty, Ty) and ty.name == "error" and self.view_value(ty.elem)
    def returns_mut_view_record(self, ty):
        return self.mut_view_record(ty.elem if isinstance(ty, Ty) and ty.name == "error" else ty)
    def view_sources(self, n):
        """Parameters a view-carrying record value borrows from."""
        if n.kind == "record": return frozenset(n.attrs.get("view_sources", ()))
        if n.kind == "call":
            # A returned view-carrying value, or a variant, borrows from its arguments
            # and from what they borrow. A number lends nothing, and a read-only
            # view never comes from a mut argument (origins.returned_parameter).
            readonly = not self.returns_mut_view_record(n.attrs.get("resolved"))
            # A reference field of the result may point at a number that a ref parameter took.
            made = n.attrs.get("resolved")
            pointed = made is not None and self.holds_reference(made.elem if made.name == "error" else made)
            callee = self.functions.get(n.children[0].value) if n.children[0].kind == "name" and "indirect" not in n.attrs else None
            params = callee.attrs["params"] if callee is not None and len(callee.attrs["params"]) == len(n.children) - 1 else ()
            def lends(at, a):
                # A comptime type argument such as i64 names a type, not storage.
                if "comptime_type" in a.attrs or readonly and a.kind == "prefix" and a.value == "mut": return False
                ty = a.attrs.get("resolved")
                if ty is None: return True
                if not pointed and (ty.name in NUMBERS or ty == BOOL): return False
                # A parameter by value takes a copy, and nothing in plain data shows other storage.
                return not (params and not params[at].attrs.get("readonly") and not params[at].attrs["mutable"]
                            and params[at].attrs["type"].name != "ref" and self.plain_data(ty))
            return frozenset().union(*(self.shared_roots(a) for at, a in enumerate(n.children[1:]) if lends(at, a)))
        if n.kind == "name":
            binding = self.lookup(n.value, n)
            return frozenset({n.value}) if binding.view_sources is None else binding.view_sources
        if n.kind in {"enum_take", "member"} or n.kind == "prefix" and n.value in {"try", "move"}: return self.view_sources(n.children[0])
        if n.kind == "binary" and n.value == "catch": return self.view_sources(n.children[0]) | self.view_sources(n.children[1])
        return frozenset()
    def lookup(self, name, node):
        for scope in reversed(self.scopes):
            binding = scope.get(name)
            if binding is not None: return binding
        name = self.function_display(name)  # an imported module hides the functions of the entry under such a name
        if name in self.handler_names:
            self.fail("E314", f"{name!r} is bound only inside its catch handler", node, "Use the error in the handler, or copy what the rest needs into a variable there.")
        names = [k for s in self.scopes for k in s if not k.startswith("@")]
        import difflib  # only a failed lookup needs suggestions
        suggestion = difflib.get_close_matches(name, names, n=1)
        self.fail("E101", f"Unknown name {name!r}", node, f"Did you mean {suggestion[0]!r}?" if suggestion else "Declare the name before using it.")
    def resolve_data_type(self, ty, node):
        ty = self.data.resolve(ty, node, {}, self.generics)
        self.sync_records(ty)
        return ty
    def sync_records(self, ty=None):
        """Give records the concrete generic instances, as records.update(data.concrete) would.

        Generic data only gains instances, at the end of its table, so only the ones made
        since the last copy are new, and they are added in the order they were made. The
        mark names this table of records and this table of instances: a checker copied with
        another of either copies all of them. So does one whose record of ty is missing or
        is not the instance's own.
        """
        records, concrete = self.records, self.data.concrete
        known_records, known_concrete, count = self._records_synced
        made = len(concrete) - count
        if known_records is records and known_concrete is concrete and made >= 0:
            if made:
                added = list(islice(reversed(concrete), made))
                while added:
                    name = added.pop()
                    records[name] = concrete[name]
                self._records_synced = (records, concrete, len(concrete))
            if ty is None: return
            held = concrete.get(ty.name)
            if held is None or records.get(ty.name) is held: return
        records.update(concrete)
        self._records_synced = (records, concrete, len(concrete))
    def ask_type(self, question, ty, *detail):
        """question(ty, *detail) walks every field below ty, so its answer is kept until a type is added.

        A type parameter means another type in each function: there, nothing is kept."""
        if self.generics: return question(self, ty, *detail)
        count, answers = self._type_answers
        if count != len(self.records):
            answers = {}
            self._type_answers = (len(self.records), answers)
        key = (question, ty, *detail)
        answer = answers.get(key, _MISSING)
        if answer is _MISSING:
            answers[key] = answer = question(self, ty, *detail)
        return answer
    def accessor(self):
        """The module whose code is checked."""
        return self.current.attrs.get("module_id", 0) if self.current is not None else 0
    def same_module(self, declaration):
        """Private fields are visible only inside their declaring module (default 0)."""
        return declaration.attrs.get("module_id", 0) == self.accessor()
    def display(self, declaration):
        name = declaration.attrs.get("display_name", declaration.value)
        return re.sub(r"\bm\d+__", "", name)
    def capability_type(self, ty, *, payloads=False):
        """True if ty holds a core.host token (SPEC.md "Host capability tokens").

        With payloads, one in an enum payload counts too. The traversal is iterative, so type depth never consumes host stack.
        """
        while ty.name in {"ref", "slice", "buffer", "array", "error"} and ty.elem is not None:
            ty = ty.elem
        if ty.name not in self.records: return False
        return self.ask_type(Checker._find_capability, ty, payloads)

    def _find_capability(self, ty, payloads):
        pending, seen = [ty], set()
        while pending:
            ty = pending.pop()
            while ty.name in {"ref", "slice", "buffer", "array", "error"} and ty.elem is not None:
                ty = ty.elem
            declaration = self.records.get(ty.name)
            if (declaration is None or ty.name in seen or declaration.kind != "type" and not declaration.attrs.get("intrinsic")
                    and not (payloads and declaration.kind == "enum")): continue
            if declaration.attrs.get("capability") and any(f.attrs.get("private") for f in declaration.children):
                return True
            seen.add(ty.name)
            pending.extend(f.attrs["type"] for f in declaration.children)
        return False
    def io_context(self):
        """The context IO: two private Stream fields, which only core.host fills and reads.

        A program that does not load core.host cannot bind it, so there it has no fields.
        """
        token = made_token(self.program)
        stream = next((d for d in self.program.children
                       if d.kind == "type" and d.attrs.get("capability") and self.display(d) == "Stream"), None)
        fields = [Node("field", token, name, attrs={"type": Ty(stream.value), "mutable": False, "private": True})
                  for name in ("input", "output")] if stream else []
        return Node("context", token, "IO", fields, {"intrinsic": True, "module_id": stream.attrs.get("module_id", 0) if stream else 0})
    def in_capability_module(self):
        return self.current is not None and bool(self.current.attrs.get("capability_module"))
    def check_private_construction(self, declaration, node):
        if declaration.attrs.get("capability") and not self.in_capability_module() \
                and self.capability_type(Ty(declaration.value)):
            self.fail("E141", f"{self.display(declaration)} is a host capability and cannot be constructed outside core.host", node,
                      "Capabilities descend from the Host argument of main.")
        if declaration.kind == "context" and declaration.attrs.get("intrinsic") and not self.in_capability_module():
            self.fail("E141", "IO is bound only from a Host: IO = stdio(host)", node,
                      "Take using IO, or declare fn main(host: Host) and bind with IO = stdio(host), or with context_of of two streams.")
        if declaration.kind == "type" and any(f.attrs.get("private") for f in declaration.children) \
                and not self.same_module(declaration):
            self.fail(self.private_code(declaration), f"{self.display(declaration)} has private fields and cannot be constructed here", node,
                      "Construct it through the declaring module's functions.")
    @staticmethod
    def private_code(declaration):
        """A base:atomic cell's value is reachable only through its operations (E764)."""
        return "E764" if declaration.attrs.get("base_atomic") else "E206"
    def reject_cell_copy(self, source, ty):
        """A copy of a cell would be a non-atomic read of it (E761); move or construct one instead."""
        if ty.name in _SCALAR_NAMES or source.kind not in {"name", "field", "member", "index", "deref"}: return
        hidden = self.exposes_private(ty, atomic_only=True, copying=True)
        if hidden is not None:
            self.fail("E761", f"{self.display(hidden)} cannot be copied", source,
                      "Move it with move, or borrow it as a call argument.")
    def check_atomic_orders(self, fn, params, args):
        """Orderings are compile-time Order members valid for the operation (E762, E763)."""
        operation = _ATOMIC_OPERATION_NAME.search(fn.value)
        for p, arg in zip(params, args):
            if not _ATOMIC_ORDER_TYPE.search(p.attrs["type"].name) or arg.kind == "variant": continue  # variant: already checked
            member = arg.children[0] if arg.kind == "call" and len(arg.children) == 1 else None
            if member is None or member.kind != "member" or member.children[0].kind != "name":
                self.fail("E762", "An ordering must be written as a constant MemoryOrder member, such as MemoryOrder.sequentially_consistent()", arg)
            order = member.value
            if order not in ATOMIC_ORDERS: continue  # the enum check reports an unknown member
            if order not in ATOMIC_SAFE_ORDERS:
                if not self.unsafe_depth:
                    self.fail("E763", f"MemoryOrder.{order} requires unsafe; safe code uses MemoryOrder.relaxed() or MemoryOrder.sequentially_consistent()", arg)
                self.unsafe_operations += 1
            invalid = {"load": {"release", "acquire_release"}, "store": {"acquire", "acquire_release"}}.get(operation and operation.group(1), set())
            if operation and operation.group(1) == "compare_exchange" and p.value == "failure": invalid = {"release", "acquire_release"}
            if order in invalid:
                self.fail("E763", f"MemoryOrder.{order} is not valid for {operation.group(1)}", arg)
    def _scalar_equality(self, left, right):
        """Neither operand can carry a view, private field or Equal implementation."""
        return (left.name in _PLAIN_SCALARS and right.name in _PLAIN_SCALARS
                and left.elem is None and right.elem is None and left.size is None and right.size is None
                and not left.args and not right.args and left.name not in self.records and right.name not in self.records)

    def user_equality(self, ty, site):
        """The Equal impl function == calls on a record or enum, or None for built-in equality."""
        while ty.name == "ref": ty = ty.elem
        declaration = self.records.get(ty.name) if ty.elem is None and not ty.args else None
        # Instances of generic data (Option(i32)) keep structural == until from fields covers generics.
        if ty.name in self.data.applications or ty.name.startswith("@"): return None
        if declaration is None or declaration.attrs.get("error_enum") or declaration.attrs.get("variant_record"): return None
        from crank_lang.frontend.traits import match_impl, own_trait_hint, source_name
        for fn in getattr(self, "trait_methods", {}).get("equal", []):
            if fn.attrs.get("base_equal") and match_impl(self, fn, ty) is not None:
                # A derived equal() is the built-in structural ==: keep it, operands need no place.
                # That does not hold when a part has an equal() of its own, which only the function calls.
                if fn.attrs.get("from_fields") and (fn is self.current or not self.has_written_equality(ty)): return None
                return fn.value
        if self.current is not None and self.current.attrs.get("base_equal"): return None
        shown = source_name(ty.name)
        borrowed = self.holds_reference(ty)
        hint = own_trait_hint(self, "Equal", "base:equal", ty, site, "== uses") or (
            f"Write impl Equal for {shown} by hand and compare what its references refer to." if borrowed
            else f"Add impl Equal for {shown} from fields, or write the impl by hand.")
        raise Fault("E223", f"{shown} does not implement Equal, so == cannot compare it", site.token, hint,
                    notes=self.reference_notes(ty) if borrowed else ())

    def has_written_equality(self, ty):
        """Whether == on a part of this record or enum calls an equal() that the program wrote."""
        from crank_lang.frontend.traits import match_impl
        written = [fn for fn in getattr(self, "trait_methods", {}).get("equal", []) if not fn.attrs.get("from_fields")
                   and fn.attrs.get("base_equal")]
        seen, pending = set(), [ty]
        while written and pending:
            whole = self.records.get(pending.pop().name)
            for part in whole.children if whole is not None else ():
                inner = part.attrs.get("type")
                # The rest compares structurally, as in user_equality.
                if inner is None or inner in seen or inner.elem is not None or inner.args or inner.name in self.data.applications: continue
                seen.add(inner)
                if inner.name in self.records and any(match_impl(self, fn, inner) is not None for fn in written): return True
                pending.append(inner)
        return False

    def reject_reference_comparison(self, ty, site):
        """Built-in equality compares fields, and a reference field has no identity to compare."""
        if self.holds_reference(ty):
            raise Fault("E172", f"{self.type_display(ty)} holds a reference, which has no built-in equality", site.token,
                        "Compare the values it refers to, or write impl Equal by hand.", notes=self.reference_notes(ty))
    def exposes_private(self, ty, *, comparison=False, atomic_only=False, copying=False):
        """Find hidden fields for comparison, printing, or atomic storage checks."""
        if ty.elem is None and ty.name in _PLAIN_SCALARS: return None
        return self.ask_type(Checker._find_private, ty, self.accessor(), comparison, atomic_only, copying)
    def _find_private(self, ty, accessor, comparison, atomic_only, copying):
        seen, pending = set(), [ty]
        while pending:
            t = pending.pop()
            if t is None or t in seen: continue
            seen.add(t)
            # Copying a descriptor does not copy any of its elements.
            if copying and (t.name in {"slice", "buffer", "ref"} or t.size == "id"): continue
            if t.elem is not None: pending.append(t.elem)
            if not copying: pending.extend(t.args)
            declaration = self.records.get(t.name) if t.name in self.records else (
                self.nominal_declaration(t) if t.args and t.name in self.data.templates else None)
            if declaration is None: continue
            # Vector equality compares public lane values. Its private storage
            # field still cannot be projected or exposed by formatting.
            if comparison and "simd_shape" in declaration.attrs: continue
            # An opaque wrapper cannot hide an atomic cell from the no-copy rule.
            if (not atomic_only or declaration.attrs.get("base_atomic")) and any(
                    f.attrs.get("private") for f in declaration.children) and declaration.attrs.get("module_id", 0) != accessor:
                return declaration
            pending.extend(f.attrs["type"] for f in declaration.children)
        return None
    def record_field(self, declaration, name):
        """Use declaration validation's positions, but always read the live field."""
        children = declaration.children
        entry = self._field_positions.get(declaration.value)
        if entry is not None and entry[0] is children:
            positions = entry[1]
            at = positions.get(name)
            if at is not None and len(positions) == len(children):
                field = children[at]
                if field.value == name: return field
        # Symbolic declarations have their own fields. An edited declaration or
        # one with duplicates also needs the first match in its current order.
        for field in children:
            if field.value == name: return field
        return None
    @staticmethod
    def _unit_variants(declaration):
        """One pass over an enum made solely of distinct unit variants.

        Imports bring error enums along even when only a builtin needs them.
        Leave mixed and duplicate declarations to the ordinary diagnostic path,
        including its ordering of payload errors before duplicate names.
        """
        tags = {}
        for tag, variant in enumerate(declaration.children, 1):
            if (variant.attrs["type"] != VOID or variant.attrs.get("dyn_trait")
                    or variant.value in tags):
                return None
            tags[variant.value] = tag
        return tags

    def constructor_variant(self, declaration, name):
        """A constructor selects the first matching variant, even after E104."""
        children = declaration.children
        # Includes have been expanded before checking bodies. Symbolic applications
        # supply fresh declarations and never share tags with a concrete instance.
        if self._enum_tags is not None and self.records.get(declaration.value) is declaration:
            entry = self._enum_tags.get(declaration.value)
            if entry is None or entry[0] is not children:
                tags = {variant.value: tag for tag, variant in enumerate(children, 1)}
                if len(tags) != len(children): tags.clear()  # duplicate variants need the first match
                self._enum_tags[declaration.value] = children, tags
            else:
                tags = entry[1]
            # Read the live node and payload. Fall back on duplicates or edits
            # that changed a tag, including a reorder within the same list.
            tag = tags.get(name)
            if len(tags) == len(children) and tag and children[tag - 1].value == name:
                return tag, children[tag - 1]
        return next(((tag, v) for tag, v in enumerate(children, 1) if v.value == name), None)
    def nominal_declaration(self, ty, node=None):
        if ty.name in RAW_POINTER_TYPES or ty.name == "CFn":
            return None  # one machine word with no declaration behind it
        if ty.args and ty.name in self.data.templates:
            declaration = self.data.symbolic_declaration(ty, node or self.current, self.generics)
            self.sync_records()
            return declaration
        if ty.name in self.generics:
            return None
        return self.records.get(ty.name)
    def atomic_cell_value(self, place):
        """The value of a base:atomic cell, written inside base:atomic: the one storage a ref may change."""
        if place.kind != "member" or place.value != "value": return False
        ty = place.children[0].attrs.get("resolved")
        while ty is not None and ty.name == "ref" and ty.elem is not None: ty = ty.elem
        if ty is None: return False
        declaration = self.records.get(ty.name) if ty.name in self.records else (
            self.nominal_declaration(ty) if ty.args and ty.name in self.data.templates else None)
        return declaration is not None and bool(declaration.attrs.get("base_atomic")) and self.same_module(declaration)
    def holds_atomic_cell(self, ty):
        """True when ty is a base:atomic cell or storage containing one."""
        try:
            return self.exposes_private(ty, atomic_only=True) is not None
        except Fault:
            return False
    def reject_atomic_pointee(self, pointee, node, operation=None):
        """A raw pointer never addresses a cell: its accesses would bypass base:atomic (E765)."""
        if pointee is not None and not plain_pointee(pointee) and self.holds_atomic_cell(pointee):
            source = f"ptr.{operation}" if operation else "A raw pointer"
            self.fail("E765", f"{source} cannot address an atomic cell or storage containing one", node,
                      "Borrow the cell (ref or mut) and use base:atomic operations on it.")
    def admitted_pointee(self, ty, node):
        pointee = ty.args[0] if len(ty.args) == 1 else None
        self.reject_atomic_pointee(pointee, node)
        record = self.records.get(pointee.name) if pointee is not None else None
        if record is not None and record.attrs.get("c_layout") and not pointee.args:
            pass
        elif pointee == Ty("@c.Char"): pass
        elif pointee is None or not plain_pointee(pointee):
            self.fail("E370", f"{ty.name} cannot address {pointee if pointee is not None else 'this type'}", node,
                      "A raw pointer addresses Opaque or plain data: integers, floats, bool, fixed arrays of plain data, or another pointer.")
    def function_value_part(self, ty, *, scalar_only=False, nested=False):
        if ty.name in FUNCTION_VALUE_SCALARS and ty.elem is None:
            return True
        if scalar_only:
            return False
        # Generated dispatch slots return independent trees through the result
        # ABI. Visit repeated field types once, even in a very wide tree.
        pending, seen = [ty], set()
        while pending:
            part = pending.pop()
            if part in seen:
                continue
            seen.add(part)
            if part.elem is not None or part.args or part.name in self.generics:
                return False
            record = self.records.get(part.name)
            # Generated slots return specialized records through a typed
            # result address. IR rechecking retains their type arguments
            # on the declaration but no longer has the application index.
            if part.name.startswith("@") or part.name in self.data.applications:
                if not (nested and record and record.attrs.get("type_arguments")):
                    return False
            if (not record or record.kind != "type" or not record.children
                    or any(record.attrs.get(key) for key in
                           ("distinct", "variant_record", "c_layout", "capability", "intrinsic", "base_atomic"))):
                return False
            for field in record.children:
                if field.attrs.get("private"):
                    return False
                child = field.attrs["type"]
                if child not in _FUNCTION_FIELD_TYPES:
                    if not nested:
                        return False
                    pending.append(child)
        return self.plain_value(ty)
    def valid_type(self, ty, node, allow_slice=False, allow_fallible_view=False):
        # A scalar name can also carry a token, pointee or generic arguments.
        if (ty.name in _SCALAR_NAMES and ty.elem is None and ty.size is None
                and not ty.args and ty.name not in self.records):
            return
        if ty.name == "error" and ty.size: self.error_enum(ty, node)
        slot_loan = (is_function_type(ty) and ty.args[:1] == (Ty(ENV_POINTER),) and dyn_loan_result(ty.elem)
                     and not any(dyn_slice_argument(arg) for arg in ty.args))
        if mentions_ref(ty) and not slot_loan:
            if not allow_slice or not borrowed_type(ty):
                self.fail("E172", "Borrowed results cannot be nested or stored in value types", node)
            target = ty.elem if ty.name == 'ref' else ty.elem.elem
            if mentions_ref(target) or target.name in {'slice', 'error'}:
                self.fail("E172", "A borrowed result requires a storable pointee type", node)
            self.valid_type(target, node)
            if self.buffer_element_kind(target, site=node) is None:
                self.fail("E172", "A borrowed result requires a storable pointee type", node)
            return
        if (ty.name not in ALLOCATOR_TYPES and mentions_arena(ty)
                and not (ty.name == "error" and ty.elem == Ty("Arena") and node.kind == "fn")):
            self.fail("E172", "Arena cannot be embedded in another value type", node)
        if ty.name == "fn" and ty.size == "own":
            # Parameters may be views like any parameter; the result may not borrow.
            for part in ty.args:
                self.valid_type(part, node, allow_slice=True)
            if ty.elem != VOID:
                self.valid_type(ty.elem, node)
            return
        if is_function_type(ty):
            result = ty.elem
            generated = bool(ty.args and ty.args[0].name == ENV_POINTER)
            if generated:
                # Generated slots flatten their arguments but return records by
                # value like ordinary functions, retaining typed error boundaries.
                # Source function values cannot name the erased environment type.
                while result.name == "error":
                    result = result.elem
            if (any(not (generated and dyn_slice_argument(p))
                    and not self.function_value_part(p, scalar_only=generated) for p in ty.args)
                    or not (slot_loan or result == VOID or self.function_value_part(result, nested=generated))):
                self.fail("E711", f"Function type {ty} requires scalars or plain scalar-field records", node,
                          "Pass numbers, bool, or a copyable record with public fields of those types.")
            # A record takes one address in the Wasm ABI, including a leading
            # address for a record result. Keep the runner's 1000 parameter limit.
            record_result = result.name in self.records
            if (len(ty.args) + record_result > 1000
                    and (record_result or any(p.name in self.records for p in ty.args))):
                self.fail("E711", "Function type with records exceeds 1000 ABI parameters", node)
            return
        if ty.name == "@simd.Vector":
            if ty.elem.name not in self.generics and ty.elem not in self.data.valid_vector_elements():
                self.fail("E385", f"Unsupported SIMD element {ty.elem}", node)
            if not affine.as_affine(ty.size).symbols <= self.integer_params:
                self.fail("E385", "Vector lane count must be a comptime usize", node)
            return
        if ty.name == "CFn":
            from crank_lang.frontend.c_interop import valid_c_function_type, c_layout_records, contains_vector
            if contains_vector(ty, self.records):
                self.fail("E389", "A SIMD vector cannot occur in a C function type", node)
            if not valid_c_function_type(ty, c_layout_records(self.records)):
                self.fail("E215", f"CFn({', '.join(map(str, ty.args))}) is not a C function type", node,
                          "CFn(fn(A..) -> R) takes C scalars, pointers, CFn and extern C types.")
            return
        declaration = self.records.get(ty.name) if not ty.args else None
        if declaration is not None and declaration.attrs.get("c_opaque"):
            self.fail("E213", f"Opaque handle {ty.name} has no size; hold it behind Ptr or MutPtr", node)
        if ty.args:
            if ty.name in RAW_POINTER_TYPES:
                self.admitted_pointee(ty, node)
                return
            self.resolve_data_type(ty, node)
            self.data.refuse_stored_view(self.data.templates.get(ty.name), self.data.applied_fields(ty), node)
            return
        if ty.name in {"buffer", "slice", "array", "error"} and ty.elem is None:
            self.fail("E102", f"Unknown type {ty.name}", node)
        view_result = allow_fallible_view and self.view_result(ty)
        if ty.name in {"buffer", "slice", "array", "error"} and not view_result and self.view_value(ty.elem):
            self.fail("E713", f"View-carrying {'enum' if self.view_enum(ty.elem) else 'record'} {ty.elem} cannot be stored or returned", node, "Keep it in a local or pass it as a parameter.")
        if ty.name == "buffer":
            if self.data.depends(ty.elem, self.generics):
                self.valid_type(ty.elem, node)
            if self.buffer_element_kind(ty.elem, node=node) is None:
                self.fail("E122", f"Unsupported Buffer element {ty.elem}", node)
        elif ty.name == "slice":
            if not allow_slice: self.fail("E120", "Views cannot be embedded in records, arrays, or error unions", node, "Use []T for read-only local views, parameters, and inferred-origin returns.")
            self.valid_type(ty.elem, node)
            if self.owns_value(ty.elem) and self.buffer_element_kind(ty.elem, site=node) is None:
                self.fail('E122', 'Views of owning elements require storable pointees', node)
        elif ty.name in {"array", "error"}:
            if ty.name == "array":
                size = affine.as_affine(ty.size)
                if not size.symbols <= self.integer_params: self.fail("E180", "Array lengths may only reference integer comptime parameters", node)
                if not size.terms: affine.concrete(size,node.token,affine.MAX_ARRAY)
                self.refuse_stored_token(ty.elem, node)
            # E![]T and E!Record with views are admitted only as a function result or an
            # immutable local, with the origins of the success value.
            self.valid_type(ty.elem, node, allow_slice=view_result)
        elif ty.name not in TYPES and ty.name not in self.records and ty.name not in self.generics:
            match = INT_WIDE_RECORD_NAME.fullmatch(ty.name)
            if match is not None:
                self.wide_record(match[1], Ty(match[2]))
                return
            if ty.name.startswith("@c."):
                self.fail("E213", f"{ty.name} is not a type of a value here", node,
                          "c.Char and c.Opaque stand behind a pointer; c.LongLong is a parameter or result of an import. Use u8 or i64.")
            if "." in ty.name:
                owner, associated = ty.name.split(".", 1)
                self.fail("E392", f"{owner} has no associated type {associated}", node,
                          f"Bound {owner} by a trait that declares type {associated}.")
            self.fail("E102", f"Unknown type {ty}", node)
    def wide_record(self, kind, element):
        """Inject int.Carry(T) or int.Wide(T) the first time it is used, so other programs are unchanged."""
        name = f"int.{kind}({element})"
        if name not in self.records:
            token = made_token(self.program)
            fields = [Node("field", token, field, attrs={"type": Ty(ty) if ty else element, "mutable": False, "private": False})
                      for field, ty in INT_WIDE_RECORDS[kind]]
            self.records[name] = Node("type", token, name, fields, {"display_name": name, "module_id": 0})
        return Ty(name)

    STORAGE_LEVELS = 64

    def refuse_stored_token(self, element, node):
        """E144 for an element type that holds a host token, in a record field or an enum payload too."""
        if self.capability_type(element, payloads=True):
            self.fail("E144", "Host capabilities cannot be stored in element storage", node,
                      "Keep capabilities in locals, parameters and record fields.")

    def buffer_element_kind(self, element, node=None, site=None):
        """Classify a storable element: copy, owning, dependent (Type parameter) or None.

        Storable types are finite compositions of scalars, bool, str, concrete fixed arrays,
        ordinary records, enums and Buffer(storable). Height counts child edges: scalars
        and empty records are 0, records/enums add one over their deepest field or payload,
        arrays and Buffer add one over their element. An element above STORAGE_LEVELS is E183.
        Views, errors, contexts, ByteBuilder and recursive nominal types are not storable.
        The traversal is iterative, so graph depth never consumes host stack.
        """
        if (element is not None and element.name in _SCALAR_NAMES and element.elem is None
                and element.size is None and not element.args and element.name not in self.records):
            return "copy"
        if node is not None: self.refuse_stored_token(element, node)
        info = self._storable(element, node)
        if info is None:
            return None
        if info[1] > self.STORAGE_LEVELS:
            where = node or site
            if where is None:
                return None
            reported = self.__dict__.setdefault("_overflow_reported", set())
            reach = self.__dict__.setdefault("_overflow_reach", set())
            # One primary per connected over-limit component, whichever end is checked first.
            if element in reach or self._reaches(element, reported):
                self._close(element, reach)
                return info[0]
            reported.add(element)
            self._close(element, reach)
            self.fail("E183", f"Storage type nests more than {self.STORAGE_LEVELS} levels", where)
        return info[0]

    def _children(self, ty, declaration=None):
        """Child types of a storage node, or None when the node is not a storable shape."""
        if ty.name in {"array", "buffer"}:
            return [ty.elem]
        if declaration is None: declaration = self.nominal_declaration(ty)
        if declaration is None or declaration.kind not in {"type", "enum"}:
            return None
        return [field.attrs["type"] for field in declaration.children if field.attrs["type"] != VOID]

    def _walk(self, root, skip=frozenset()):
        """Iteratively yield every distinct type reachable from root, not entering skip."""
        seen, pending = set(), [root]
        while pending:
            ty = pending.pop()
            if ty is None or ty in seen or ty in skip or ty.name in NUMBERS or ty == BOOL or ty.name in self.generics:
                continue
            seen.add(ty)
            yield ty
            pending.extend(self._children(ty) or ())

    def _reaches(self, ty, targets):
        return any(t in targets for t in self._walk(ty))

    def _close(self, ty, into):
        # Everything already in `into` has its own closure there, so it is not re-entered.
        into.update(list(self._walk(ty, skip=into)))

    def _storable(self, root, node):
        """Exact (kind, height) of root, or None. Iterative post-order DP; cached when complete."""
        memo = self.__dict__.setdefault("_storable_memo", {})
        binders = tuple(sorted(self.generics)) if self.generics else ()
        known = memo.get((root, binders))
        if known is not None: return known
        return self._storage_graph(root, node, memo, binders)

    def _storage_graph(self, root, node, memo, binders):
        def enter(ty):
            """Return ('done', info) or ('push', frame)."""
            if ty is None:
                return "done", None
            if is_function_type(ty) or ty.name in RAW_POINTER_TYPES or ty.name == "CFn" or ty.name == ENV_POINTER or (ty.name == "fn" and ty.size == "own"):
                # Pointers and C function pointers are one copyable machine word; own fn exists only
                # in the escaping-closure probe pass, which types the program; ownership is checked after its rewrite.
                return "done", ("copy", 0)
            if ty.args and ty.name not in self.data.templates:
                if node is not None:
                    self.fail("E130", f"{ty.name} is not a generic record or enum", node)
                return "done", None
            if ty.name in NUMBERS or ty == BOOL or ty == STRING:
                return "done", ("copy", 0)  # the bytes of a str are static (SPEC.md): a copy needs no origin
            if ty.name in self.generics or ty.name == "@simd.Vector":
                return "done", ("dependent", 0)
            if ty is not root:
                known = memo.get((ty, binders))
                if known is not None: return "done", known
            if ty in gray:
                return "done", None  # recursive storage
            if ty.name == "array":
                if not (type(ty.size) is int and 0 <= ty.size <= affine.MAX_ARRAY
                        or isinstance(ty.size, affine.Affine) and self.data.depends(ty, self.generics)):
                    return "done", None
                declaration = None
            elif ty.name == "buffer":
                declaration = None
            else:
                declaration = self.nominal_declaration(ty, node)
                if declaration is None or declaration.kind not in {"type", "enum"}:
                    return "done", None
            # Keep the resolved declaration through post-order processing.
            # Resolving it again for its fields and ownership would repeat
            # generic application and record synchronization.
            children = self._children(ty, declaration)
            gray.add(ty)
            return "push", [ty, declaration, children, 0, []]
        gray = set()
        frames, result = [], None
        status, value = enter(root)
        if status == "done":
            return value
        frames.append(value)
        while frames:
            frame = frames[-1]
            ty, declaration, children, index, infos = frame
            failed = bool(infos) and infos[-1] is None
            if not failed and index < len(children):
                frame[3] += 1
                status, value = enter(children[index])
                if status == "done":
                    infos.append(value)
                else:
                    frames.append(value)
                continue
            frames.pop()
            gray.discard(ty)
            if failed:
                info = None
            elif ty.name == "array":
                info = (infos[0][0], infos[0][1] + 1)
            elif ty.name == "buffer":
                info = ("dependent" if infos[0][0] == "dependent" else "owning", infos[0][1] + 1)
            else:
                kinds = [kind for kind, _ in infos]
                # Bulk buffer operations copy elements without invoking atomic loads.
                if declaration.attrs.get("drop") or (declaration.attrs.get("base_atomic") and any(
                        field.attrs.get("private") for field in declaration.children)):
                    kinds.append("owning")
                info = ("owning" if "owning" in kinds else "dependent" if "dependent" in kinds else "copy",
                        max((height + 1 for _, height in infos), default=0))
            if info is not None:
                memo[(ty, binders)] = info
            if frames: frames[-1][4].append(info)
            else: result = info
        return result

    def contains_owning_buffer(self, ty, *, include_byte_builder=False):
        if ty.elem is None and ty.name in _PLAIN_SCALARS: return False
        return self.ask_type(Checker._find_owning_buffer, ty, include_byte_builder)
    def _find_owning_buffer(self, ty, include_byte_builder, seen=None):
        if include_byte_builder and ty == BYTE_BUILDER:
            return True
        if ty.name in {"buffer", "slice"}:
            return self.buffer_element_kind(ty.elem) == "owning"
        if ty.elem:
            return self._find_owning_buffer(ty.elem, include_byte_builder, seen)
        declaration = self.nominal_declaration(ty)
        if declaration is None:
            return False
        if seen is None:
            seen = set()
        if ty in seen:
            return False
        seen.add(ty)
        return any(self._find_owning_buffer(field.attrs["type"], include_byte_builder, seen)
                   for field in declaration.children)

    def require_viewable(self, ty, node):
        # Views borrow their pointees, including owners; they never own/copy them.
        if ty.name in {'array', 'buffer', 'slice'} and self.owns_value(ty.elem) and self.buffer_element_kind(ty.elem, site=node) is None:
            self.fail('E122', 'A view requires storable elements', node)

    def type_name(self, ty):
        return re.sub(r"\bm\d+__", "", str(ty))
    def numeric_distinct(self, name):
        """A distinct type that erases to a number is zero-initialised like one (C6)."""
        from crank_lang.frontend.distinct_types import base_type
        while name in self.distinct: name = base_type(self.distinct[name]).name
        return name in NUMBERS
    def reject_distinct_operand(self, ty, node, operation):
        """A distinct type inherits no operator, indexing, iteration or match (E404)."""
        if ty.name in self.distinct:
            self.fail("E404", f"{operation} does not apply to distinct type {self.type_name(ty)}", node,
                      "Unwrap the value in its declaring module, or give the type a function for it.")
    def reject_token(self, ty, node):
        if is_token(ty): self.fail(*TOKEN_NUMBERS[ty.size], node)
    def number_operand(self, ty, node, operation):
        """Refuse an operator or a builtin for numbers on a value that only its own operations may make."""
        self.reject_token(ty, node)
        if ty.name.startswith("@data_") or ty.name == "@simd.Vector":
            from crank_lang.frontend.simd import shape_of
            if shape_of(self, ty):
                self.fail("E387", f"{operation} is unavailable for SIMD vectors", node)
        if self.distinct:
            self.reject_distinct_operand(ty, node, operation)
            if ty.name in self.generics: self.generic_numbers.setdefault(self.current.value, {}).setdefault(ty.name, (node, operation))
    def compatible(self, want, got):
        if want is got or want == got: return True
        if want.name == "slice" and got.name in {"array", "slice", "buffer"}:
            # Borrowing cannot insert success tags or change element stride.
            return self.compatible(want.elem, got.elem) and self.compatible(got.elem, want.elem)
        if want.name == got.name == "array": return affine.as_affine(want.size) == affine.as_affine(got.size) and self.compatible(want.elem, got.elem)
        if want.name == "error": return self.compatible(want.elem, got)
        return False
    def collect_float_widths(self, ty, widths, visiting=frozenset()):
        """Add the float widths printing ty reaches; generic parameters add none."""
        if ty.name in {"f32", "f64"}:
            widths.add(int(ty.name[1:]))
            return
        if ty.name in {"array", "slice", "buffer"}:
            self.collect_float_widths(ty.elem, widths, visiting)
            return
        if ty.name in _PRINTABLE_SCALARS or ty.name in self.generics or ty in visiting: return
        declaration = self.nominal_declaration(ty)
        if declaration is None: return
        for field in declaration.children:
            if field.attrs.get("type") not in (None, VOID):
                self.collect_float_widths(field.attrs["type"], widths, visiting | {ty})
    def printable(self, ty, visiting=frozenset()):
        """All possible payloads must have a printer, not just the current variant."""
        if is_id(ty): return False  # An Id prints only through id_index.
        if ty.name in _PRINTABLE_SCALARS or ty.name in self.generics: return True
        if ty.name in {"array", "slice", "buffer"}:
            return (ty.name not in {"buffer", "slice"} or not self.contains_owning_buffer(ty)) and self.printable(ty.elem, visiting)
        declaration = self.nominal_declaration(ty)
        if declaration is None or ty in visiting: return False
        visiting = visiting | {ty}
        return all((declaration.kind == "enum" and field.attrs["type"] == VOID)
                   or self.printable(field.attrs["type"], visiting)
                   for field in declaration.children)
    def typed_constant(self, n, want):
        """Type arithmetic on integer literals by its context, else None. A literal alone is left to expect_type."""
        if n.kind not in {"binary", "prefix"} or want is None: return None
        return self.constant_as(n, want)
    def arithmetic_operand(self, node, other, scale):
        """Check arithmetic on literals beside a typed operand. A span's scale counts in i64."""
        ty = other.elem if other.name == "ref" else other
        return self.typed_constant(node, _TIME_COUNT if scale and ty == TIME_DURATION else ty)
    def constant_as(self, n, want):
        """Give a literal, or arithmetic on literals, the integer type want and check its range, else None."""
        if want.name not in INTEGER_RANGES or is_token(want) or want.elem is not None or want.size is not None or not literal_arithmetic(n, want): return None
        self.constant_value(n, want)
        return want
    def constant_value(self, n, ty):
        """The exact value of literal arithmetic whose every step is done in ty; E382 for a step that would trap."""
        low, high = INTEGER_RANGES[ty.name]
        n.attrs["resolved"] = ty
        if n.kind == "literal":
            if not low <= n.value <= high: self.fail("E103", f"Literal {n.value} is outside the range of {ty}", n)
            return n.value
        if n.kind == "prefix":
            operand = n.children[0]
            if n.value == "~":
                self.constant_value(operand, ty)
                return self.complement(n, ty)
            # A minus and its literal are one number: the lowest value of a type has no positive counterpart.
            if operand.kind == "literal":
                operand.attrs["resolved"], exact = ty, -operand.value
                if not low <= exact <= high: self.fail("E103", f"Literal {exact} is outside the range of {ty}", n)
                return exact
            exact = -self.constant_value(operand, ty)
        else:
            a, b = (self.constant_value(child, ty) for child in n.children)
            if n.value in {"<<", ">>"} and not 0 <= b < INTEGER_TYPES[ty.name].bits:
                self.fail("E382", f"A shift of {ty} by {b} always traps", n, f"The count must be in 0..{INTEGER_TYPES[ty.name].bits - 1}."
                          + (" A literal that meets no other type is an i32; write 1 as u64 for a wider one." if ty == INT else ""))
            if n.value in {"/", "%"} and b == 0: self.fail("E382", f"{n.value} by zero always traps", n)
            exact = combine_constants(n.value, a, b)
        if not low <= exact <= high:
            wrapping = {"+": "add", "-": "sub", "*": "mul", "<<": "shift_left"}.get(n.value if n.kind == "binary" else None)
            self.fail("E382", f"Constant {n.value} overflows {ty} and always traps", n,
                      f"The exact result {exact} is outside {low}..{high}; "
                      + (f"use int.wrapping_{wrapping} for modular arithmetic." if wrapping else "use a wider type."))
        return exact
    def complement(self, n, ty):
        """Rewrite ~x to x ^ m, where m has every bit set, or to the number that it is; no later pass knows ~."""
        operand = n.children[0]
        low, high = INTEGER_RANGES[ty.name]
        mask = high if low == 0 else -1
        value = constant_integer(operand)
        if value is not None and value ^ mask >= 0:
            n.kind, n.value, n.children = "literal", value ^ mask, []
            n.attrs["constant_type"] = ty
            return n.value
        bits = Node("literal", n.token, abs(mask), attrs={"resolved": ty, "constant_type": ty})
        if mask < 0: bits = Node("prefix", n.token, "-", [bits], {"resolved": ty})
        n.kind, n.value, n.children = "binary", "^", [operand, bits]
        return None if value is None else value ^ mask
    def check_as(self, want, node):
        """Check an expression that has to be a want."""
        self.expect_type(want, self.typed_constant(node, want) or self.expr(node), node)
    def literal_view(self, node):
        """Rewrite a string literal to view("..."), where a []u8 is expected."""
        node.children = [Node("name", node.token, "view"), Node("literal", node.token, node.value)]
        node.kind, node.value = "call", None
        return self.expr(node)
    def read_operand(self, node):
        """The type of an operand that ==, assert_equal or clone only reads.

        An array, Buffer or slice behind a ref or inside an owning element is read
        in place, as view(place): neither the descriptor nor an owner is copied."""
        ty = self.expr(node, readonly_slice=True)
        attrs = node.attrs
        if ty.name not in _VIEWED_NAMES or not ("borrowed_projection" in attrs or "owning_element_projection" in attrs):
            return ty
        fault = self.projection_fault(node, ty)
        if fault is None: return ty
        if self.buffer_element_kind(ty.elem, site=node) not in {"copy", "dependent"}: self.fail("E122", fault, node)
        return self.view_place(node)
    def view_place(self, node):
        """Rewrite a place to view(place)."""
        place = Node(node.kind, node.token, node.value, node.children, node.attrs)
        node.kind, node.value, node.attrs = "call", None, {}
        node.children = [Node("name", node.token, "view"), place]
        return self.expr(node)
    def match_text(self, a, at, b, bt):
        """The types of two compared operands, where a string literal beside bytes stands for its bytes."""
        def holds_bytes(ty): return ty.name in _VIEWED_NAMES and ty.elem == _BYTE_VIEW.elem
        if _string_literal(a) and at == STRING and holds_bytes(bt): at = self.literal_view(a)
        elif _string_literal(b) and bt == STRING and holds_bytes(at): bt = self.literal_view(b)
        return at, bt
    def expect_data(self, want, node):
        """Supply a known type to a call or open constructor before checking it."""
        if want is None: return
        if node.kind == "call": node.attrs["expected_result"] = want
        elif (node.kind == "prefix" and node.value == "try" or node.kind == "binary" and node.value == "catch") and node.children[0].kind == "call":
            # try and catch yield the success value of their operand, so that is what the place expects of the call.
            node.children[0].attrs["expected_success"] = want.elem if want.name == "error" else want
        if not self.data.has_open: return
        if want.name == "error": want = want.elem
        if "open_data" in node.attrs and not self.data.close_constructor(node, want):
            owner = node if node.kind == "record" else node.children[0].children[0]
            self.fail("E103", f"Expected {self.type_display(want)}, found {self.data.source_name(self.data.templates[owner.value])}", node)
    def refuse_open(self, node):
        """E130 for a constructor of generic data that nothing gave its type arguments."""
        owner = node if node.kind == "record" else node.children[0].children[0]
        name = self.data.source_name(self.data.templates[owner.value])
        self.fail("E130", f"Nothing here determines the type arguments of {name}", node,
                  f"Write them out, as in {name}(i32), or annotate the let, parameter or field that receives the value.")
    def expect_type(self, want, got, node):
        if want.name in RAW_POINTER_TYPES or want.name == "CFn":
            from crank_lang.frontend.c_interop import nullability_violation, pointer_converts
            if nullability_violation(want, got):
                self.fail("E218", f"{got} may be null where {want} is required", node,
                          "Test it at this line: try c.non_null(p).")
            if pointer_converts(want, got): return
            if want.name == "CFn" and got != want:
                self.fail("E215", f"Callback signature {got} does not match {want}", node)
        if got.name == 'ref' and want.name in _SCALAR_NAMES:
            got = self.read_through(node, got)
        # Unsuffixed numeric literals are context-typed; other conversions are explicit.
        if want.name == "slice":
            self.require_viewable(got, node)
            if _string_literal(node) and got == STRING and want == _BYTE_VIEW:
                self.literal_view(node)
                return
        if want.name == "error" and got.name != "error":
            if got == want.size and got != want.elem:
                self.fail("E103", f"Expected {want.elem}, found {got}", node, "Write fail in place of return to leave with an error.")
            return self.expect_type(want.elem, got, node)
        if node.kind == "prefix" and node.value == "-" and node.children[0].kind == "literal" and type(node.children[0].value) in _NUMERIC_LITERAL_TYPES and want.name in NUMBERS and want.size is None and "constant_type" not in node.children[0].attrs:
            literal = Node("literal", node.token, -node.children[0].value)
            self.expect_type(want, got, literal)
            node.attrs["resolved"] = want
            node.children[0].attrs["resolved"] = want
            return
        if node.kind == "literal" and type(node.value) in _NUMERIC_LITERAL_TYPES and want.name in NUMBERS and want.size is None and "constant_type" not in node.attrs:
            if want.name.startswith("f") or type(node.value) is int:
                if not want.name.startswith("f"):
                    low, high = INTEGER_RANGES[want.name]
                    if not low <= node.value <= high:
                        self.fail("E103", f"Literal {node.value} is outside the range of {want}", node)
                node.attrs["resolved"] = want
                return
        if not self.compatible(want, got):
            if self.distinct:
                from crank_lang.frontend.distinct_types import conversion_hint
                distinct_hint = conversion_hint(self, want, got)
                if distinct_hint is not None:
                    self.fail("E400", f"Expected {self.type_name(want)}, found {self.type_name(got)}", node, distinct_hint)
            from crank_lang.frontend.error_handlers import error_value_hint
            hint = ("Use try or catch to handle this error union." if got.name == "error"
                    else text if (text := error_value_hint(self, want, got, node)) is not None
                    else "Pass a token from task.cancel_token or task.never_cancelled." if want == TASK_CANCEL
                    else "Pass task.sequential() or task.parallel(host)." if want == TASK_EXECUTOR
                    else f"Write view({node.value if node.kind == 'name' else '...'}) to read the bytes of a str." if got == STRING and want.name in _VIEWED_NAMES and want.elem == _BYTE_VIEW.elem
                    else "" if want.name in _VIEWED_NAMES or got.name in _VIEWED_NAMES
                    else self.limit_hint(want, got, node) if "named_limit" in node.attrs
                    else self.copy_hint(want, got) if "ref" in {want.name, got.name}
                    else "Use an explicit 'as' conversion if appropriate.")
            if node.kind == "name" and want.name in INTEGER_RANGES and want.elem is None:
                start = next((scope[node.value].literal_start for scope in reversed(self.scopes) if node.value in scope), None)
                if start is not None:
                    hint = f"Two literals count in usize. Write {start} as {want} in the range of {node.value} to count in {want}."
            nominal = lambda ty: ty.size if ty in {TASK_CANCEL, TASK_EXECUTOR, TIME_CLOCK, TIME_INSTANT, TIME_DURATION} else ty
            expected, found = self.distinct_names(nominal(want), nominal(got))
            self.fail("E103", f"Expected {expected}, found {found}", node, hint)
    def limit_hint(self, want, got, node):
        """What to write for int.max_value(got) where a want is expected."""
        call = node.attrs["named_limit"]
        if want.name in LANGUAGE_INTEGERS: return f"Write {call}({want}) for the limit of {want}, or {call}({got}) as {want} for that of {got}."
        return f"Write {call}({got}) as {want}." if want.name in NUMBERS else ""
    def refuse_try_catch(self, operand):
        """E151 for the operand of a catch whose error a try has handled."""
        if operand.kind == "prefix" and operand.value == "try":
            self.fail("E151", "try hands on the error of this call, so catch has none to handle", operand,
                      "Write f(...) catch ... without try, or try f(...) without catch.")
    def copy_hint(self, want, got):
        """How to copy an enum, record or array out of a borrow. No cast does it, and other mismatches with a borrow have no help."""
        if got != Ty("ref", want) or not self.plain_value(want): return ""
        return "Declare fn copied(comptime T: Type, from: ref T) -> T { return from } and write copied(...) around this value."
    def distinct_names(self, *types):
        """The types as a message shows them; with the module of each name where they would read the same."""
        shown = [self.type_name(ty) for ty in types]
        if len(set(shown)) == len(shown): return shown
        from pathlib import Path
        def with_module(match):
            declaration = self.records.get(match[0])
            return f"{Path(declaration.token.file).stem}.{match[1]}" if declaration is not None else match[1]
        return [re.sub(r"\bm\d+__(\w+)", with_module, str(ty)) for ty in types]
    def check(self):
        found = self.check_program()
        if not found: found.extend(self.refused_joins)  # in a body that is not checked, such as an unused generic one
        if found or self.warnings:
            data = getattr(self, "data", None)
            if data is None:  # a fault of the task forms or of an included error enum, before any type has an instance
                from crank_lang.frontend.generic_data import GenericData
                data = GenericData(Node("program", self.program.token))
            for diagnostic in [*found, *self.warnings]: data.spell(diagnostic)
        return found
    def check_program(self):
        if _ESCAPING_PARSED[0] and not getattr(self, "escaping_done", False) and not getattr(self, "escaping_probe", False):
            from crank_lang.frontend import closures_escaping
            if closures_escaping.uses_escaping(self.program):
                self.escaping_done = True
                found = closures_escaping.check_two_pass(self)
                # The state, chains included, came from a checker that is gone now.
                if "chains" in self.__dict__: self.chains.spell = _function_spelling(self)
                return found
        from crank_lang.frontend.generic_data import GenericData
        from crank_lang.frontend.instance_chains import InstanceChains
        try:
            if _TASK_FORMS_PARSED[0]:
                from crank_lang.frontend.task_forms import rewrite
                self.refused_joins = rewrite(self.program, lowered=self._lowered)
            if _ERROR_INCLUDE_PARSED[0]:
                from crank_lang.frontend.error_handlers import expand_includes
                expand_includes(self.program, weakref.proxy(self))  # its recursive helper keeps what it is given
            # The source check pointed each call of error_message and error_name at a declared text
            # function. Only the body of an imported function was not looked at.
            if _ERROR_TEXT_PARSED[0] and (not self._lowered or self.imported):
                from crank_lang.frontend.error_handlers import add_text_functions
                add_text_functions(self.program)
            if self.index_sink is not None: self.index_sink.declared(self.program)
            if "reserved_declarations" in self.program.attrs or any(n.value in RESERVED_DECLARATIONS for n in self.program.children):
                from crank_lang.frontend.reserved_names import set_aside
                self.diagnostics.extend(set_aside(self.program, RESERVED_DECLARATIONS))
            self.data = GenericData(self.program)
            self.program, data_arguments = self.data.run(RESERVED_DECLARATIONS, _owned=self._owned_generic_data,
                                                         _share_source_tokens=self._share_source_tokens)
            self.chains = InstanceChains(self.data, _function_spelling(self))
        except Fault as error:
            self.diagnostics.append(error.diagnostic)
            return self.diagnostics
        except RecursionError:
            self.diagnostics.append(Diagnostic("E183", "Generic data specialization exceeds the nesting limit", self.program.token))
            return self.diagnostics
        self.records["IO"] = self.contexts["IO"] = self.io_context()
        names = set()
        for n in self.program.children:
            if n.kind in {"fn", "foreign_allocator", "type", "context", "enum"}:
                if n.value in names:
                    self.diagnostics.append(Diagnostic("E104", f"Duplicate declaration {n.value}", n.token)); continue
                names.add(n.value)
                if n.kind == "foreign_allocator":
                    try: validate_native_provider_declaration(n)
                    except Fault as error: self.diagnostics.append(error.diagnostic)
                    self.native_providers[n.value] = n
                elif n.kind == "fn": self.functions[n.value] = n
                else:
                    self.records[n.value] = n
                    if n.kind == "context": self.contexts[n.value] = n
        if any(n.attrs.get("distinct") for n in self.records.values()):
            from crank_lang.frontend import distinct_types
            distinct_types.index(self)
        from crank_lang.frontend.traits import index
        index(self)
        if (any(fn.attrs.get("dyn_params") for fn in self.functions.values())
                or any(r.attrs.get("dyn_fields") for r in self.records.values())
                or any(r.attrs.get("dyn_fields") for r in self.data.templates.values())):
            from crank_lang.frontend.dyn_views import declare
            try: declare(self)
            except Fault as error:
                self.diagnostics.append(error.diagnostic)
                return self.diagnostics
        for fn in self.functions.values():
            tag = fn.attrs.get("trait_impl")
            dispatcher = self.trait_dispatch.get((tag[0], tag[1])) if tag else None
            if dispatcher is not None and bool(dispatcher.attrs.get("mut_return")) != bool(fn.attrs.get("mut_return")):
                self.diagnostics.append(Diagnostic("E397", f"{tag[1]} must {'' if dispatcher.attrs.get('mut_return') else 'not '}return mut as its trait declares", fn.token, ""))
        for fn in self.functions.values():
            if fn.attrs.get("mut_return") and fn.children and not fn.attrs.get("mut_result"):
                # -> mut T is a reference its caller writes through, as E!mut T is.
                fn.attrs.update({"return": Ty("ref", fn.attrs["return"]), "mut_result": True})
            if fn.attrs.get("mut_result") and sum(1 for p in fn.attrs["params"] if p.attrs.get("mutable")) != 1:
                self.diagnostics.append(Diagnostic("E393", f"{fn.value} returns mut and needs exactly one mut parameter to borrow from", fn.token, ""))
        from crank_lang.frontend.c_interop import validate_vector_boundaries
        try: validate_vector_boundaries(self)
        except Fault as error:
            self.diagnostics.append(error.diagnostic)
            return self.diagnostics
        foreign_symbols = {}
        from crank_lang.frontend.c_interop import resolve_long_long
        for fn in self.functions.values():
            if not fn.attrs.get("foreign"):
                continue
            resolve_long_long(fn)
            signature = (tuple((p.attrs["type"], p.attrs.get("c_type"), bool(p.attrs.get("mutable")),
                                bool(p.attrs.get("readonly")))
                               for p in fn.attrs["params"]), fn.attrs["return"], fn.attrs.get("c_type"))
            symbol = fn.attrs.get("c_symbol", fn.value)
            previous = foreign_symbols.get(symbol)
            if previous is not None and previous[0] != signature:
                first = previous[1].token
                self.diagnostics.append(Diagnostic(
                    "E210", f"Conflicting C signature for {symbol}", fn.token,
                    f"First declaration is at {first.file}:{first.line}."))
            else:
                foreign_symbols[symbol] = (signature, fn)
        if foreign_symbols:
            from crank_lang.frontend.c_interop import validate_import_records
            self.diagnostics.extend(validate_import_records([fn for _, fn in foreign_symbols.values()], self.records))
        c_exports = {}
        for fn in self.functions.values():
            symbol = fn.attrs.get("c_export")
            if symbol is None: continue
            first = c_exports.setdefault(symbol, fn) if symbol not in foreign_symbols else foreign_symbols[symbol][1]
            if first is not fn:
                self.diagnostics.append(Diagnostic("E210", f"C symbol {symbol} is declared twice", fn.token,
                                                   f"First declaration is at {first.token.file}:{first.token.line}."))
        if c_exports:
            from crank_lang.frontend.c_interop import validate_header_names
            try: self.diagnostics.extend(validate_header_names(list(c_exports.values()), foreign_symbols, self.records, self.c_library))
            except Fault as error: self.diagnostics.append(error.diagnostic)
        for ty, node in data_arguments:
            try: self.valid_type(ty, node, allow_slice=True)
            except Fault as error: self.diagnostics.append(error.diagnostic)
        from crank_lang.frontend.c_interop import c_layout_records, validate_c_layout
        c_records = c_layout_records(self.records)
        self.diagnostics.extend(self.data.invalid_cells.values())
        reported_cells = len(self.data.invalid_cells)
        policies = []
        unit_enums = {}
        for n in self.records.values():
            if "key_policy_type" in n.attrs: policies.append(n)
            if n.attrs.get("c_layout"):
                try:
                    for f in n.children:
                        if f.attrs.get("mutable"): self.mut_field(f)
                    validate_c_layout(n, c_records)
                except Fault as e:
                    if not any(d.token is e.diagnostic.token for d in self.diagnostics): self.diagnostics.append(e.diagnostic)
                continue
            if n.kind == "enum" and not n.children:
                self.diagnostics.append(Diagnostic("E190", "An enum must declare at least one variant",n.token))
            elif n.kind == "enum" and VOID.name not in self.records:
                tags = self._unit_variants(n)
                if tags is not None:
                    # No value edges or views. Seed both graph walks and the
                    # body lookup table while the expanded variants are live.
                    unit_enums[n.value] = n.children, tags
                    self.__dict__.setdefault("_views_held", {})[Ty(n.value)] = False
                    continue
            if n.attrs.get("error_enum") and any(f.attrs["type"] != VOID for f in n.children):
                from crank_lang.frontend.error_data import check_declaration
                check_declaration(self, n)
            positions = {}
            for f in n.children:
                try:
                    if f.value in positions: self.fail("E104", f"Duplicate field {f.value}", f)
                    positions[f.value] = len(positions)
                    if n.kind == "enum" and f.attrs["type"] == VOID: continue
                    # Stored views (docs/reference/stored-views.md): a record field or a payload may be a view.
                    view_field = (n.kind in {"type", "enum"} and f.attrs["type"].name == "slice" and f.attrs["type"].elem is not None
                                  and not self.owns_value(f.attrs["type"].elem))
                    if n.kind == "type" and f.attrs["mutable"] and f.attrs["type"].name != "slice": self.mut_field(f)
                    if f.attrs["type"].name == "ref":
                        # References in records (docs/reference/stored-views.md, "Reference fields").
                        if n.kind != "type":
                            self.fail("E172", f"Only a record can hold a reference, not {'an enum payload' if n.kind == 'enum' else 'a context'}", f,
                                      "Keep the reference in a parameter or a local, or store the value itself.")
                        view_field = True
                    elif n.kind == "enum" and self.holds_reference(f.attrs["type"]):
                        self.refuse_reference_payload(f.attrs["type"], self.type_display(f.attrs["type"]), f)
                    self.valid_type(f.attrs["type"], f, allow_slice=view_field)
                    if self.index_sink is not None and n.kind == "type":
                        self.index_sink.annotation(f.token, f.value, self.nominal_declarations(f.attrs["type"]))
                    # A value holds read-only views at any depth. Origins follow bindings, which a
                    # context is not, and a copied mut view would be a second writer.
                    if self.mut_view_record(f.attrs["type"]) or n.kind == "context" and self.view_value(f.attrs["type"]):
                        inner = self.records[f.attrs["type"].name].attrs.get("display_name", f.attrs["type"])
                        self.fail("E713", f"View-carrying {'enum' if self.view_enum(f.attrs['type']) else 'record'} {inner} cannot be stored in another value type", f)
                    if f.attrs["type"].name in ALLOCATOR_TYPES and not (n.kind == "type" and f.attrs["type"] == Ty("Arena")):
                        self.fail("E172", "Arena cannot be stored in a record, enum or context", f)
                    if f.attrs["type"].name in {"void","Type"}: self.fail("E103", "Fields must have runtime value types", f)
                except Fault as e:
                    # A field of a generic type from another file went wrong for these arguments:
                    # the mistake is where the type was applied, not in that file.
                    site = self.data.sites.get(n.value)
                    found = e.diagnostic
                    if site is not None and site.token.file != found.token.file:
                        found = Diagnostic(found.code, f"{found.message} (field {f.value} of {n.attrs.get('display_name', n.value)})",
                                           site.token, found.hint)
                    self.diagnostics.append(found)
            if n.kind != "enum" and positions and len(positions) == len(n.children):
                self._field_positions[n.value] = n.children, positions
        visited, visiting = set(unit_enums), set()
        def record_children(name):
            for f in self.records[name].children:
                t = f.attrs["type"]
                # An Id is a fixed-size index, so it does not embed its element type.
                while t.elem is not None and not is_id(t): t = t.elem
                if t.name in self.records and not is_id(t): yield t.name
        def enter_record(name):
            if name in visiting:
                self.fail("E121", f"Recursive value type {name} has infinite size", self.records[name])
            if name in visited: return None
            visiting.add(name)
            return [name, record_children(name)]
        def visit_record(root):
            # Explicit stack: declaration chains can be far deeper than the host stack.
            frame = enter_record(root)
            stack = [frame] if frame else []
            while stack:
                name, children = stack[-1]
                for child in children:
                    frame = enter_record(child)
                    if frame:
                        stack.append(frame)
                        break
                else:
                    stack.pop(); visiting.remove(name); visited.add(name)
        for name in self.records:
            try: visit_record(name)
            except Fault as e: self.diagnostics.append(e.diagnostic); visiting.clear()
        for name, n in self.records.items():
            if name not in visited or not self.view_enum(Ty(name)): continue
            owned = next((v for v in n.children if self.owns_value(v.attrs["type"])), None)
            if owned is not None:
                self.diagnostics.append(Diagnostic("E713", f"An enum with a view payload cannot also own storage in {owned.value}", owned.token,
                                                   "Use one enum for views and another for owned values."))
        if policies:
            from crank_lang.frontend.key_policies import validate_declarations
            validate_declarations(self, policies)
        check_exported_pointers(self)
        if self.trait_dispatch:
            from crank_lang.frontend.traits import mark_instance_checked
            mark_instance_checked(self)
        from crank_lang.frontend import closures
        closures.collect_templates(self)
        self.constants = {n.attrs["constant"].key: n for n in self.functions.values() if "constant" in n.attrs}
        if self.index_sink is not None: self.index_sink.bodies()
        self._enum_tags = unit_enums
        for n in self.bodies():
            if n.kind in {"fn", "test"} and n.value not in self.imported:
                self.handler_names = set(); self.failed_catches = set()
                self.scopes = [{}]; self.caps = []; self.loop = 0; self.loop_labels = []; self.unsafe_depth = 0
                self.previous_statement = None
                self.active_iteration = {}; self.frozen_iteration = frozenset()
                self._disjoint_iteration_names = set()
                self.rewritten = False
                self.current = n
                self.ret = n.attrs.get("return", VOID)
                if n.kind == "test":
                    from crank_lang.frontend.error_handlers import TEST_RESULT, uses_try
                    if uses_try(n): self.ret = TEST_RESULT
                if self.ret.name == "error" and not self.in_fallible_test():
                    try: self.error_enum(self.ret, n)
                    except Fault as e: self.diagnostics.append(e.diagnostic); continue
                params = n.attrs.get("params", [])
                self.generics, integer_params = set(), set()
                non_type_comptime = False
                for p in params:
                    if not p.attrs["comptime"]: continue
                    if p.attrs["type"] == _TYPE_TYPE:
                        self.generics.add(p.value)
                    else:
                        non_type_comptime = True
                        if p.attrs["type"] == _USIZE: integer_params.add(p.value)
                if n.attrs.get("bounds") and self.trait_dispatch:
                    # T.Item of a bounded parameter is opaque here and fixed per instance.
                    from crank_lang.frontend.traits import associated_types
                    self.generics |= set(associated_types(self, n))
                    if n.attrs.get("trait_default"): self.generics.update(n.attrs.get("trait_types", ()))
                self.integer_params = integer_params
                self.assumptions = []
                try:
                    if n.attrs.get("foreign"):
                        if n.attrs.get("callback"):
                            from crank_lang.frontend.c_interop import validate_callback
                            validate_callback(n, c_records)
                        for typed in (*params, n):
                            ty = typed.attrs["type" if typed is not n else "return"]
                            if self.exposes_private(ty, atomic_only=True) is not None:
                                self.fail("E768", "An atomic cell cannot cross the C ABI", typed)
                        validate_foreign_declaration(n, c_records)
                        if not n.attrs.get("callback"): continue
                    self.c_boundary = bool(n.attrs.get("callback"))
                    if n.attrs.get("c_export"):
                        from crank_lang.frontend.c_interop import validate_c_export
                        validate_c_export(n, c_records)
                    if n.attrs.get("trait_dispatch") and not n.attrs.get("trait_default"): continue
                    if constraints := n.attrs.get("constraints"):
                        self.assumptions = affine.constraints(constraints, self.integer_params)
                        for condition in self.assumptions:
                            if not condition.terms and condition.constant < 0: self.fail("E182", "Unsatisfied compile-time constraint", n)
                    seen_runtime = False
                    for p in params:
                        if p.attrs["comptime"]:
                            if seen_runtime: self.fail("E180", "Place comptime parameters before runtime parameters", p)
                            if p.attrs["mutable"]: self.fail("E180", "Compile-time parameters are immutable", p)
                        else: seen_runtime = True
                        if p.value in self.scopes[0]: self.fail("E104", f"Duplicate parameter {p.value}", p)
                        if p.attrs.get("readonly") and is_function_type(p.attrs["type"]):
                            if non_type_comptime:
                                self.fail("E233", "Functions with comptime usize parameters cannot take ref fn parameters yet", p,
                                          "Take the length as a runtime parameter.")
                            # A ref fn is specialised to direct calls, so the signature
                            # restrictions of thin function values (E711) do not apply.
                            for part in (*p.attrs["type"].args, p.attrs["type"].elem):
                                if part != VOID: self.valid_type(part, p, True)
                        else: self.valid_type(p.attrs["type"], p, True)
                        if p.attrs['type'].name == 'slice' and p.attrs['mutable'] and self.owning_element(p.attrs['type'].elem):
                            self.fail('E172', 'Views of owning elements are read-only', p, self.owning_view_help(n, p))
                        if borrowed_type(p.attrs["type"]) and p.attrs["mutable"]:
                            self.fail("E172", "Borrowed descriptors are immutable", p)
                        if p.attrs["type"].name in ALLOCATOR_TYPES and not p.attrs["mutable"]:
                            self.fail("E172", "Arena parameters must be mutable borrows", p)
                        if p.attrs["type"].name=="void" or (p.attrs["type"].name=="Type" and not p.attrs["comptime"]): self.fail("E103", "Parameters must have runtime value types or be comptime Type", p)
                        if p.attrs["comptime"] and p.attrs["type"] not in (_TYPE_TYPE, _USIZE):
                            self.fail("E130", "Compile-time parameters must be Type or usize", p)
                        if p.attrs.get("readonly") and (p.attrs["comptime"] or p.attrs["mutable"] or (self.buffer_element_kind(p.attrs["type"], site=p) is None
                                and not self.readonly_view_record(p.attrs["type"]) and not self.view_enum(p.attrs["type"]))):
                            self.fail("E172", "ref parameters require a storable read-only value type", p)
                        declared = self.scopes[0][p.value] = Binding(p.attrs["type"], p.attrs["mutable"],
                            bool(p.attrs.get("readonly") and self.owns_value(p.attrs["type"])), origin="parameter")
                        if self.index_sink is not None: self.index_declaration(p.value, declared, p)
                    if "constant" in n.attrs:
                        from crank_lang.frontend.constant_values import check_type
                        check_type(self, self.ret, n)
                    else: self.valid_type(self.ret, n, allow_slice=True, allow_fallible_view=True)
                    if self.index_sink is not None and n.kind == "fn":
                        self.index_sink.return_annotation(n.token, n.value, self.nominal_declarations(self.ret))
                    if self.returns_mut_view_record(self.ret):
                        # Calls must lend disjoint slices. The origin checker pins only those the result borrows.
                        mutable = [p for p in params if p.attrs["mutable"]]
                        if not mutable or any(p.attrs["type"].name != "slice" for p in mutable):
                            self.fail("E713", f"Returning {self.ret} with a mut view field requires at least one mut parameter, and every mut parameter must be a slice", n,
                                      "Borrow the writable fields from mut []T parameters.")
                    if self.ret.name in ALLOCATOR_TYPES:
                        self.fail("E172", "Arena cannot be returned", n)
                    self.c_boundary = False
                    cap = n.attrs.get("using")
                    if cap:
                        if cap not in self.contexts: self.fail("E140", f"Unknown context {cap}", n)
                        self.caps.append(cap)
                    reused = n.value in self.settled_bodies
                    if not reused and self._source_body_reuse is not None:
                        reused = self._source_body_reuse.skip_source_body_check(n, self)
                    if not reused and self._analysis_reuse is not None and not closures.must_check(self, n):
                        reused = self._analysis_reuse.skip_body_check(n, self)
                    if reused and (self.source_allocating is None or n.value in self.source_allocating):
                        self.allocating.add(n.value)  # its body was not looked at here
                    # A generic with a for mut is checked as each concrete copy instead.
                    if not reused and not n.attrs.get("instance_checked"):
                        if self._analysis_reuse is not None:
                            self._analysis_reuse.body_checks += 1
                        self.block(n.children)
                        if not self.void_result(self.ret) and not self.returns(n.children):
                            self.fail("E105", f"Function {n.value} may finish without returning {self.ret}", n)
                        if n.kind == "fn" and not self.rewritten: self.checked_bodies.add(n.value)
                    if self.ret.name == "error" and self.void_result(self.ret) and not n.attrs.get("instance_checked"):
                        end = n.attrs.pop("body_end", n.token)
                        # The end of a body without a result is success, as if it ended with return.
                        if not self.returns(n.children): n.children.append(Node("return", end))
                        if n.kind == "test": n.attrs["test_try"] = True
                except Fault as e: closures.report(self, e.diagnostic)
        self._enum_tags = None
        self._field_positions.clear()
        if self.data.bounded and not self.diagnostics:
            try: self.data.check_bounds(self)
            except Fault as error: self.diagnostics.append(error.diagnostic)
        # Generic calls in function bodies can introduce further concrete cells.
        if len(self.data.invalid_cells) > reported_cells:
            self.diagnostics.extend(list(self.data.invalid_cells.values())[reported_cells:])
        closures.drop_templates(self)
        if _ERROR_TEXT_PARSED[0]:
            # A program with an error enum never skips a source body check, so
            # every call names its text function by now.
            from crank_lang.frontend.error_handlers import drop_unused_text
            drop_unused_text(self)
        # Its calls now name the concrete copies, so the unchecked template goes.
        for n in [n for n in self.program.children if n.attrs.get("instance_checked")]:
            self.program.children.remove(n)
            self.functions.pop(n.value, None)
        if self.constants:
            from crank_lang.frontend import constant_values
            if not self.diagnostics: constant_values.fold_all(weakref.proxy(self))  # as expand_includes
            if not getattr(self, "escaping_probe", False): constant_values.drop_functions(self)
        if self.distinct and not self.diagnostics and not getattr(self, "escaping_probe", False):
            from crank_lang.frontend import distinct_types
            try: distinct_types.check_generic_numbers(self)
            except Fault as error: self.diagnostics.append(error.diagnostic)
            else: distinct_types.erase(self)
        return self.diagnostics
    def bodies(self):
        """The declarations to check: all, or without the functions of core: modules that no checked body names.

        No mistake of the program can lie in one of those, and the tests of the library check them.
        An impl is found by its type, a key policy uses its functions and a constant is always
        computed, so none of these is left out."""
        from crank_lang.frontend.error_handlers import nodes_of
        found = self.program.children  # a call to an instance-checked generic appends its copy, which is checked as well
        if not self.reached_only:
            yield from found
            return
        library = {n.value for n in found if n.kind == "fn" and n.attrs.get("core_module") and n.attrs["module_id"] != 0
                   and n.attrs.keys().isdisjoint(("trait_impl", "trait_dispatch", "constant"))}
        for policy in self.records.values(): library -= {policy.attrs.get("key_policy_hash"), policy.attrs.get("key_policy_equal")}
        library -= self.backend_entries
        self.unreached = {name: self.functions[name] for name in library}
        reached, index = [], 0
        while reached or index < len(found):
            if index < len(found):
                declaration = found[index]
                index += 1
                if declaration.value in library: continue
            else: declaration = reached.pop()
            yield declaration
            for node in nodes_of(declaration.children):
                if type(node.value) is str and node.value in self.unreached: reached.append(self.unreached.pop(node.value))
    def check_literal_match(self, n):
        info = n.attrs["literal_match"]; body = n.attrs["body"]; arms = info["arms"]
        if info.get("texts"):
            from crank_lang.frontend.text_match import check_text_match
            return check_text_match(self, n)
        self.expect_type(BOOL, self.expr(n.children[0]), n.children[0])
        self.scopes.append({})
        try:
            direct = info.get("scrutinee")
            if direct is None and arms and body[0].children[0].kind == "name" and self.index_sink is None:
                # A plain scalar local is read by each arm test directly: no
                # arm body runs between the tests, so no copy is needed. The
                # editor's index would take each for a read in the source.
                candidate = body[0].children[0].value; hidden = body[0].value
                found = next((scope[candidate] for scope in reversed(self.scopes) if candidate in scope), None)
                if found is not None and (found.ty == BOOL or found.ty.name in LANGUAGE_INTEGERS):
                    arm = body[1]
                    while True:
                        _rename(arm.children[0], hidden, candidate)
                        if not arm.attrs["else"] or len(arm.attrs["else"]) != 1 or not arm.attrs["else"][0].attrs.get("literal_arm"): break
                        arm = arm.attrs["else"][0]
                    del body[0]; info["scrutinee"] = direct = candidate
            first = 0 if direct is not None else 1
            if direct is None: self.stmt(body[0]); ty = self.lookup(body[0].value, n).ty
            else: ty = self.lookup(direct, n).ty
            if ty == STRING or (arms and ty != BOOL and ty.name not in LANGUAGE_INTEGERS):
                self.fail("E704", f"match cannot take a scrutinee of type {ty}", n, "Literal arms match integers, bytes and bool, and strings a str or a []u8.")
            if arms:
                self.reject_token(ty, n)
                want = "bool" if ty == BOOL else "int"
                low_bound, high_bound = (0, 1) if ty == BOOL else INTEGER_RANGES[ty.name]
                covered = []
                for low, high, kind in arms:
                    if kind != want: self.fail("E701", f"Match arm literal does not have type {ty}", n)
                    if low > high or low < low_bound or high > high_bound:
                        self.fail("E701", f"Match arm {low}..={high} is empty or outside {ty}", n)
                    if any(low <= other_high and other_low <= high for other_low, other_high in covered):
                        self.fail("E701", f"Match arm {low}..={high} overlaps an earlier arm", n)
                    covered.append((low, high))
                expected = low_bound
                for low, high in sorted(covered):
                    if low != expected: break
                    expected = high + 1
                exhaustive = expected == high_bound + 1
                if exhaustive and info["wildcard"]:
                    self.fail("E700", f"The wildcard arm _ is unreachable: the arms cover {ty}", n, "Remove the _ arm.")
                if not exhaustive and not info["wildcard"]:
                    self.fail("E702", f"Non-exhaustive match on {ty}; add a wildcard arm _", n)
                if exhaustive and not info["wildcard"] and not info.get("final_arm_untested"):
                    # The last arm of a covering match needs no test, like the last variant arm.
                    info["final_arm_untested"] = True
                    parent = None; last = body[first]
                    while last.attrs["else"]: parent, last = last, last.attrs["else"][0]
                    if parent is None: body[first:] = [Node("if", last.token, children=[Node("literal", last.token, True)], attrs={"body": last.attrs["body"], "else": [], "match_scope": True})]
                    else: parent.attrs["else"] = last.attrs["body"]; parent.attrs["rest_arm"] = (last.token.file, last.token.line)
            for statement in body[first:]:
                try: self.stmt(statement)
                except Fault as e:
                    if not (e.diagnostic.follows and self.diagnostics): self.diagnostics.append(e.diagnostic)
        finally: self.scopes.pop()
    @staticmethod
    def void_result(ty):
        """True for void, !void and E!void: a body with such a result may simply end."""
        return ty == VOID or ty.name == "error" and ty.elem == VOID
    def returns(self, body):
        from crank_lang.frontend.error_handlers import diverges
        return diverges(body)
    def block(self, body, iteration_root=None):
        """Check a block. In a lowered Iterable loop the statements after the item
        fetch and the cursor step may not name the collection being walked."""
        old = self.frozen_iteration
        self.scopes.append({})
        # The statement before this one; a nested block's first statement
        # inherits it so c.errno can sit on a failure branch (E219).
        inherited = self.previous_statement
        try:
            index = 0
            while index < len(body):
                n = body[index]
                self.previous_statement = body[index - 1] if index else inherited
                if iteration_root is not None and n is body[2]: self.frozen_iteration = old | {iteration_root}
                if n.attrs.get("catch_follow") in self.failed_catches:
                    # Its catch operand was already reported.
                    if n.attrs.get("catch_held"): self.failed_catches.add(n.value)
                    self.declare_failed(n)
                    index += 1; continue
                if n.kind in _FIELD_TAKERS and n.children and (taken := self.field_taken(n)) is not None:
                    body.insert(index, taken); n = taken
                try:
                    self.stmt(n)
                    if self.format_chain is not None:
                        from crank_lang.frontend.format_calls import splice
                        index = splice(self, body, index)
                except Fault as e:
                    if "catch_follow" in n.attrs and n.value is not None and str(n.value).startswith("@"):
                        self.failed_catches.update((n.attrs["catch_follow"], n.value))
                    elif n.attrs.get("catch_handler") and e.diagnostic.code == "E151":
                        self.failed_catches.add(n.attrs["catch_handler"])
                    # A statement a task form generated after a spawn fails only when that spawn did.
                    if not (n.attrs.get("task_follow_up") and self.diagnostics):
                        from crank_lang.frontend import closures
                        closures.report(self, e.diagnostic)
                    self.failed_statements += 1
                    self.declare_failed(n, e.diagnostic.code == "E104")
                    if e.diagnostic.follows: self.check_inside(n)
                # A lowered for-in declares its cursor in this block, before the loop.
                hoisted = n.attrs.pop("cursor_bind", None)
                if hoisted is not None:
                    body.insert(index, hoisted); index += 1
                index += 1
        finally:
            self.scopes.pop()
            if iteration_root is not None: self.frozen_iteration = old
    def declare_failed(self, n, duplicate=False):
        """Declare the names of a refused let or mut all the same, so that their uses are no unknown names.

        The written type holds when the value has none of its own. Where the two differ, either can be the mistake."""
        if n.kind == "destructure":
            for binding in n.attrs["pattern"].values():
                if binding.value != "_": self.scopes[-1][binding.value] = FailedBinding(binding.value, binding.token)
        if n.kind != "bind": return
        self.scopes[-1][n.value] = FailedBinding(n.value, n.token)
        written = n.attrs["type"]
        if duplicate or written is None or "dyn_trait" in n.attrs or "resolved" in n.children[0].attrs: return
        try:
            self.valid_type(written, n)
            if not (self.plain_value(written) or self.owns_value(written)): return
        except Fault: return  # the type is wrong as well
        declared = self.scopes[-1][n.value] = Binding(written, n.attrs["mutable"])
        if self.index_sink is not None: self.index_declaration(n.value, declared, n)
    def check_inside(self, n):
        """Check the blocks of a statement whose head names a FailedBinding: their own errors do not depend on it."""
        try:
            if n.kind == "if":
                self.guarded_block(n.children[0], True, n.attrs["body"], n.attrs.get("iteration_root"))
                self.guarded_block(n.children[0], False, n.attrs["else"])
            elif n.kind == "with":
                self.caps.append(n.value)
                try: self.block(n.attrs["body"])
                finally: self.caps.pop()
            elif n.kind == "match":
                for arm in n.attrs["arms"]:
                    names = [found for part in (*arm.attrs.get("alternatives", ()), arm)
                             for found in ((part.attrs["payload_name"], part.token), *((b.value, b.token) for b in part.attrs.get("pattern", {}).values()))]
                    self.scopes.append({name: FailedBinding(name, token) for name, token in names if name not in {None, "_"}})
                    try: self.block(arm.children)
                    finally: self.scopes.pop()
                if n.attrs.get("wildcard"): self.block(n.attrs["else"])
            elif n.kind in {"for", "while"}:
                self.enter_loop(n)
                self.scopes.append({n.value: FailedBinding(n.value, n.token)} if n.kind == "for" else {})
                try: self.block(n.attrs["body"], n.attrs.get("iteration_root"))
                finally: self.scopes.pop(); self.leave_loop()
        except Fault as e:
            from crank_lang.frontend import closures
            closures.report(self, e.diagnostic)
    def root(self, n):
        if n.kind == "prefix" and n.value == "mut": return self.root(n.children[0])
        if n.kind in {"member", "index", "slice"}: return self.root(n.children[0])
        return n.value if n.kind == "name" else None
    def unfrozen(self, root, n, action):
        """A collection walked by for-in over Iterable may be read in the body, not changed or moved."""
        if root in self.frozen_iteration:
            self.fail("E112", f"Collection {root!r} cannot be {action} while a for loop iterates it", n,
                      "Read it, or finish the loop first.")
    def field_path(self, n):
        # The root name and the field names leading from it up to the first
        # index or deref. Past an index, places are not statically distinct.
        path = []
        while True:
            if n.kind == "member": path.append(n.value)
            elif n.kind in {"index", "slice", "deref"}: path.clear()
            elif n.kind != "prefix" or n.value != "mut": break
            n = n.children[0]
        path.reverse()
        return n, tuple(path)
    def root_type(self, n):
        base, _ = self.field_path(n)
        return base.attrs.get("resolved") if base.kind == "name" else None
    def view_free(self, ty, seen=None):
        if not isinstance(ty, Ty) or ty.name in {"slice", "ref", "str"} or ty.name in self.generics: return False
        seen = set() if seen is None else seen
        if ty.elem is not None and not self.view_free(ty.elem, seen): return False
        if ty.name in self.records and ty.name not in seen:
            seen.add(ty.name)
            return all(self.view_free(f.attrs["type"], seen) for f in self.records[ty.name].children)
        return True
    @staticmethod
    def paths_disjoint(left, right):
        # Field paths name disjoint places when they differ at their first
        # divergence; an empty path is the whole root and overlaps everything.
        return bool(left) and bool(right) and any(a != b for a, b in zip(left, right))
    def lent_apart(self, base):
        """Whether a field path of this root reaches no more than its own part of it.

        A view or reference field never points into the record that holds it, and what a
        reference shows holds no view (docs/reference/stored-views.md), so no write of a
        sibling field changes, moves or frees what it shows. What a mut []T field can write is reached by no other
        field either: origins.py refuses such a record (check_fields) and a new view
        in it, and its fields are fixed when it is made (E245)."""
        ty = base.attrs.get("resolved")
        return isinstance(ty, Ty) and self.ask_type(Checker._fields_apart, ty)
    def _fields_apart(self, ty):
        if self.view_free(ty): return True
        declaration = self.value_declaration(ty)
        return declaration is not None and declaration.kind == "type" and self.known_views(ty)
    def known_views(self, root):
        """Whether a record is made of owners, plain values, str, slices and references
        only: no trait view and no type parameter, at any depth."""
        seen, pending = set(), [root]
        while pending:
            ty = pending.pop()
            if ty is None or ty in seen: continue
            seen.add(ty)
            if not isinstance(ty, Ty) or ty.name in self.generics: return False
            pending += [ty.elem, *(part for part in ty.args or () if isinstance(part, Ty))]
            if self.value_declaration(ty) is None: continue
            for field, held in self.value_fields(ty):
                if any(key.startswith("dyn") for key in field.attrs): return False
                pending.append(held)
        return True
    def argument_field_path(self, n):
        # The field path of a call argument that names one place of its root, or
        # () when the argument may reach the whole root (lent_apart). An index
        # operand that reads the root is done before the callee starts, so it holds
        # nothing, but one that calls could change the root first.
        if n.kind not in {"member", "index", "slice", "deref", "prefix"}: return ()
        base, path = self.field_path(n)
        if base.kind != "name" or not path or not self.lent_apart(base): return ()
        node = n
        while node is not base:
            if len(node.children) > 1 and any((base.value in self.read_roots(c) or self.mentions(c, base.value))
                                              and not self.plain_operand(c) for c in node.children[1:]): return ()
            node = node.children[0]
        return path
    def shown_places(self, n):
        """The field places, as (name, path), that an argument reaches: its own, or for a call that
        returns a slice or a ref those of all its arguments. An empty path is the whole value."""
        found, pending = [], [n]
        while pending:
            item = pending.pop()
            if "comptime_type" in item.attrs: continue
            if item.kind == "prefix" and item.value in {"ref", "try"}:
                pending.append(item.children[0])
                continue
            path = self.argument_field_path(item)
            if path:
                found.append((self.field_path(item)[0].value, path))
                continue
            base = item
            while base.kind in {"member", "index", "slice", "deref"} or base.kind == "prefix" and base.value == "try": base = base.children[0]
            if base.kind == "call" and not base.attrs.get("indirect") and base.children[0].kind == "name" and self.shows(base) and (
                    base.children[0].value == "view" or base.children[0].value in self.functions):
                pending += base.children[1:]
                while item is not base:  # its index operands
                    pending += item.children[1:]
                    item = item.children[0]
            elif item.kind in {"binary", "cast"} and self.plain_operand(item): pending += item.children
            elif item.kind != "literal": found += [(root, ()) for root in self.mentioned_roots(item)]
        return found
    def shown_apart(self, left, right, root):
        """Whether two arguments reach root, or what it lends, only through different fields of one record."""
        if self.root(left) is not None and self.root(right) is not None: return False
        def through(n):
            for name, path in self.shown_places(n):
                binding = self.slice_binding(name)
                if name == root or binding is not None and root in (binding.view_sources or ()): yield name, path
        first, second = list(through(left)), list(through(right))
        return bool(first) and bool(second) and all(a[0] == b[0] and self.paths_disjoint(a[1], b[1]) for a in first for b in second)
    def shows(self, n):
        """Whether the value of an argument is a slice or a ref, which keeps its storage borrowed."""
        ty = n.attrs.get("resolved")
        return isinstance(ty, Ty) and (ty.name == "slice" or bool(borrowed_type(ty)) or ty.name == "error" and isinstance(ty.elem, Ty) and (ty.elem.name == "slice" or bool(borrowed_type(ty.elem))))
    def plain_operand(self, n):
        """An index operand made of names, literals, fields and arithmetic only."""
        return n.kind in {"name", "literal", "member", "deref", "binary", "cast"} and not any(
            key.startswith(("raw_", "c_", "volatile_", "capture")) for key in n.attrs) and all(map(self.plain_operand, n.children))
    def mentions(self, n, name):
        return (n.kind == "name" and n.value == name) or any(self.mentions(c, name) for c in n.children)
    def mark_disjoint_iteration_access(self, n):
        # Two places of one root are disjoint when their field paths differ at
        # the first divergence; a prefix of the iterated path still overlaps it.
        base, path = self.field_path(n)
        if base.kind != "name" or base.value not in self.active_iteration: return
        if all(any(a != b for a, b in zip(path, held)) for held in self.active_iteration[base.value]):
            self._disjoint_iteration_names.add(id(base))
    def borrow_place(self, n):
        if n.kind == 'deref': return
        if n.kind in {'member', 'index', 'enum_borrow'}:
            if n.kind == 'member' and n.value == 'len' and n.children[0].attrs.get('resolved', VOID).name in {'array','buffer','slice','str'}:
                self.fail('E172', 'A computed length is not stable borrowed storage', n)
            return self.borrow_place(n.children[0])
        root = self.root(n)
        if root is None or root == "context" or (n.kind == "prefix" and n.value == "mut"):
            self.fail("E122", "A borrow requires a stable local, parameter, or alias place", n)
    def mutable(self, n, owning_ok=False, assigned=False):
        if self.writes_through_result(n): return
        if n.kind == "cast" and n.attrs.get("raw_mutable"):
            return  # c.mut_slice_from: writable C memory, the unsafe author's contract
        if n.attrs.get('readonly_slice_projection'):
            self.fail('E110', 'Views of owning elements cannot grant mutable access', n)
        if n.attrs.get("owning_element_projection") and not owning_ok:
            self.fail("E110", "Owning buffer element projections are read-only", n)
        if n.kind == "member" and n.value == "len" and n.children[0].attrs.get("resolved", VOID).name in {"array", "slice", "buffer", "str"}:
            self.fail("E110", "Length is a read-only property", n)
        if n.attrs.get("borrowed_projection") and not n.attrs.get("alias_mut"):
            self.fail("E110", "Borrowed results are read-only", n)
        place = n
        while place.kind in {"index", "slice", "member"}:
            base = place.children[0]
            if place.kind == "member" and self.view_record(base.attrs.get("resolved")):
                # Also the field as a whole: f(mut r.data) and for mut x in r.data write through it.
                ty = base.attrs["resolved"]
                if ty.args:
                    field, held = next((f, t) for f, t in self.value_fields(ty) if f.value == place.value)
                else:
                    field = self.record_field(self.records[ty.name], place.value)
                    held = field.attrs["type"]
                if held.name == "slice" and not field.attrs["mutable"]:
                    self.fail("E245", f"View field {place.value} is read-only; declare it mut []T", n)
            place = base
        root = self.root(n)
        self.unfrozen(root, n, "changed")
        if root == "context":
            if not self.caps: self.fail("E140", "No context is bound", n)
            path = n
            while path.kind == "index": path = path.children[0]
            while path.kind == "member" and path.children[0].kind == "member": path = path.children[0]
            if path.kind != "member": self.fail("E110", "Cannot replace the context binding", n)
            f = self.record_field(self.records[self.caps[-1]], path.value)
            if not f or not f.attrs["mutable"]: self.fail("E110", f"Context field {path.value} is immutable", n)
            return
        if root is None:
            self.fail("E110", "Mutable access requires a variable, field, or element", n,
                      "The bytes of a constant or a string literal are read-only; copy them into an array or a buffer first." if _string_literal(n) else "")
        b = self.lookup(root, n)
        if b.loop_index and "loop_step" not in n.attrs:
            self.fail("E110", f"The index {root} of a range loop cannot be changed", n, "Use a while loop when the body moves its index.")
        if b.moves and not self.atomic_cell_value(n):
            if assigned and n.kind == "name": return
            self.fail("E110", f"{root} can be set to another view, but what it shows is read-only", n,
                      "Change the storage it borrows, or a copy of it.")
        if not b.mutable and not self.atomic_cell_value(n):
            self.fail("E110", f"Cannot mutate immutable binding {root!r}", n, self.immutable_binding_hint(root, b))
    def hint_local_name(self, candidates):
        """Avoid a binding in scope and module names forbidden to locals (E205, E293)."""
        file = self.current.token.file
        namespaces, imported = getattr(self, "module_scopes", {}).get(file, ({}, {}))
        declared = {self.display(node) for node in self.program.children
                    if node.kind in {"fn", "foreign_allocator", "type", "context", "enum"} and node.token.file == file}
        return next((name for name in candidates if self.slice_binding(name) is None
                     and name not in namespaces and name not in imported and name not in declared), None)
    def immutable_binding_hint(self, root, b):
        """The edit that makes root writable: a let becomes mut, a parameter or a loop variable takes its own form."""
        view = "It is a read-only view; change the storage it borrows, or a copy of it."
        local = view if b.ty.name == "slice" else f"Declare '{root}' with mut instead of let."
        try:
            if b.origin in {"loop", "loop_shadow"}:
                if b.borrowed_alias or b.ty.name == "slice": return local
                if b.origin == "loop_shadow":
                    return (f"'{root}' also names the collection. Give the element a different name "
                            "and use for mut over a mut collection to change it in place.")
                return (f"'{root}' is a copy of each element; write 'for mut {root} in ...' over a mut collection "
                        f"to change the elements in place.")
            if b.origin != "parameter": return local
            p = next((p for p in self.current.attrs["params"] if p.value == root), None)
            if p is None or self.scopes[0].get(root) is not b or is_function_type(b.ty): return local
            copy_name = self.hint_local_name(("local", "local_copy"))
            if p.attrs["comptime"]:
                example = f": mut {copy_name} = {root}" if copy_name else ""
                return f"'{root}' is a compile-time parameter; copy it into a local first{example}."
            shown = self.type_display(b.ty)
            if b.ty.name == "slice":
                # A mut view of owning elements is E172, so only the storage can change them.
                if self.owning_element(b.ty.elem): return view
                return f"{view} To write through this parameter, declare it '{root}: mut {shown}' and pass 'mut' at each call."
            mode = "ref" if p.attrs.get("readonly") else "by value"
            lend = f"'{root}' is a parameter passed {mode}; declare it '{root}: mut {shown}' and pass 'mut' at each call"
            if not copy_name or p.attrs.get("readonly") or not self.plain_value(b.ty): return lend + "."
            return f"{lend}, or change a copy: mut {copy_name} = {root}."
        except (Fault, AttributeError, KeyError, TypeError):
            return local  # the hint is advice only: the E110 itself must still be reported
    def mut_result_place(self, value):
        """return mut PLACE in a function that returns E!mut V: a place rooted at its one mut parameter.
        It is lowered as a reference; the caller may write through it (writable_result)."""
        if value.attrs.get("mut_place"): return
        if value.kind == "prefix" and value.value == "ref":
            self.fail("E393", f"{self.current.value} returns mut, so it returns mut PLACE of its mut parameter", value)
        if value.kind != "prefix" or value.value != "mut": return
        place = base = value.children[0]
        while base.kind in {"member", "index"}: base = base.children[0]
        lent = next((p for p in self.current.attrs["params"] if p.attrs.get("mutable")), None)
        # Without a mut parameter the signature has its own E393.
        if lent is not None and (base.kind != "name" or base.value != lent.value):
            self.fail("E393", f"The returned place must be rooted at the mut parameter {lent.value}", place)
        value.value = "ref"
        value.attrs["mut_place"] = True
    def mut_result_call(self, node):
        """A call of a function that returns E!mut V, or try of one."""
        while node.kind == "prefix" and node.value == "try": node = node.children[0]
        if node.kind != "call": return False
        fn = self.functions.get(node.attrs.get("callee")) or self.functions.get(node.children[0].value if node.children[0].kind == "name" else None)
        return fn is not None and bool(fn.attrs.get("mut_result"))
    def writable_result(self, node):
        """A value written through: the result of a mut-result call, or a local bound with let x = mut to one."""
        if node.kind == "name":
            binding = next((scope[node.value] for scope in reversed(self.scopes) if node.value in scope), None)
            return binding is not None and binding.writable_result
        return self.mut_result_call(node)
    def writes_through_result(self, n):
        place = n
        while place.kind in {"member", "index", "slice"}: place = place.children[0]
        if place.kind != "deref": return False
        source = place.children[0]
        if not (self.writable_result(source) or source.attrs.get("dyn_mut_receiver")): return False
        place.attrs["mut_through"] = True  # the backends write through the reference
        return True
    def check_alias_bind(self, n, init):
        # let a = mut PLACE: a lexically scoped exclusive alias of a stable place.
        if n.attrs["mutable"] or (n.attrs["type"] is not None and not n.attrs.get("alias_mutable")):
            self.fail("E111", "A mutable alias is declared as an untyped let binding", n)
        place = init.children[0] if init.kind == "prefix" and init.value == "mut" else init
        base = place
        while base.kind in {"member", "index"}: base = base.children[0]
        if base.kind != "name" or base.value == "context" or base.value in TYPES or base.value in self.generics or base.value in self.records:
            self.fail("E122", "A mutable alias requires a stable local, parameter, or alias place", place)
        ty = self.expr(place, projection_base=True)
        self.check_projection(place, ty, owning_ok=True)
        self.mutable(place, owning_ok=True)
        self.valid_type(ty, n)
        if ty.name in {"slice", "void", "Type"} or ty in {VOID}:
            self.fail("E103", "A mutable alias requires a storage place", place)
        if n.value in self.scopes[-1]: self.fail("E104", f"Duplicate local binding {n.value}", n)
        n.children[0] = place
        n.attrs.update({"resolved": ty, "borrow_alias": True, "alias_mutable": True})
        declared = self.scopes[-1][n.value] = Binding(ty, True, True, True)
        if self.index_sink is not None: self.index_declaration(n.value, declared, n)
    def field_taken(self, n):
        """return move p.f, let t = move p.f: p ends here, as by let P { f: taken, ... } = move p before the statement.

        Returns that statement and leaves `move taken` in n, or None when p is no record of this function."""
        moved = n.children[0]
        if moved.kind != "prefix" or moved.value != "move" or moved.children[0].kind != "member": return None
        place = moved.children[0]
        owner = place.children[0]
        if owner.kind != "name": return None
        binding = next((scope[owner.value] for scope in reversed(self.scopes) if owner.value in scope), None)
        if binding is None or isinstance(binding, FailedBinding) or binding.borrowed_alias: return None
        declaration = self.nominal_declaration(binding.ty, n)
        if declaration is None or declaration.kind != "type" or all(f.value != place.value for f in declaration.children): return None
        taken = f"@taken_{place.token.start}"
        pattern = {f.value: Node("destructure_field", place.token,
                                 taken if f.value == place.value else f"_@{f.value}@{place.token.start}") for f in declaration.children}
        moved.children = [Node("name", place.token, taken)]
        return Node("destructure", moved.token, binding.ty.name, [Node("prefix", moved.token, "move", [owner])],
                    {"type": binding.ty, "pattern": pattern, "field_taken": place.value})
    def check_destructure(self, n):
        from crank_lang.semantics.ownership import owns
        ty = n.attrs["type"]
        n.value = ty.name  # the resolved record, however the pattern spelled it
        self.valid_type(ty, n)
        if ty.args: ty = self.resolve_data_type(ty, n)
        declaration = self.nominal_declaration(ty, n)
        if declaration is None: self.fail("E102", f"Unknown record {n.value}", n)
        if declaration.kind != "type": self.fail("E190", "Destructuring requires a record type", n)
        source = n.children[0]
        self.reject_borrowed_take(source)
        got = self.expr(source)
        self.expect_type(ty, got, source)
        pattern = n.attrs["pattern"]
        # Privacy first: the field checks below name every field, private ones
        # included, so they run only where the fields are visible.
        if any(f.attrs.get("private") for f in declaration.children) and not self.same_module(declaration):
            self.fail(self.private_code(declaration), f"{self.display(declaration)} has private fields and cannot be destructured here"
                      if "field_taken" not in n.attrs else
                      f"{self.display(declaration)} has private fields, so {n.attrs['field_taken']} cannot be moved out of it here", n)
        root = source.children[0] if source.kind == "prefix" and source.value == "move" else source
        bindings = self.pattern_bindings(n, declaration, pattern, self.scopes[-1], root)
        for binding in bindings:
            declared = self.scopes[-1][binding.value] = Binding(binding.attrs["type"], False,
                view_sources=self.view_sources(source) if self.view_value(binding.attrs["type"]) else None)
            if self.index_sink is not None and "field_taken" not in n.attrs: self.index_declaration(binding.value, declared, binding)
        n.attrs.update({"bindings": bindings, "resolved": ty, "type": ty, "owning": owns(ty, self.records)})
    def unread_pattern(self, arm, payload, body):
        """E190 when the body of an arm is only { field }, as in E.A { at } without a body after it."""
        if len(body) != 1 or body[0].kind != "expr" or body[0].children[0].kind != "name": return
        name = self.function_display(body[0].children[0].value)
        if name in {field.value for field in self.nominal_declaration(payload, arm).children}:
            self.fail("E190", f"{{ {name} }} is read as the body of this arm, not as the fields of {arm.value}", arm,
                      f"Write the pattern before the body, as in {arm.value} {{ {name} }} {{ ... }}.")
    def no_named_fields(self, arm, ty):
        self.fail("E190", f"{self.type_display(ty)}.{arm.value} has no named fields", arm,
                  "Write no pattern for a unit variant, and (name) for a payload.")
    def pattern_bindings(self, n, declaration, pattern, scope, root=None):
        """Check a field pattern against its record and type its bindings, in declaration order."""
        names = {f.value for f in declaration.children}
        for field, binding in pattern.items():
            if field not in names: self.fail("E752", f"{self.display(declaration)} has no field {field}", binding)
        missing = [f.value for f in declaration.children if f.value not in pattern]
        if missing:
            self.fail("E752", f"The pattern for {self.display(declaration)} leaves out {', '.join(missing)}", n,
                      "Name every field; field: _ ignores one." if declaration.attrs.get("variant_record") else "Name every field.")
        bindings = []
        for field in declaration.children:
            binding = pattern[field.value]
            if self.index_sink is not None and n.attrs.get("field_taken", field.value) == field.value:
                self.index_sink.pattern_field(binding.token, field.value, field, field.attrs["type"])
            if binding.value in self.integer_params or binding.value in self.generics:
                self.fail("E180", "Cannot shadow a compile-time parameter", binding)
            if root is not None and root.kind == "name" and root.value == binding.value:
                self.fail("E104", f"Binding {binding.value} reuses the destructured source", binding)
            if binding.value != "_" and (binding.value in scope or any(b.value == binding.value for b in bindings)):
                self.fail("E104", f"Duplicate local binding {binding.value}", binding)
            fty = field.attrs["type"]
            self.valid_type(fty, binding, allow_slice=True)
            if fty.name in {"void", "Type"}: self.fail("E103", "A binding must have a runtime value type", binding)
            binding.attrs.update({"field": field.value, "resolved": fty, "type": fty, "mutable": False})
            bindings.append(binding)
        return bindings
    def reject_borrowed_take(self, source):
        """A field pattern takes its source apart, so it cannot consume one that is only borrowed."""
        if source.kind != "prefix" or source.value != "move" or source.children[0].kind != "name": return
        name = source.children[0].value
        binding = next((scope[name] for scope in reversed(self.scopes) if name in scope), None)
        if binding is not None and binding.borrowed_alias:
            self.fail("E754", f"Destructuring would move fields out of {name}, which is only borrowed", source,
                      "Match it with match borrow, or read its fields by name.")
    def raw_derived_slice(self, node):
        """A c.slice_from view, directly or through a local bound to one (E371)."""
        if node.kind == "cast" and node.attrs.get("raw_slice"): return True
        if node.kind == "name":
            for scope in reversed(self.scopes):
                if node.value in scope:
                    return id(scope[node.value]) in self.raw_slice_bindings
        return False
    def stmt(self, n):
        if n.kind == "bind":
            if n.value in self.integer_params or n.value in self.generics: self.fail("E180", "Cannot shadow a compile-time parameter", n)
            if "dyn_trait" in n.attrs:
                from crank_lang.frontend.dyn_views import local
                local(self, n)
            declared = n.attrs["type"]
            init = n.children[0]
            if (init.kind == "prefix" and init.value == "mut" and init.children[0].kind == "call"
                    and init.children[0].children[0].kind == "member" and self.trait_dispatch):
                from crank_lang.frontend.traits import resolve_call
                resolve_call(self, init.children[0])  # MutableIterable.item(mut c, cursor) of a for mut
            if n.attrs.get("writable_result") or init.kind == "prefix" and init.value == "mut" and self.mut_result_call(init.children[0]):
                # let x = mut try f(mut m, ...): a writable reference into m.
                if n.attrs["mutable"] or declared is not None:
                    self.fail("E111", "A mutable alias is declared as an untyped let binding", n)
                if init.kind == "prefix" and init.value == "mut": init = init.children[0]
                ty = self.expr(init)
                if ty.name == "error" and n.attrs.get("catch_held"):
                    # let x = mut f(...) catch { ... }: the result held for the handler; x takes its value.
                    if n.value in self.scopes[-1]: self.fail("E104", f"Duplicate local binding {n.value}", n)
                    n.children[0] = init
                    self.scopes[-1][n.value] = Binding(ty, False, writable_result=True)
                    n.attrs.update({"resolved": ty, "writable_result": True})
                    return
                if ty.name != "ref": self.fail("E151", "Handle the error of a mut result with try or catch first", init)
                if n.value in self.scopes[-1]: self.fail("E104", f"Duplicate local binding {n.value}", n)
                n.children[0] = init
                bound = self.scopes[-1][n.value] = Binding(ty, False, writable_result=True)
                n.attrs.update({"resolved": ty, "mut_result": True, "writable_result": True})
                if self.index_sink is not None: self.index_declaration(n.value, bound, n)
                return
            if (init.kind == "prefix" and init.value == "mut") or n.attrs.get("alias_mutable"):
                self.check_alias_bind(n, init)
                return
            if init.kind == "call" and init.children[0].value == "allocator_of": self.bound_allocator = init
            self.expect_data(declared, init)
            if init.kind == "record" and not n.attrs["mutable"] and self.dyn_views:
                # The expected type may just have closed an open constructor.
                decl = self.records.get(init.value) or self.data.templates.get(init.value)
                if decl and decl.attrs.get("exclusive_fields"):
                    init.attrs["exclusive_slot"] = True
            ty = self.typed_constant(n.children[0], declared) or self.expr(n.children[0], readonly_slice=declared is not None and declared.name == "slice")
            if ty.name != "error" and n.attrs.get("catch_held"): self.refuse_try_catch(init)
            want = declared or ty
            self.valid_type(want, n, allow_slice=True, allow_fallible_view=True)
            moves = want.name == "slice" and n.attrs["mutable"]
            if n.attrs["mutable"] and (borrowed_type(want) or self.view_result(want)):
                if borrowed_type(ty) and self.mut_result_call(init):
                    if ty.name == "error":
                        self.fail("E170", f"This call lends mut {self.type_display(ty.elem.elem)} on success", n,
                                  f"Write let {n.value} = mut before the call and handle the error with a catch block "
                                  "that exits, or use mut try if the error can propagate.")
                    prefix = "mut try" if init.kind == "prefix" else "mut"
                    self.fail("E170", f"This call lends mut {self.type_display(ty.elem)}. Bind the result with let", n,
                              f"Write let {n.value} = {prefix} before the call, then use {n.value} directly to update the value.")
                self.fail("E170", "Local views are read-only; bind them with let", n)
            if want.name in {"void", "Type"}: self.fail("E103", "A binding must have a runtime value type", n)
            self.expect_type(want, ty, n.children[0])
            self.reject_cell_copy(init, ty)
            if n.value in self.scopes[-1]:
                hint = ""
                if n.value == "_":
                    hint = "In a let or mut binding, _ is a local name. Use a different name in this scope."
                    if want.name == "error": hint += " Handle a fallible call with try or catch."
                self.fail("E104", f"Duplicate local binding {n.value}", n, hint)
            if want.name == "slice" and init.kind in {"slice", "member", "index"} and self.argument_field_path(init): init.attrs["field_place"] = True
            sources = self.view_sources(init) if self.view_value(want) or self.view_result(want) else None
            # Resolve the source before introducing a potentially shadowing name.
            source = (self.slice_binding(init.value) if init.kind == "name" and not n.attrs["mutable"]
                      and want.name in LANGUAGE_INTEGERS else None)
            bound = Binding(want, n.attrs["mutable"] and not moves, moves=moves, view_sources=sources,
                            view_declaration=n.token if sources is not None else None,
                            exclusive_slot=bool(init.attrs.get("exclusive_slot")))
            if want.name == "str" and not bound.mutable and _string_literal(init): bound.site = n
            if not bound.mutable and want.name in RAW_POINTER_TYPES:
                from crank_lang.frontend.unsafe_advice import address
                bound.raw_span = address(self, init)
            elif self.unsafe_depth and not bound.mutable and not moves and want.name == "slice" and self.raw_derived_slice(init):
                from crank_lang.frontend.unsafe_advice import view_span
                bound.raw_span = view_span(self, init)
            self.scopes[-1][n.value] = bound
            if (source is not None and source.ty == want and not source.mutable and not source.borrowed_alias
                    and not source.loop_index and "loop_index" not in n.attrs):
                if source.slice_symbol is None:
                    self.slice_copies += 1
                    source.slice_symbol = f"@slice-copy:{self.slice_copies}"
                bound.slice_symbol = source.slice_symbol
            if "loop_index" in n.attrs: bound.loop_index = True
            if "caught" in n.attrs: self.handler_names.add(n.attrs["caught"])
            if self.index_sink is not None and not n.attrs.get("catch_held") and "hidden" not in n.attrs:
                self.index_declaration(n.attrs.get("caught", n.value), bound, n)
            if self.raw_derived_slice(n.children[0]): self.raw_slice_bindings[id(self.scopes[-1][n.value])] = self.scopes[-1][n.value]
            n.attrs["resolved"] = want
            if want.name == "ref" and self.mut_result_call(init): n.attrs["mut_result"] = True
            if want.name == "ref" and (n.attrs.get("writable_take") or init.kind == "enum_take" and init.attrs.get("tag") == "value"
                                       and self.writable_result(init.children[0])):
                # The value of a mut result whose catch handler leaves: written through like let x = mut try.
                bound.writable_result = True
                n.attrs.update({"mut_result": True, "writable_take": True})
        elif n.kind == "destructure":
            self.check_destructure(n)
        elif n.kind == "assign":
            left, right = n.children
            ty = self.expr(left, projection_base=True)
            if ty.name == "ref" and self.writable_result(left):
                ty = self.read_through(left, ty, owning=True)
                left.attrs["alias_mut"] = True
            # A plain field can be written through an owning element. Replacing
            # an owner also destroys its old value. Find that owner only once.
            owner = False
            if ty.elem is not None or ty.name not in _PLAIN_SCALARS or ty.name in self.records:
                from crank_lang.semantics.ownership import owns
                owner = owns(ty, self.records)
            field = left.kind == "member" and (self.plain_value(ty) or owner)
            self.check_projection(left, ty, owning_ok=field)
            if left.kind == "member" and ty.name == "slice" and self.view_record(left.children[0].attrs.get("resolved")):
                self.fail("E245", f"View field {left.value} is fixed at construction", left)
            if left.kind == "member" and ty.name == "ref":
                self.fail("E245", f"Reference field {left.value} is fixed at construction", left,
                          "Build a new record where the other place is in scope.")
            self.mutable(left, owning_ok=field, assigned=True)
            # Ownership admits only field places; every engine destroys the old owner first.
            if owner: n.attrs["replaces_owner"] = True
            self.expect_data(ty, right)
            timed = time_assignment(n.value, ty)
            self.check_as(timed or ty, right)
            if (left.kind == "name" and ty.name == "slice" and right.kind in {"slice", "member", "index"}
                    and self.lookup(left.value, left).moves and self.argument_field_path(right)): right.attrs["field_place"] = True
            if left.kind == "name" and self.view_record(ty):
                # Checking the value is what records the storage its views borrow.
                binding = self.lookup(left.value, left)
                new_sources = self.view_sources(right) - (binding.view_sources or frozenset())
                if new_sources:
                    notes = ((f"Borrower {left.value} declared here", binding.view_declaration),) if binding.view_declaration else ()
                    raise Fault("E245", f"{left.value} cannot be rebound to borrow from other storage", right.token,
                                f"Bind a new view within the lifetime of {', '.join(sorted(new_sources))}.", notes=notes)
            self.reject_cell_copy(right, ty)
            # origins.py judges a mut view: one that began with such a slice ends with the block too.
            if self.raw_derived_slice(right) and not (left.kind == "name" and self.lookup(left.value, left).moves):
                self.fail("E371", "A slice from c.slice_from cannot be stored: it borrows from its unsafe block", right,
                          "Copy the elements into owned storage inside the unsafe block.")
            if n.value != "=" and timed is None: self.number_operand(ty, n, n.value)
            # As for the binary operator: a bounded type has only what its bounds provide.
            if n.value != "=" and ty.name in self.current.attrs.get("bounds", {}):
                self.fail("E225", f"Operator {n.value} is not provided by the bounds of {ty.name}", n)
            if n.value != "=" and ty.name not in NUMBERS and ty.name not in self.generics: self.fail("E103", "Compound assignment requires numeric operands", n)
            if n.value[:-1] in {"&", "|", "^", "<<", ">>", "%"} and ty.name.startswith("f"): self.fail("E103", "Operator requires integer operands", n)
        elif n.kind == "return":
            if getattr(self, "return_candidates", None) is not None:
                if n.children and not _numeric_literal(n.children[0]) and "open_data" not in n.children[0].attrs:
                    try:
                        self.return_candidates.append((self.expr(n.children[0]), n))
                    except Fault as error:
                        if error.diagnostic.code == "E361" and self.return_conflict is None:
                            self.return_conflict = error.diagnostic
                        raise
                return
            if self.current is not None and self.current.attrs.get("mut_result") and n.children: self.mut_result_place(n.children[0])
            if n.children and self.current is not None and self.current.attrs.get("dyn_return"):
                from crank_lang.frontend.dyn_views import returned
                returned(self, n.children[0])
            if n.children: self.expect_data(self.ret, n.children[0])
            got = (self.typed_constant(n.children[0], self.ret.elem if self.ret.name == "error" else self.ret)
                   or self.expr(n.children[0], readonly_slice=self.ret.name == "slice" or fallible_view(self.ret))) if n.children else VOID
            if n.children and self.raw_derived_slice(n.children[0]):
                self.fail("E371", "A slice from c.slice_from cannot be returned: it borrows from its unsafe block", n.children[0],
                          "Copy the elements into owned storage inside the unsafe block.")
            if n.children and got.name == self.ret.name == "error" and got != self.ret:
                from crank_lang.frontend.repair_hints import return_union
                return_union(self, got, n.children[0])
            if n.children: self.expect_type(VOID if self.in_fallible_test() else self.ret, got, n.children[0])
            elif not self.void_result(self.ret): self.fail("E103", f"Expected a return value of type {self.ret}", n)
        elif n.kind == "expr" and self.sequence_ptr_write(n):
            self.stmt(n)
        elif n.kind in {"expr", "defer"}:
            if n.kind == "defer" and n.children[0].kind != "call": self.fail("E150", "defer requires a function call", n)
            ty = self.expr(n.children[0])
            if n.kind == "defer":
                if _has_try(n.children[0]): self.fail("E150", "Deferred calls cannot propagate errors; handle them with catch", n)
                if ty != VOID: self.fail("E150", "Deferred calls must return void", n)
            if ty.name == "error": self.fail("E151", "Unhandled error union", n, "Use try or catch.")
        elif n.kind == "match":
            source = n.children[0]
            borrowed = n.attrs.get("borrowed", False)
            if borrowed: self.borrow_place(source)
            elif any("pattern" in arm.attrs for arm in n.attrs["arms"]): self.reject_borrowed_take(source)
            ty = self.expr(source, projection_base=borrowed)
            if self.distinct: self.reject_distinct_operand(ty, n, "match")
            declaration = self.nominal_declaration(ty, n)
            if not declaration or declaration.kind != "enum": self.fail("E190", "match requires an enum value",n)
            variants = {v.value:(i+1,v.attrs["type"]) for i,v in enumerate(declaration.children)}
            seen = set()
            for arm in n.attrs["arms"]:
                if "enum_type" not in arm.attrs and arm.attrs["enum"] in self.data.templates:
                    # Omitted type arguments: the arm takes the scrutinee's type.
                    template = self.data.templates[arm.attrs["enum"]]
                    if not self.data.is_application_of(ty, template.value):
                        owner = re.sub(r"\bm\d+__", "", self.data.source_name(template))
                        self.fail("E190", f"Match arm names {owner}, but the matched value has type {self.type_display(ty)}", arm)
                    arm.attrs["enum"] = ty.name
                    if ty.args: arm.attrs["enum_type"] = ty
                arm_type = self.resolve_data_type(arm.attrs.get("enum_type", Ty(arm.attrs["enum"])), arm)
                if arm_type != ty or arm.value not in variants:
                    self.unknown_arm(arm, arm_type, ty, variants)
                if arm.value in seen: self.fail("E191", f"Duplicate match arm {arm.value}",arm)
                seen.add(arm.value)
                tag,payload = variants[arm.value]; binding = arm.attrs["payload_name"]
                alternatives = arm.attrs.get("alternatives", ())
                if alternatives:
                    from crank_lang.frontend.shared_arms import check_names, check_pattern
                    tags = []
                    for named in (arm, *alternatives):
                        if named is not arm:
                            if named.value not in variants: self.unknown_arm(named, arm_type, ty, variants)
                            if named.value in seen: self.fail("E191", f"Duplicate match arm {named.value}", named)
                            seen.add(named.value)
                        named_tag, named_payload = variants[named.value]
                        check_pattern(self, named, named_payload, declaration.children[named_tag-1], ty, arm.children)
                        named.attrs["tag"] = named_tag
                        if named is not arm: check_names(self, arm, named)
                        tags.append(named_tag)
                        if self.index_sink is not None and named is not arm:
                            self.index_sink.reference(named.token, named.value, declaration.children[named_tag-1], ty)
                    arm.attrs["tags"] = tags
                if self.index_sink is not None:
                    self.index_sink.reference(arm.token, declaration.value, declaration, None)
                    self.index_sink.reference(arm.token, arm.value, declaration.children[tag-1], ty)
                pattern = arm.attrs.get("pattern")
                if pattern is not None:
                    if "named_fields" not in declaration.children[tag-1].attrs: self.no_named_fields(arm, ty)
                    bindings = arm.attrs["bindings"] if alternatives else self.pattern_bindings(arm, self.nominal_declaration(payload, arm), pattern, {})
                    arm.attrs.update({"tag": tag, "type": payload, "bindings": bindings})
                    scope = {}
                    for field in bindings:
                        if field.value == "_": continue
                        declared = scope[field.value] = Binding(field.attrs["type"], False, borrowed,
                            view_sources=self.view_sources(source) if self.view_value(field.attrs["type"]) else None)
                        if self.index_sink is not None: self.index_declaration(field.value, declared, field)
                    if alternatives and self.index_sink is not None: self.index_shared_names(alternatives, scope)
                    self.scopes.append(scope); self.block(arm.children); self.scopes.pop()
                    continue
                if payload != VOID and binding is None and "named_fields" in declaration.children[tag-1].attrs: self.unread_pattern(arm, payload, arm.children)
                if (payload == VOID) != (binding is None): self.fail("E190", "Payload variants require a binding (or _); unit variants have no binding",arm)
                if binding in self.integer_params or binding in self.generics: self.fail("E180", "Cannot shadow a compile-time parameter",arm)
                arm.attrs.update({"tag":tag,"type":payload})
                scope = {}
                if binding not in {None,"_"}:
                    declared = scope[binding] = Binding(payload,False,borrowed,
                        view_sources=self.view_sources(n.children[0]) if self.view_value(payload) else None)
                    if self.index_sink is not None: self.index_declaration(binding, declared, arm)
                if alternatives and self.index_sink is not None: self.index_shared_names(alternatives, scope)
                self.scopes.append(scope); self.block(arm.children); self.scopes.pop()
            if n.attrs.get("wildcard"):
                uncovered = bool(set(variants) - seen) or any(
                    arm.children and arm.children[0].attrs.get("uses_inherited_wildcard")
                    for arm in n.attrs["arms"])
                if n.attrs.get("inherited_wildcard"):
                    n.attrs["uses_inherited_wildcard"] = uncovered
                elif not uncovered:
                    self.fail("E700", f"The wildcard arm _ is unreachable: every variant of {self.type_display(ty)} has an arm", n,
                              "Remove the _ arm.")
                self.block(n.attrs["else"])
            missing = set() if n.attrs.get("wildcard") else set(variants)-seen
            if missing:
                path = n.attrs.get("pattern_path")
                if not path and self.index_sink is not None:
                    self.index_sink.missing_arms(n, declaration, missing)
                context = " inside " + " / ".join(path) + " for " + self.type_display(ty) if path else ""
                self.fail("E192", "Non-exhaustive match" + context + "; missing " + ", ".join(sorted(missing)), n)
        elif n.kind == "if" and n.attrs.get("literal_match"):
            self.check_literal_match(n)
        elif n.kind in {"if", "while"}:
            self.expect_type(BOOL, self.expr(n.children[0]), n.children[0])
            if n.kind == "while":
                self.enter_loop(n)
                try: self.block(n.attrs["body"], n.attrs.get("iteration_root"))
                finally: self.leave_loop()
            else:
                self.guarded_block(n.children[0], True, n.attrs["body"], n.attrs.get("iteration_root"))
                self.guarded_block(n.children[0], False, n.attrs["else"])
                if n.attrs.get("catch_handler"):
                    from crank_lang.frontend.error_handlers import diverges, drop_unread
                    drop_unread(n.attrs["body"])
                    handled = n.attrs.get("may_end") and self.lookup(n.attrs["catch_handler"], n).ty.elem == VOID
                    if not handled and not diverges(n.attrs["body"]):
                        self.fail("E314", "A catch handler block must not fall through", n,
                                  "End every path with fail, return, break or continue, or give a fallback value: catch |e| value.")
        elif n.kind == "for":
            if n.value in self.integer_params or n.value in self.generics: self.fail("E180", "Cannot shadow a compile-time parameter", n)
            if len(n.children) == 2:
                from crank_lang.frontend.range_loops import lower_range
                return lower_range(self, n)
            source = n.children[0]
            ty = self.expr(source, projection_base=True)
            if self.distinct: self.reject_distinct_operand(ty, n, "for iteration")
            if ty.name not in {"array", "slice", "buffer"}:
                from crank_lang.frontend.traits import lower_for
                return lower_for(self, n, ty)
            n.attrs.pop("trait_scope", None)
            borrowed = self.owning_element(ty.elem)
            if borrowed and self.buffer_element_kind(ty.elem, site=n) is None:
                self.fail('E122', 'Borrowed iteration requires storable owning elements', n)
            if ty.name in {'slice', 'array'} and borrowed and n.attrs['mutable']:
                self.fail('E172', 'Views of owning elements cannot be iterated mutably', n)
            # A read-only loop over a buffer of plain records binds each element
            # in place, as for owning elements, instead of copying it out: the
            # buffer is borrowed for the loop, so it cannot change under the alias,
            # and ref x.field keeps the buffer's origin.
            # A generic record element (Entry(V)) is a record on every
            # specialization: owning ones alias already, plain ones alias here.
            in_place = (ty.name == 'buffer' and not n.attrs['mutable'] and not borrowed
                        and ((ty.elem.name in self.records and self.plain_value(ty.elem))
                             or (bool(ty.elem.args) and self.buffer_element_kind(ty.elem) == 'dependent')))
            if in_place:
                n.attrs["in_place"] = True
            if borrowed or in_place:
                if ty.name != 'slice': self.borrow_place(source)
                n.attrs["borrow_alias"] = True
                if n.attrs["mutable"]: n.attrs["alias_mutable"] = True
            elif n.attrs["mutable"]:
                self.borrow_place(source)
            else:
                # Read-only iteration copies each element out; plain elements carry
                # no owner or view, so iterating a borrowed collection of them is safe.
                self.check_projection(source, ty, readonly_slice=self.plain_value(ty.elem))
            if n.attrs["mutable"]: self.mutable(source, owning_ok=True)
            root = self.root(source)
            if root and self.field_path(source)[1] and self.view_free(self.root_type(source)):
                n.attrs["disjoint_fields"] = True
            elif not n.attrs["mutable"] and self.argument_field_path(source): source.attrs["field_place"] = True
            old_iteration = self.active_iteration.copy()
            if (n.attrs["mutable"] or (ty.name == "buffer" and not borrowed and not in_place)) and root:
                if n.value == root: self.fail("E112", "Mutable iteration variable must differ from its collection", n)
                _, path = self.field_path(source)
                # Records cannot embed views today (E120); should one ever hold a
                # view, it could alias a sibling field, so keep the whole root.
                if not self.view_free(self.root_type(source)): path = ()
                self.active_iteration[root] = self.active_iteration.get(root, ()) + (path,)
            loop_scope = {}
            declared = loop_scope[n.value] = Binding(ty.elem, n.attrs["mutable"], borrowed or in_place, bool(n.attrs.get("alias_mutable")),
                view_sources=frozenset() if source.kind == "static_table" and self.view_value(ty.elem) else None,
                origin="loop_shadow" if root == n.value else "loop")
            if self.index_sink is not None: self.index_declaration(n.value, declared, n)
            self.scopes.append(loop_scope)
            self.enter_loop(n)
            try: self.block(n.attrs["body"])
            finally: self.leave_loop()
            self.scopes.pop()
            self.active_iteration = old_iteration
        elif n.kind == "unsafe":
            if in_core_collection(n.token):
                self.fail("E374", "core: modules cannot contain unsafe blocks", n)
            operations_before, failed_before = self.unsafe_operations, self.failed_statements
            self.unsafe_depth += 1
            try: self.block(n.attrs["body"])
            finally: self.unsafe_depth -= 1
            if self.unsafe_operations == operations_before and self.failed_statements == failed_before:
                self.warnings.append(Diagnostic("W370", "unsafe block contains no operation that needs it", n.token,
                                                "Remove the unsafe marker so it never overstates what the block does."))
        elif n.kind == "with":
            if n.value not in self.contexts: self.fail("E140", f"Unknown context {n.value}", n)
            self.check_as(Ty(n.value), n.children[0])
            self.caps.append(n.value); self.block(n.attrs["body"]); self.caps.pop()
        elif n.kind in {"break", "continue"}:
            if not self.loop: self.fail("E106", f"{n.kind} outside a loop", n)
            if n.value is not None and n.value not in self.loop_labels:
                self.fail("E109", f"{n.kind} {n.value} names no enclosing loop", n)
    def enter_loop(self, n):
        label = n.attrs.get("label")
        if label is not None and label in self.loop_labels:
            self.fail("E113", f"Loop label {label} is already used by an enclosing loop", n)
        self.loop += 1; self.loop_labels.append(label)
    def leave_loop(self):
        self.loop -= 1; self.loop_labels.pop()
    def owning_element(self, ty):
        # Symbolic nominal types must use the same elaborated storage classifier
        # as Buffer; their template name alone is not in concrete records yet.
        return self.buffer_element_kind(ty) == 'owning' or self.owns_value(ty)

    def owning_view_help(self, fn, parameter):
        """What to write where a mut []T would view owners."""
        if re.search(r"/core/sort(_by)?\.crk$", (fn.token.file or "").replace("\\", "/")):
            return "sort_by.unstable_owned(mut items, before) of core:sort_by sorts a Buffer whose elements own storage."
        return f"Take {parameter.value}: mut Buffer({self.type_display(parameter.attrs['type'].elem)}); buffer.swap exchanges two of its elements."

    def owns_value(self, ty):
        if ty.name in {'slice', 'ref'} or ty.elem is None and ty.name in _PLAIN_SCALARS: return False
        return self.ask_type(Checker._find_owner, ty)
    def _find_owner(self, ty):
        from crank_lang.semantics.ownership import owns
        return owns(ty, self.records) or self.contains_owning_buffer(ty)
    def plain_value(self, ty):
        # Storable and copy-kind: scalars, str, Ids, fixed arrays, records and enums
        # of those. No owner, view, reference, error or context is reachable, so a
        # copy duplicates no ownership and carries no borrow out of the place.
        return self.buffer_element_kind(ty) == 'copy' and not self.owns_value(ty)
    def check_projection(self, n, ty, readonly_slice=False, owning_ok=False):
        # Only a node marked as a projection of an owning element or of a borrowed
        # place can be rejected here; expr() tests the same two marks before calling.
        if ty.name in _SCALAR_NAMES or ty.name in self.generics:
            return
        attrs = n.attrs
        owning = attrs.get("owning_element_projection") and not owning_ok
        borrowed = attrs.get("borrowed_projection")
        if not (owning or borrowed) or (readonly_slice and ty.name in _VIEWED_NAMES):
            return
        fault = self.projection_fault(n, ty, owning_ok)
        if fault is not None:
            self.fail("E122", fault, n, f"Write view({_place_text(n)}) to read it in place." if ty.name in _VIEWED_NAMES else "")
    def projection_fault(self, n, ty, owning_ok=False):
        """Why a marked projection cannot be read as a value of its own, or None."""
        attrs = n.attrs
        if attrs.get("owning_element_projection") and not owning_ok:
            # A plain value also passes the borrowed rule below, which asks the same question.
            return None if self.plain_value(ty) else "Owning buffer elements expose only read-only scalar projections"
        if not attrs.get("borrowed_projection") or attrs.get("alias_mut") and (owning_ok or not self.owns_value(ty)):
            return None
        # A reference field owns nothing: reading it copies the reference, and read_through asks what it shows.
        if ty.name == "ref" or self.plain_value(ty) or self.derived_equal(): return None
        return "A borrowed aggregate requires a projection or a read-only view"
    def derived_equal(self):
        # The generated equal() of impl Equal from fields only reads both operands of its one ==.
        return self.current is not None and bool(self.current.attrs.get("from_fields"))
    def read_through(self, n, ty, owning=False):
        if ty.name != 'ref': return ty
        if not owning and self.owns_value(ty.elem):
            self.fail("E122", "A borrowed owner requires a field projection or ref parameter", n)
        child = Node(n.kind, n.token, n.value, n.children, {**n.attrs, 'resolved': ty})
        n.kind, n.value, n.children = 'deref', None, [child]
        n.attrs = {'resolved': ty.elem, 'borrowed_projection': True}
        return ty.elem

    def value_expr(self, n):
        return self.read_through(n, self.expr(n))

    def expr(self, n, projection_base=False, readonly_slice=False):
        ty = self._expr(n)
        if ty.name == "ref" and n.kind == "name" and self.writable_result(n):
            # A local bound with let x = mut to a mut result names the stored place.
            ty = self.read_through(n, ty, owning=True)
            n.attrs.update({"alias_mut": True, "mut_through": True})
        n.attrs["resolved"] = ty
        if ty.name == "IO" and not projection_base and n.kind == "name" and n.value == "context":
            self.fail("E160", "The bound IO is lent to this function: it cannot be copied, moved or kept", n,
                      "Call a function that declares using IO, or take the two streams as parameters.")
        if self.index_sink is not None and n.kind == "member":
            self.index_sink.reference(n.token, n.value, None, ty)
        if not projection_base:
            if n.kind == "static_table" and ty.name == "array" and n.attrs["static_table"].key is not None:
                from crank_lang.frontend.constant_values import holds_views
                if holds_views(self, ty) and "constant" not in self.current.attrs:
                    self.fail("E713", f"A copy of {n.value} would be an array of views; use {n.value}[i], {n.value}.len or a for loop", n)
            # check_projection only rejects a node that carries one of these marks.
            attrs = n.attrs
            if "borrowed_projection" in attrs or "owning_element_projection" in attrs:
                self.check_projection(n, ty, readonly_slice)
        return ty
    def check_repeated(self, n):
        """Every element of { repeat value } is a copy, so a call in value may only build data."""
        if n.kind == "call":
            from crank_lang.frontend.distinct_types import operation
            if not ("enum_constructor" in n.attrs or n.children[0].value in NUMERIC_INTRINSICS or self.distinct and operation(self, n)):
                self.fail("E103", "repeat takes a value that can be copied without running code again", n,
                          "Bind it first: let value = ..., then { repeat value }.")
        for child in n.children[1 if n.kind == "call" else 0:]: self.check_repeated(child)
        for child in n.attrs.get("fields", {}).values(): self.check_repeated(child)
    def _expr(self, n):
        k = n.kind
        if k == "simd":
            from crank_lang.frontend.simd import check_lowered
            return check_lowered(self, n)
        if k == "call":
            written = n.children
            callee = written[0]
            try:
                result = self.call(n)
            except Fault as error:
                if callee.kind == "member" and error.diagnostic.code in {"E101", "E108", "E111", "E130"}:
                    self.trait_argument_count_error(callee, written[1:], n, error.diagnostic)
                raise
            if result.name == "error" and result.size is None:
                from crank_lang.frontend.error_handlers import builtin_result
                result = builtin_result(self, n, result)
            if n.kind != "call": self.rewritten = True
            if self.unsafe_depth and n.kind == "call" and len(n.children) > 2:
                from crank_lang.frontend.unsafe_advice import arguments
                arguments(self, n)
            return result
        if k == "deref":
            # Not expr: a writable result name would be read through a second time.
            source = n.children[0].attrs["resolved"] = self._expr(n.children[0])
            if source.name != 'ref': self.fail('E172', 'Internal borrowed projection requires a reference', n)
            n.attrs['borrowed_projection'] = True
            return source.elem
        if k == "static_table":
            table = n.attrs["static_table"]
            # Lowering has folded the constants and checks the concrete program again.
            if table.key not in self.constants: return table.ty
            # An imported module may come from a cache with its own copy of the table.
            declaration = self.constants[table.key]
            n.attrs["static_table"] = declaration.attrs["constant"]
            return declaration.attrs["return"]
        if k == "enum_is" or k == "enum_take":
            from crank_lang.frontend.error_handlers import check_access
            return check_access(self, n)
        if k == "literal":
            if "constant_type" in n.attrs:
                n.attrs["resolved"] = n.attrs["constant_type"]; return n.attrs["constant_type"]
            if "byte" in n.attrs: return Ty("u8")
            return BOOL if type(n.value) is bool else INT if type(n.value) is int else FLOAT if type(n.value) is float else STRING
        if k == "function_ref":
            return self.function_value(n)
        if k == "closure":
            self.fail("E233", "A closure literal must be an argument to a ref fn parameter or the last argument of closure_in", n,
                      "Pass it to a ref fn parameter, or create an escaping closure with try closure_in(mut space, fn [...](...) { ... }).")
        if k == "name":
            if n.value in self.active_iteration and id(n) not in self._disjoint_iteration_names:
                self.fail("E112", f"Collection {n.value!r} is exclusively accessed by mutable iteration", n, "Access the current loop element instead.")
            if n.value == "context":
                if not self.caps: self.fail("E140", "context requires a using declaration or with block", n)
                return Ty(self.caps[-1])
            if n.value in TYPES or n.value in self.generics or n.value in self.records:
                self.fail("E130", "Type values are only supported as comptime call arguments", n)
            if n.value in self.functions and not any(n.value in scope for scope in self.scopes):
                return self.function_value(n)
            binding = self.lookup(n.value, n)
            if (self.dyn_views and self.exclusive_record(binding.ty)
                    and not (binding.exclusive_slot and n.attrs.get("slot_base"))):
                self.fail("E171", "An exclusive trait record may only be accessed through its fields", n)
            if self.dyn_views and binding.ty.name in self.dyn_views and not n.attrs.get("dyn_argument"):
                self.fail("E171", "A borrowed trait view can only be forwarded or used as a trait receiver", n)
            if self.index_sink is not None:
                # A fallback names its caught error by a hidden binding; report the spelling.
                name = n.value if not n.value.startswith("@caught_") else n.token.text
                if not name.startswith("@"): self.index_sink.reference(n.token, name, binding.site, binding.ty)
            if binding.borrowed_alias:
                n.attrs["borrowed_projection"] = True
                if binding.alias_mutable: n.attrs["alias_mut"] = True
            return binding.ty
        if k == "array":
            ty = n.attrs["type"]
            if not n.attrs.get("constant_array"): self.valid_type(ty, n)
            repeated = n.attrs.pop("repeat", None)
            if repeated is False:
                count = written_values(n.children[0])
                if count is None: self.expr(n.children[0])  # an array inside it is the one to report
                if type(ty.size) is int and count is not None:
                    self.fail("E181", f"repeat writes out at most {REPEAT_LIMIT} values, found {ty.size * count}", n, "Use a Buffer and buffer.fill.")
                self.fail("E180", f"repeat needs a literal or constant length, found {ty}", n,
                          "Use a Buffer and buffer.fill for a length known only to the caller.")
            filled = n.attrs.get("filled")  # one child stands for ty.size values
            if ty.name != "array" or not filled and affine.Affine(len(n.children)) != affine.as_affine(ty.size):
                self.fail("E103", "Array initializer length does not match its type", n,
                          f"Found {len(n.children)} values for {ty}; {{ repeat value }} fills the whole array with one value." if n.children else "")
            for item in n.children:
                self.expect_data(ty.elem, item)
                self.check_as(ty.elem, item)
            if repeated and n.children:
                if self.owns_value(ty.elem): self.fail("E160", f"repeat copies its value, but {self.type_display(ty.elem)} owns storage", n.children[0])
                self.check_repeated(n.children[0])
            return ty
        if k == "variant":
            ty = n.attrs["type"]; declaration = self.records[ty.name]
            payload = declaration.children[n.attrs["tag"]-1].attrs["type"]
            if payload != VOID: self.check_as(payload, n.children[0])
            return ty
        if k == "record":
            if "open_data" in n.attrs: self.refuse_open(n)
            ty = self.resolve_data_type(n.attrs["instance_type"], n) if "instance_type" in n.attrs else _named_type(self._named_types, n.value)
            decl = self.nominal_declaration(ty, n)
            if decl is not None and decl.kind == "enum": self.fail("E190", "Construct enums with Enum.Variant(payload)",n)
            if decl is None: self.fail("E102", f"Unknown record {n.value}", n)
            if decl.attrs.get("distinct"):
                self.fail("E400", f"{self.display(decl)} is a distinct type, not a record", n,
                          f"Write {self.display(decl)}.wrap(value).")
            if decl.attrs.get("exclusive_fields") and not n.attrs.get("exclusive_slot"):
                self.fail("E171", "Bind an exclusive trait record directly to an immutable local", n)
            self.check_private_construction(decl, n)
            if self.index_sink is not None:
                self.index_sink.reference(n.token, n.value, decl, None)
            fields = n.attrs["fields"]
            expected = {f.value for f in decl.children}
            if set(fields) != expected: self.fail("E103", f"Expected fields {', '.join(sorted(expected))}", n)
            for f in decl.children:
                if f.attrs.get("dyn_trait"):
                    from crank_lang.frontend.dyn_views import argument
                    init = fields[f.value]
                    if not init.attrs.get("dyn_made") and (init.kind != "call" or init.children[0].kind != "name"
                                                         or init.children[0].value != "dyn"):
                        mode = "mut" if f.attrs.get("dyn_mut") else "ref"
                        self.fail("E171", f"Initialize a trait field with dyn(Trait, {mode} value)", init)
                    argument(self, f, init, [init], [f])
                    init.attrs["dyn_local"] = True
                if f.attrs["type"].name == "ref": self.reference_field(f, fields[f.value])
                self.expect_data(f.attrs["type"], fields[f.value])
                self.check_as(f.attrs["type"], fields[f.value])
            if self.index_sink is not None:
                for f in decl.children: self.index_sink.initializer(n.token, f.value, f, f.attrs["type"], fields[f.value].token)
            sources = set()
            for f in decl.children:
                if decl.kind != "type": continue
                value = fields[f.value]
                if f.attrs.get("dyn_trait"):
                    loan = value.children[1]
                    sources.add(loan.children[0].value if f.attrs.get("dyn_mut") else loan.value)
                if self.view_value(f.attrs["type"]): sources |= self.view_sources(value)
                # The record borrows the place a reference field names, and what that place borrows.
                if f.attrs["type"].name == "ref": sources |= self.shared_roots(value.children[0])
                if f.attrs["type"].name != "slice": continue
                source = self.view_source(value)
                if source is None and _static_view(value):
                    if f.attrs["mutable"]:
                        self.fail("E714", f"Mutable view field {f.value} requires mutable storage", value,
                                  "The bytes of a constant or a str are read-only; copy them into an array or a buffer first.")
                    continue  # nothing to keep alive
                if source is None:
                    from crank_lang.frontend.repair_hints import view_field
                    self.fail("E714", f"View field {f.value} must borrow from a slice or array binding", value, view_field(f, value))
                if value.kind == "name" and self.lookup(source, value).ty.name == "array":
                    # An array name is a value; a slice of it is the borrow.
                    self.fail("E714", f"View field {f.value} borrows array {source} only through a slice", value, f"Write {source}[0..].")
                if f.attrs["mutable"] and not self.lookup(source, value).mutable:
                    self.fail("E714", f"Mutable view field {f.value} requires mutable storage", value)
                sources.add(source)
            if sources: n.attrs["view_sources"] = tuple(sorted(sources))
            # origins.py refuses two fields over one storage, but for the ranges that are proven apart here.
            spans = [(f.value, self.subslice_bounds(fields[f.value])) for f in decl.children if f.attrs.get("type") and f.attrs["type"].name == "slice"]
            apart = tuple((a, b) for a, left in spans for b, right in spans
                          if a != b and left and right and left[0] == right[0] and disjoint_spans(left, right, self.active_slice_orders()))
            if apart: n.attrs["apart_fields"] = apart
            return ty
        if k == "member":
            source = n.children[0]
            if self.active_iteration: self.mark_disjoint_iteration_access(n)
            if self.dyn_views and source.kind == "name":
                binding = next((scope[source.value] for scope in reversed(self.scopes) if source.value in scope), None)
                if binding and binding.exclusive_slot:
                    source.attrs["slot_base"] = True
            base = self.read_through(source, self.expr(source, projection_base=True), owning=True)
            if source.attrs.get("owning_element_projection"):
                n.attrs["owning_element_projection"] = True
            if source.attrs.get('readonly_slice_projection'):
                n.attrs['readonly_slice_projection'] = True
            if source.attrs.get("borrowed_projection"):
                n.attrs["borrowed_projection"] = True
                if source.attrs.get("alias_mut"): n.attrs["alias_mut"] = True
            if n.value == "len" and base.name in {"array", "slice", "buffer", "str"}: return _USIZE
            declaration = self.nominal_declaration(base, n)
            if declaration is not None:
                if declaration.kind == "enum": self.fail("E190", "Access enum payloads through an exhaustive match",n)
                f = self.record_field(declaration, n.value)
                if f:
                    if f.attrs.get("dyn_trait") and not n.attrs.get("dyn_argument"):
                        self.fail("E171", "Use a borrowed trait field as a method receiver or forward it", n)
                    if f.attrs.get("private") and not self.same_module(declaration):
                        self.fail(self.private_code(declaration), f"Field {n.value} of {self.display(declaration)} is private to its module", n,
                                  "Use the module's exported functions instead.")
                    if self.index_sink is not None:
                        self.index_sink.reference(n.token, n.value, f, f.attrs["type"])
                    return f.attrs["type"]
            from crank_lang.frontend.repair_hints import missing_field
            self.fail("E107", f"Type {base} has no field {n.value}", n, missing_field(self, declaration, n))
        if k == "slice":
            base = self.read_through(n.children[0], self.expr(n.children[0], readonly_slice=True), owning=True)
            if self.distinct: self.reject_distinct_operand(base, n, "a range")
            if base.name not in {"array", "slice", "buffer"}: self.fail("E103", "A range requires an array, buffer, or view", n)
            if is_slab(base): self.fail("E243", "A Slab has no ranges: a view of its elements would let ids leave their slab unchecked", n)
            self.require_viewable(base, n)
            for bound in n.children[1:]:
                held = self.expr(bound)
                self.reject_token(held, bound)
                if held.name not in LANGUAGE_INTEGERS: self.fail("E103", "Range bounds must be integers", bound)
            return Ty("slice", base.elem)
        if k == "index":
            source = n.children[0]
            base = self.read_through(source, self.expr(source, projection_base=True), owning=True); idx = self.expr(n.children[1])
            if idx.name == "ref" and idx.elem.name in LANGUAGE_INTEGERS: idx = self.read_through(n.children[1], idx)
            if self.distinct: self.reject_distinct_operand(base, n, "indexing")
            if base.name not in {"array", "slice", "buffer"}:
                hint = ""
                if base == STRING:
                    from crank_lang.frontend.repair_hints import string_index
                    hint = string_index(self, source, n.children[1])
                self.fail("E103", "Indexing requires an array or slice", n, hint)
            lowered = n.children[1].kind == "cast" and n.children[1].attrs.get("id_index")
            if is_slab(base):
                if not lowered:
                    if idx != id_type(base.elem): self.fail("E240", f"A {base} is indexed by Id({base.elem}), found {idx}", n)
                    token = n.children[1].token
                    n.children[1] = Node("cast", token, None, [n.children[1]],
                                         {"type": Ty("usize"), "resolved": Ty("usize"), "id_index": True})
            elif is_id(idx) or lowered: self.fail("E240", "An Id indexes only its Slab", n)
            if not is_id(idx): self.reject_token(idx, n.children[1])
            if idx.name not in LANGUAGE_INTEGERS: self.fail("E103", "Index must be an integer", n)
            # A slice of owners sets both marks from one classification.
            # An inherited owner mark alone does not make a slice readonly.
            inherited = source.attrs.get("owning_element_projection")
            readonly = source.attrs.get("readonly_slice_projection")
            owning = (not inherited or base.name == "slice" and not readonly) and self.owning_element(base.elem)
            if inherited or owning: n.attrs["owning_element_projection"] = True
            if readonly or base.name == "slice" and owning: n.attrs["readonly_slice_projection"] = True
            if source.attrs.get("borrowed_projection"):
                n.attrs["borrowed_projection"] = True
                if source.attrs.get("alias_mut"): n.attrs["alias_mut"] = True
            return base.elem
        if k == "c_errno": return n.attrs["type"]
        if k in ("c_null", "c_function"):
            # Folded base:c operands (c_interop.check_c_operation); with raw
            # pointer storage they bind to locals like any other pointer.
            return n.attrs["type"]
        if k == "cast" and any(n.attrs.get(a) for a in ("c_non_null", "c_pointer_of", "c_cast", "c_read", "c_write", "c_offset", "c_slice_from")):
            # Re-check of a folded base:c expression (c_interop).
            self.pointer_operand += 1
            try:
                for child in n.children: self.expr(child)
            finally: self.pointer_operand -= 1
            return n.attrs["type"]
        if k == "cast":
            target = n.attrs["type"]
            pointer_like = lambda ty: ty.name in RAW_POINTER_TYPES or ty.name == "CFn" or is_function_type(ty)
            if pointer_like(target):
                self.pointer_operand += 1
                try: source = self.value_expr(n.children[0])
                finally: self.pointer_operand -= 1
            else: source = self.constant_as(n.children[0], target) or self.value_expr(n.children[0])
            if pointer_like(source) and pointer_like(target) and (
                    (source.name in RAW_POINTER_TYPES) != (target.name in RAW_POINTER_TYPES)):
                self.fail("E377", f"Cannot cast {source} to {target}: pointers and functions do not convert", n,
                          "Pass a callback with c.function_of(name); carry data through a MutPtr(Opaque) user-data parameter.")
            self.valid_type(target, n)
            if self.distinct and (source.name in self.distinct or target.name in self.distinct):
                self.fail("E400", f"Cannot cast {self.type_name(source)} to {self.type_name(target)}: a distinct type does not convert", n,
                          "Use the type's wrap and unwrap operations.")
            if self.capability_type(source) or self.capability_type(target):
                self.fail("E141", "Host capabilities cannot be cast", n)
            if is_id(target) or (is_id(source) and not n.attrs.get("id_index")): self.fail(*TOKEN_NUMBERS["id"], n)
            if n.attrs.get("raw_address"):
                # Internal base:ptr lowering: a raw pointer is an address word.
                return target
            if source != target and not n.attrs.get("task_internal") and not n.attrs.get("id_index"):
                for ty in (source, target):
                    self.reject_token(ty, n)
            # A comptime type converts like the number it is given; each instantiation is checked again with that type.
            # That copy is checked after erase, so a distinct type is refused through check_generic_numbers.
            if self.distinct:
                for ty in (source, target):
                    if ty.name in self.generics: self.generic_numbers.setdefault(self.current.value, {}).setdefault(ty.name, (n, "as"))
            if any(ty.name not in NUMBERS and ty.name not in self.generics for ty in (source, target)): self.fail("E103", "Only numeric casts are supported", n)
            return target
        if k == "prefix":
            source = n.children[0]
            if n.value == 'ref':
                ty = self.read_through(source, self.expr(source, projection_base=True), owning=True)
                self.borrow_place(source)
                if self.argument_field_path(source): source.attrs["field_place"] = True
                if self.buffer_element_kind(ty, site=n) is None: self.fail('E172', 'Borrow only stable storable values', n)
                return Ty('ref', ty)
            if n.value == "move":
                self.unfrozen(self.root(source), n, "moved")
                ty = self.expr(source, projection_base=True)
                if source.attrs.get("borrowed_projection"):
                    self.fail("E160", "Cannot move a borrowed alias", n,
                              "Read through the alias without move. To transfer an owner through a function, "
                              "take the owner by value and move it into the call.")
                self.check_projection(source, ty)
                return ty
            ty = self.expr(source)
            if n.value == "mut" and self.mut_result_call(source):
                self.fail("E111", "A fallback value cannot stand in for a mut result: it is not a place to write through", n,
                          "Write let x = mut try f(...), or catch with a block that returns or fails, as in catch { return }.")
            if n.value == "mut": self.fail("E111", "mut access is only allowed directly in call arguments", n)
            if n.value == "try":
                if ty.name != "error": self.fail("E151", "try requires an error union", n)
                if self.ret.name != "error": self.fail("E151", "try requires an error-returning function", n, "Handle the error with catch, or return E!T with an error enum E.")
                if self.in_fallible_test():
                    from crank_lang.frontend.error_handlers import report_try
                    report_try(self, n, ty)
                else:
                    from crank_lang.frontend.error_handlers import convert_try
                    convert_try(self, n, ty)
                return ty.elem
            ty = self.read_through(source, ty)
            self.number_operand(ty, n, n.value)
            if n.value == "!": self.expect_type(BOOL, ty, n); return BOOL
            if ty.name not in NUMBERS and ty.name not in self.generics: self.fail("E103", "Negation requires a number", n)
            if n.value == "~":
                if ty.name.startswith("f"): self.fail("E103", "Operator requires integer operands", n)
                if ty.name in INTEGER_RANGES: self.complement(n, ty)
            return ty
        if k == "binary":
            a, b = n.children
            # Arithmetic on literals takes the type of the other side.
            waiting = n.value not in {"catch", "and", "or"} and a.kind in {"binary", "prefix"} and literal_arithmetic(a) and not literal_arithmetic(b)
            equality = n.value in {"==", "!="}
            read = self.read_operand if equality else self.expr
            if waiting:
                bt = self.expr(b)
                at = self.arithmetic_operand(a, bt, n.value == "*") or self.expr(a)
            else:
                at = read(a)
                if n.value == "catch" or equality and "open_data" in b.attrs: self.expect_data(at, b)
                if b.kind in {"binary", "prefix"} and n.value not in {"catch", "and", "or"} and not literal_arithmetic(a):
                    bt = self.arithmetic_operand(b, at, n.value in {"*", "/"}) or read(b)
                else: bt = read(b)
            if n.value != "catch":
                at = self.read_through(a, at); bt = self.read_through(b, bt)
                if self.program.attrs.get("has_simd") or at.name.startswith("@data_") or bt.name.startswith("@data_") or at.name == "@simd.Vector" or bt.name == "@simd.Vector":
                    from crank_lang.frontend.simd import check_binary
                    simd = check_binary(self, n, at, bt)
                    if simd is not None: return simd
                # Instant and Duration both carry a nominal tag in size.
                if at.size is not None or bt.size is not None:
                    # A literal beside a span counts in i64: span * 2, span / 2, 2 * span.
                    if n.value in {"*", "/"} and at == TIME_DURATION and not is_token(bt): self.expect_type(_TIME_COUNT, bt, b); bt = _TIME_COUNT
                    elif n.value == "*" and bt == TIME_DURATION and not is_token(at): self.expect_type(_TIME_COUNT, at, a); at = _TIME_COUNT
                    timed = time_arithmetic(n.value, at, bt)
                    if timed is not None: return timed
                if equality or at.size is not None and n.value in _TIME_ORDERING and at == bt and at in (TIME_INSTANT, TIME_DURATION):
                    if self.distinct:
                        self.reject_distinct_operand(at, n, n.value); self.reject_distinct_operand(bt, n, n.value)
                elif self.distinct or at.size is not None or bt.size is not None:
                    self.number_operand(at, n, n.value); self.number_operand(bt, n, n.value)
            if n.value == "catch":
                if at.name != "error":
                    self.refuse_try_catch(a)
                    self.fail("E151", "catch requires an error union", n)
                self.expect_type(at.elem, bt, b); return at.elem
            # Keep contextual literal typing and mismatch diagnostics below.
            if equality and not self._scalar_equality(at, bt):
                if borrowed_type(at) or borrowed_type(bt):
                    self.fail('E172', 'Borrowed descriptors have no equality or identity operation; inspect their pointees', n)
                if not self.in_capability_module() and (self.capability_type(at) or self.capability_type(bt)):
                    self.fail("E141", "Host capabilities cannot be compared outside core.host", n)
                hidden = self.exposes_private(at, comparison=True) or self.exposes_private(bt, comparison=True)
                if hidden:
                    self.fail(self.private_code(hidden), "Cannot compare values that expose another module's private fields", n)
                if (self.contains_owning_buffer(at, include_byte_builder=True)
                        or self.contains_owning_buffer(bt, include_byte_builder=True)):
                    self.fail("E122", "Cannot compare values containing ByteBuilder or owning buffer elements", n)
                at, bt = self.match_text(a, at, b, bt)
                if (equal := self.user_equality(at, n)) is not None:
                    # One equality: == on a record or enum is Equal.equal, != its negation.
                    call = Node("call", n.token, children=[Node("name", n.token, equal), a, b])
                    if n.value == "==": n.kind, n.value, n.children, n.attrs = "call", None, call.children, {}
                    else: n.children, n.value = [call, Node("literal", n.token, False)], "=="
                    return self.expr(n)
                if at.name in self.records: self.reject_reference_comparison(at, n)
                if at.name in {"array","slice","buffer"} and bt.name in {"array","slice","buffer"}:
                    if at.elem is not None: self.expect_type(at.elem, bt.elem, b)  # a bare slice is an unknown type
                    return BOOL
            # Numeric literal on either side takes its peer's type.
            # A byte literal keeps u8 beside a plain number: 'a' + 1 has the type of 1 + 'a'.
            if a.kind == "literal" and "constant_type" not in a.attrs and not ("byte" in a.attrs and _numeric_literal(b)) and at.name in NUMBERS and bt.name in NUMBERS: self.expect_type(bt, at, a); at = bt
            self.expect_type(at, bt, b)
            if n.value in {"and", "or"}: self.expect_type(BOOL, at, a); return BOOL
            if equality: return BOOL
            if at.name in self.current.attrs.get("bounds", {}):
                self.fail("E225", f"Operator {n.value} is not provided by the bounds of {at.name}", n)
            if n.value in {"<", "<=", ">", ">="}:
                if at.name not in NUMBERS and at.name not in self.generics: self.fail("E103", "Ordering requires numbers", n)
                return BOOL
            if at.name not in NUMBERS and at.name not in self.generics: self.fail("E103", "Arithmetic requires numeric operands", n)
            if n.value in {"&", "|", "^", "<<", ">>", "%"} and at.name.startswith("f"):
                self.fail("E103", "Operator requires integer operands", n)
            if at.name in INTEGER_RANGES and literal_arithmetic(n, at): self.constant_value(n, at)
            return at
        self.fail("E199", f"Unsupported expression {k}", n)
    def check_ptr_operation(self, n, operation, args):
        """Check a base:ptr call and lower it over the pointer's address word.

        Specialization erases Ptr and MutPtr to a usize address (ir.subst),
        so the "raw_address" casts below are the only pointer conversions.
        """
        arity = 2 if operation in ("equal", "write") else 1
        if operation in PTR_UNSAFE_OPERATIONS and not self.unsafe_depth:
            self.fail("E375", f"ptr.{operation} requires lexical unsafe", n)
        if operation in PTR_UNSAFE_OPERATIONS: self.unsafe_operations += 1
        if operation == "offset": return self.check_ptr_offset(n, args)
        if operation in PTR_SOURCE_OPERATIONS: return self.check_ptr_source(n, operation, args)
        if operation == "from_address": return self.check_ptr_from_address(n, args)
        if operation in ("read_volatile", "write_volatile"): return self.check_ptr_volatile(n, operation, args)
        if operation in PTR_UNSAFE_OPERATIONS: return self.check_ptr_access(n, operation, args)
        if len(args) != arity:
            self.fail("E108", f"ptr.{operation} expects {arity} argument{'s' if arity > 1 else ''}", n)
        if operation in ("null", "size_of", "align_of"):
            ty = type_operand(args[0])
            self.reject_atomic_pointee(ty, args[0], operation)
            if not plain_pointee(ty):
                self.fail("E370", f"ptr.{operation} cannot address {ty}", args[0],
                          "A raw pointer addresses Opaque or plain data: integers, floats, bool, fixed arrays of plain data, or another pointer.")
            if operation == "null":
                result = Ty("MutPtr", args=(ty,))
                zero = Node("cast", n.token, None, [Node("literal", n.token, 0)], {"type": Ty("usize")})
                n.kind, n.value, n.children, n.attrs = "cast", None, [zero], {"type": result, "raw_address": True}
                return self.expr(n)
            layout = plain_layout(ty)
            words = pointer_words(ty) if layout is None else None
            if words is not None:
                # Target-sized: each backend scales the word count by its word.
                count = words[0 if operation == "size_of" else 1]
                n.kind, n.value, n.children = "cast", None, [Node("literal", n.token, 8 * count)]
                n.attrs = {"type": Ty("usize"), "target_pointer_words": count}
                return self.expr(n)
            if layout is None:
                self.fail("E130", f"ptr.{operation}({ty}) depends on the target layout", args[0])
            value, result = layout[0 if operation == "size_of" else 1], Ty("usize")
        else:
            self.pointer_operand += 1
            try: operands = [self.expr(arg) for arg in args]
            finally: self.pointer_operand -= 1
            for arg, ty in zip(args, operands):
                if ty.name not in RAW_POINTER_TYPES:
                    self.fail("E103", f"ptr.{operation} expects a Ptr or MutPtr, found {ty}", arg)
            if operation == "equal" and operands[0].args != operands[1].args:
                self.fail("E103", f"ptr.equal compares {operands[0]} with {operands[1]}", n)
            def address(arg):
                return Node("cast", arg.token, None, [arg], {"type": Ty("usize"), "raw_address": True})
            if operation == "address":
                n.kind, n.value, n.children, n.attrs = "cast", None, [args[0]], {"type": Ty("usize"), "raw_address": True}
            else:
                right = (address(args[1]) if operation == "equal" else
                         Node("cast", n.token, None, [Node("literal", n.token, 0)], {"type": Ty("usize")}))
                n.kind, n.value, n.children, n.attrs = "binary", "==", [address(args[0]), right], {}
            return self.expr(n)
        if result == BOOL:
            n.kind, n.value, n.children, n.attrs = "literal", value, [], {}
        else:
            n.kind, n.value, n.children = "cast", None, [Node("literal", n.token, value)]
            n.attrs = {"type": result}
        return self.expr(n)
    def function_value(self, n):
        fn = self.functions[n.value]
        params = fn.attrs["params"]
        if (fn.attrs.get("foreign") or fn.attrs["using"] or any(p.attrs["comptime"] or p.attrs["mutable"] or p.attrs.get("readonly") for p in params)
                or fn.attrs.get("type_params")):
            self.fail("E710", f"Function {n.value} cannot be used as a value", n,
                      "Only plain functions without comptime, mut or capability parameters are values.")
        ty = function_type(tuple(p.attrs["type"] for p in params), fn.attrs["return"])
        self.valid_type(ty, n)
        # A distinct kind keeps every binding-based pass away from it.
        n.kind = "function_ref"
        return ty
    def indirect_call(self, n, ty):
        args = n.children[1:]
        if len(args) != len(ty.args): self.fail("E108", f"{n.children[0].value} expects {len(ty.args)} arguments, found {len(args)}", n)
        for want, arg in zip(ty.args, args):
            self.expect_data(want, arg)
            self.check_as(want, arg)
        n.attrs["indirect"] = True
        return ty.elem
    def check_ptr_offset(self, n, args):
        """Lower ptr.offset(p, count) over the address word.

        No pointer has an allocation yet, so only a zero count stays in bounds;
        any other count is outside the (empty) allocation and traps (R031).
        The count is checked by 1 >> count, which is zero or traps for every
        nonzero count, and a division by that result.
        """
        if len(args) != 2:
            self.fail("E108", "ptr.offset expects 2 arguments", n)
        pointer = self.expr(args[0])
        if pointer.name not in RAW_POINTER_TYPES:
            self.fail("E103", f"ptr.offset expects a Ptr or MutPtr, found {pointer}", args[0])
        count = self.expr(args[1])
        self.reject_token(count, args[1])
        if count.name not in NUMBERS or count.name.startswith("f"):
            self.fail("E103", f"ptr.offset counts elements with an integer, found {count}", args[1])
        from crank_lang.frontend.unsafe_advice import offset
        offset(self, n, *args)
        token, trap = n.token, {"raw_access_trap": "R031"}
        def word(child, **attrs):
            return Node("cast", token, None, [child], {"type": Ty("usize"), **attrs})
        in_bounds = Node("binary", token, ">>", [word(Node("literal", token, 1)), word(args[1], **trap)], dict(trap))
        moved = Node("binary", token, "/", [word(Node("literal", token, 0)), in_bounds], dict(trap))
        address = word(args[0], raw_address=True)
        layout = plain_layout(pointer.args[0]) if pointer.args else None
        # The interpreter allocation model moves by whole elements (raw_offset).
        n.kind, n.value, n.attrs = "cast", None, {"type": pointer, "raw_address": True,
                                                   "raw_offset": layout[0] if layout else 0}
        n.children = [Node("binary", token, "+", [address, moved], {})]
        return self.expr(n)
    def check_ptr_source(self, n, operation, args):
        """Lower ptr.of(ref place) and ptr.of_mut(mut place) to an address word.

        The place is a scalar local, field or element, or an array or slice
        whose elements the pointer then addresses (docs/design/unsafe-model-design.md 5.2).
        Only the interpreter allocation model gives the address meaning yet;
        the compiled backends reject the "raw_source" cast with E130.
        """
        if len(args) != 1:
            self.fail("E108", f"ptr.{operation} expects 1 argument", n)
        borrow, kind = PTR_SOURCE_OPERATIONS[operation]
        arg = args[0]
        if arg.kind != "prefix" or arg.value != borrow:
            self.fail("E103", f"ptr.{operation} takes a place written as {borrow} place", arg,
                      f"Write ptr.{operation}({borrow} x) for a local, field, element, array or slice x.")
        place = arg.children[0]
        if place.kind not in {"name", "member", "index"} or self.root(place) in (None, "context"):
            self.fail("E122", f"ptr.{operation} requires a stable local, parameter, field or element", place)
        ty = self.expr(place)
        if borrow == "mut": self.mutable(place)
        aggregate = ty.name in {"array", "slice"} and ty.elem is not None
        pointee = ty.elem if aggregate else ty
        layout = plain_layout(pointee) if plain_pointee(pointee) else None
        if layout is None:
            self.fail("E370", f"ptr.{operation} cannot address {pointee}", place,
                      "ptr.of addresses plain scalars, fixed arrays of plain data, or the elements of an array or slice of them.")
        n.kind, n.value, n.children = "cast", None, [place]
        n.attrs = {"type": Ty(kind, args=(pointee,)), "raw_address": True, "raw_source": operation,
                   "raw_element_size": layout[0], "raw_element_align": layout[1], "raw_aggregate": aggregate}
        return self.expr(n)
    def sequence_ptr_write(self, n):
        """Hold a ptr.write pointer in a temporary when its order is observable.

        ptr.write evaluates the pointer, then the value, then the access check
        (docs/design/unsafe-model-design.md section 5). The address-word lowering evaluates
        the value first, so when both operands can have effects the statement
        becomes unsafe { let @ptr_write_N = pointer; ptr.write(@ptr_write_N, value) }.
        Operands without effects keep the statement, so safe code and the
        common shapes lower byte-identically.
        """
        call = n.children[0]
        if call.kind != "call" or len(call.children) != 3: return False
        callee = call.children[0]
        if callee.kind != "name" or callee.value != PTR_INTRINSIC_PREFIX + "write": return False
        pointer, value = call.children[1], call.children[2]
        def settled(e): return e.kind in {"name", "literal"}
        if settled(pointer) or settled(value): return False
        self.ptr_write_temporaries = getattr(self, "ptr_write_temporaries", 0) + 1
        name, token = f"@ptr_write_{self.ptr_write_temporaries}", n.token
        bind = Node("bind", token, name, [pointer], {"mutable": False, "type": None})
        call.children[1] = Node("name", pointer.token, name)
        write = Node("expr", token, None, [call])
        n.kind, n.value, n.children, n.attrs = "unsafe", None, [], {"body": [bind, write]}
        return True
    def check_ptr_from_address(self, n, args):
        """ptr.from_address(T, address) names device memory at a fixed address.

        It is the only pointer source besides ptr.null. The allocation model
        has no allocation there, so every hosted access through it traps
        (R030); a native freestanding build accesses the address itself.
        """
        if len(args) != 2:
            self.fail("E108", "ptr.from_address expects 2 arguments", n)
        ty = type_operand(args[0])
        self.reject_atomic_pointee(ty, args[0], "from_address")
        if not plain_pointee(ty):
            self.fail("E370", f"ptr.from_address cannot address {ty}", args[0],
                      "A raw pointer addresses Opaque or plain data: integers, floats, bool, fixed arrays of plain data, or another pointer.")
        self.check_as(Ty("usize"), args[1])
        n.kind, n.value, n.children = "cast", None, [args[1]]
        n.attrs = {"type": Ty("MutPtr", args=(ty,)), "raw_address": True, "device_address": True}
        return self.expr(n)
    def check_ptr_volatile(self, n, operation, args):
        """Lower ptr.read_volatile/ptr.write_volatile (docs/status/kernel-suitability.md 3.16).

        The tree is the allocation model's access trap, with a divisor that
        is zero for every address: no hosted pointer has an allocation, so
        each access traps (R030) on the interpreter, Wasm and hosted native.
        The "volatile_access" attribute lets a native freestanding build emit
        one volatile access of the pointee's width instead.
        """
        import copy
        write = operation == "write_volatile"
        arity = 2 if write else 1
        if len(args) != arity:
            self.fail("E108", f"ptr.{operation} expects {arity} argument{'s' if arity > 1 else ''}", n)
        pointer = self.expr(args[0])
        if pointer.name not in RAW_POINTER_TYPES:
            self.fail("E103", f"ptr.{operation} expects a Ptr or MutPtr, found {pointer}", args[0])
        if write and pointer.name != "MutPtr":
            self.fail("E103", f"ptr.{operation} expects a MutPtr, found {pointer}", args[0])
        pointee = pointer.args[0]
        if pointee.name not in VOLATILE_SCALARS:
            self.fail("E370", f"ptr.{operation} cannot access {pointee}", n,
                      "Volatile accesses read and write integer registers: i8-i64 or u8-u64.")
        token = n.token
        usize = Ty("usize")
        def address():
            return Node("cast", token, None, [copy.deepcopy(args[0])], {"type": usize, "raw_address": True})
        one = Node("cast", token, None, [Node("literal", token, 1)], {"type": usize})
        zero = Node("cast", token, None, [Node("literal", token, 0)], {"type": usize})
        divisor = Node("binary", token, "-", [address(), address()], {})
        if write:
            self.check_as(pointee, args[1])
            value = Node("cast", token, None, [args[1]], {"type": usize})
            ignored = Node("binary", token, "*", [value, Node("cast", token, None, [Node("literal", token, 0)], {"type": usize})], {})
            divisor = Node("binary", token, "+", [divisor, ignored], {})
        access = Node("binary", token, "/", [one, divisor], {"raw_access_trap": "R030"})
        if write:
            n.kind, n.value = "call", None
            n.children = [Node("name", token, "assert"), Node("binary", token, "==", [access, zero])]
            n.attrs = {"volatile_access": "write"}
        else:
            n.kind, n.value, n.children, n.attrs = "cast", None, [access], {"type": pointee, "volatile_access": "read"}
        return self.expr(n)
    def check_ptr_access(self, n, operation, args):
        """Lower ptr.read/ptr.write to the access trap of the allocation model.

        ptr.null is the only pointer source and ptr.address of it is zero, so
        no pointer has an allocation yet and every access traps (R030). The
        division by the address keeps that trap on every backend; the
        interpreter reports it as R030.
        """
        arity = 1 if operation == "read" else 2
        if len(args) != arity:
            self.fail("E108", f"ptr.{operation} expects {arity} argument{'s' if arity > 1 else ''}", n)
        pointer = self.expr(args[0])
        if pointer.name not in RAW_POINTER_TYPES:
            self.fail("E103", f"ptr.{operation} expects a Ptr or MutPtr, found {pointer}", args[0])
        if operation == "write" and pointer.name != "MutPtr":
            self.fail("E103", f"ptr.write expects a MutPtr, found {pointer}", args[0])
        pointee = pointer.args[0]
        if pointee.name not in _PLAIN_SCALARS:
            self.fail("E370", f"ptr.{operation} cannot access {pointee}", n,
                      "Reads and writes access plain scalars; Opaque has no size.")
        if operation == "write":
            self.check_as(pointee, args[1])
        from crank_lang.frontend.unsafe_advice import check_size
        check_size(self, args[0])
        token = n.token
        address = Node("cast", token, None, [args[0]], {"type": Ty("usize"), "raw_address": True})
        one = Node("cast", token, None, [Node("literal", token, 1)], {"type": Ty("usize")})
        zero = Node("cast", token, None, [Node("literal", token, 0)], {"type": Ty("usize")})
        access = Node("binary", token, "/", [one, address], {"raw_access_trap": "R030"})
        if operation == "write":
            # The value is evaluated first, then the pointer, then the access
            # check: "and" sequences its operands on every backend, and the
            # "or true" keeps the value's evaluation from deciding anything.
            value = Node("cast", token, None, [args[1]], {"type": pointee})
            if pointee == BOOL:
                value = args[1]
            else:
                kept = Node("cast", token, None, [Node("literal", token, 0)], {"type": pointee})
                value = Node("binary", token, "==", [value, kept], {"raw_value": True})
            evaluated = Node("binary", token, "or", [value, Node("literal", token, True)], {})
            checked = Node("binary", token, "and", [evaluated, Node("binary", token, "==", [access, zero], {})], {})
            n.kind, n.value = "call", None
            n.children = [Node("name", token, "assert"), checked]
            n.attrs = {"raw_write": True}
        elif pointee == BOOL:
            n.kind, n.value, n.children, n.attrs = "binary", "!=", [access, zero], {"raw_read": True}
        else:
            n.kind, n.value, n.children, n.attrs = "cast", None, [access], {"type": pointee, "raw_read": True}
        return self.expr(n)
    def call_parts(self, n):
        callee, *args = n.children
        if callee.kind == "name": return callee.value, args
        if callee.kind == "member":
            hint = ""
            if "receiver_hint" in n.attrs:
                from crank_lang.frontend.traits import receiver_hint
                hint = receiver_hint(n, self.functions.get(n.attrs["receiver_hint"][1]))
            self.fail("E295", f"{callee.value} is not called on a value", callee,
                      hint or f"Write {callee.value}(value, ...), with the namespace of its module if it has one.")
        self.fail("E108", "Only a named function can be called", n)
    def substitute(self, ty, mapping):
        if ty.name in mapping: return mapping[ty.name]
        size = ty.size
        if isinstance(size, affine.Affine):
            size = size.substitute(mapping, self.current.token)
            if not size.terms: size = size.constant if ty.name == "@simd.Vector" else affine.concrete(size,self.current.token,affine.MAX_ARRAY)
        elem = self.substitute(ty.elem, mapping) if ty.elem else None
        args = tuple(self.substitute(arg, mapping) for arg in ty.args) if ty.args else ()
        # A type the mapping leaves as it was is that type: nothing new to build.
        if not args or type(size) not in (int, type(None)):
            result = ty if elem is ty.elem and size is ty.size and args == ty.args else Ty(ty.name, elem, size, args)
            return self.resolve_data_type(result, self.current) if result.args or result.name == "@simd.Vector" else result
        # An application resolves by its parts and the comptime names in scope alone, and
        # generic data only gains instances, so one that resolved here resolves the same
        # again. The table is this checker's, for this generic data; a fault is never kept.
        data, resolved = self._substituted
        if data is not self.data: data, resolved = self._substituted = self.data, {}
        key = (ty.name, elem, size, args, frozenset(self.generics))
        result = resolved.get(key)
        if result is None:
            result = ty if elem is ty.elem and size is ty.size and args == ty.args else Ty(ty.name, elem, size, args)
            result = resolved[key] = self.resolve_data_type(result, self.current)
        else: self.sync_records(result)  # as resolve_data_type leaves them
        return result
    def allocation_authority(self, target):
        """Check the allocator of a call, written `mut name`, and note its provider for the IR."""
        if target.kind != "prefix" or target.value != "mut" or target.children[0].kind != "name":
            self.fail("E172", "Allocation authority must be an explicit mutable direct name", target,
                      "Declare mut heap = system_allocator(), or take a parameter allocator: mut Allocator.")
        source = target.children[0]
        provider = self.expr(source)
        if provider.name not in ALLOCATOR_TYPES:
            self.fail("E172", "Expected SystemAllocator, Arena or borrowed Allocator", source)
        self.mutable(source, owning_ok=True)
        target.attrs["allocator_provider_type"] = provider
        if self.current is not None: self.allocating.add(self.current.value)

    def owner_allocator(self, args, n):
        """allocator_of(mut owner): the allocator that holds the storage of a buffer, for the block that names it."""
        form = "Write mut space = allocator_of(mut owner) and use space as the allocator of the calls below it."
        if len(args) != 1: self.fail("E108", "allocator_of expects one owner of storage", n, form)
        if self.bound_allocator is not n: self.fail("E172", "allocator_of must be bound to a local of its own", n, form)
        target = args[0]
        if target.kind != "prefix" or target.value != "mut":
            self.fail("E111", "allocator_of requires an explicit mut owner", target, form)
        place = base = target.children[0]
        # A local bound to a mut result is read through once lowered: deref(rows).
        while base.kind in {"member", "index"} or base.kind == "deref" and base.attrs.get("mut_through"):
            base = base.children[0]
        if base.kind != "name" or base.value == "context":
            self.fail("E122", "allocator_of requires a stable local, parameter, or alias place", place,
                      "Bind the place first, as in let rows = mut rows_of(mut table, 0), then write allocator_of(mut rows).")
        ty = self.expr(place, projection_base=True)
        self.check_projection(place, ty, owning_ok=True)
        if ty.name not in {"buffer", "ByteBuilder"}:
            self.fail("E122", "allocator_of requires a Buffer, a ByteBuilder or a Slab", place,
                      "Name the field that holds the storage, as in allocator_of(mut table.rows).")
        self.mutable(place, owning_ok=True)
        return Ty("Allocator")

    def element_operand(self, name, operand):
        """The element type a storage builtin is given: T, Item or an applied type such as Buffer(u8)."""
        if operand.kind == "call" or "alias_type_operand" in operand.attrs:
            element = self.resolve_data_type(type_operand(operand), operand)
            operand.attrs.pop("alias_type_operand", None)
            self.valid_type(element, operand, allow_slice=True)
            operand.kind, operand.value, operand.children = "name", element.name, []
            operand.attrs["comptime_type"] = element
        if operand.kind != "name": self.fail("E108", f"{name} expects an element type", operand, f"Write {_ALLOCATING_CALLS[name]}." if name in _ALLOCATING_CALLS else None)
        return operand.attrs.get("comptime_type", Ty(operand.value))

    def zero_value(self, ty, node):
        """buffer makes zeros: not of a token, and of a distinct type only where its wrap may be called."""
        if ty.name in self.generics: self.number_operand(Ty(ty.name), node, "buffer")
        if ty.name in self.distinct:  # only a distinct element needs its module
            from crank_lang.frontend import distinct_types
        while ty.name in self.distinct:
            declaration = self.distinct[ty.name]
            if "wrap" not in declaration.attrs.get("distinct_exports", ()) and not self.same_module(declaration):
                self.fail("E401", f"buffer makes zeros of {self.display(declaration)}, and {self.display(declaration)}.wrap is private to the module that declares it", node,
                          "buffer.reserve(T, mut allocator, capacity) starts empty.")
            ty = distinct_types.base_type(declaration)
        self.reject_token(ty, node)

    def fallible_expected(self, expected, success, result):
        """The expected result of a call under try: its own error set around the success type the place expects."""
        if expected is None and success is not None and result.name == "error":
            return Ty("error", success, result.size)
        return expected
    def infer_reserve_element(self, args, n, expected):
        """buffer.reserve(mut allocator, capacity): take Item from the expected Buffer(Item) and write it back.

        The rules are those of an omitted comptime Type argument (G1): an exact structural match
        against the declared result Buffer(Item), and E360 when the place has no such type or the
        element has no spelling. The call is rewritten to the explicit form, which is checked as written."""
        want = expected.elem if expected is not None and expected.name == "error" else None
        if want is None or want.name != "buffer" or want.elem is None or want.size is not None:
            self.fail("E360", "Element type Item of buffer.reserve is not determined by the call's arguments", n,
                      "Annotate the result as Buffer(Item), or write buffer.reserve(Item, mut allocator, capacity)." if expected is None
                      else f"The expected {self.type_display(expected)} does not match mem.Error!Buffer(Item) exactly; "
                           "handle the error with try or catch, or write buffer.reserve(Item, mut allocator, capacity).")
        element = want.elem
        if self.comptime_argument_node(element, n.token) is None:
            self.fail("E360", f"Element type Item of buffer.reserve would be {self.type_display(element)}, which cannot be written as a comptime argument", n,
                      "Only named types and explicit type applications are comptime type arguments.")
        self.data.check_argument(element, self.generics, n)
        self.valid_type(element, n, allow_slice=True)
        # The form element_operand leaves for a written operand.
        plain = element.elem is None and not element.args and element.size is None
        operand = Node("name", n.token, element.name, attrs={} if plain else {"comptime_type": element})
        n.children.insert(1, operand)
        self.inferred_calls.append((n.token, f"buffer.reserve({self.type_display(element)}, ...)"))
        return [operand, *args]
    def allocating_call(self, name, args, n, expected=None):
        """The calls of ALLOCATOR_FORMS: fresh storage from a named allocator."""
        form, at = _ALLOCATING_CALLS[name], ALLOCATOR_POSITIONS[name]
        arity = 2 if name in {"clone", "byte_builder.with_capacity"} else 3
        if name == "buffer.reserve" and len(args) == 2 and args[0].kind == "prefix" and args[0].value == "mut":
            # G1.1: a call passes its element type or none.
            args = self.infer_reserve_element(args, n, expected)
        if len(args) != arity:
            named = any(arg.kind == "prefix" and arg.value == "mut" for arg in args)
            self.fail("E108", f"{name} expects {arity} arguments" if named else f"{name} names no allocator", n,
                      f"Write {form}, with mut heap = system_allocator() or the caller's allocator: mut Allocator.")
        if name == "buffer" and (args[0].kind != "name" or (args[0].value not in NUMBERS and args[0].value not in self.generics
                                                           and not (self.distinct and self.numeric_distinct(args[0].value)))):
            self.fail("E108", "buffer expects a numeric type", args[0],
                      "For another element type, buffer.reserve(T, mut allocator, capacity) starts empty and buffer.fill(mut allocator, length, value) copies a value.")
        element = self.element_operand(name, args[0]) if at else None
        if name == "buffer": self.zero_value(element, args[0])
        if name == "buffer.reserve" and self.buffer_element_kind(element, site=args[0]) not in {"owning", "copy", "dependent"}:
            self.fail("E122", "buffer.reserve requires a copyable or eligible owning element type", args[0])
        if name == "slab_reserve" and self.buffer_element_kind(element, site=args[0]) not in {"copy", "dependent"}:
            self.fail("E246", "slab_reserve requires a copyable element type", args[0])
        self.allocation_authority(args[at])
        if name == "clone":
            ty = self.read_operand(args[1])
            if ty == STRING and _string_literal(args[1]): ty = self.literal_view(args[1])
            if ty.name not in {"buffer", "slice"}:
                self.fail("E103", "clone requires a Buffer or a slice", n,
                          f"Write view({_place_text(args[1])}) to copy {'the bytes of a str' if ty == STRING else 'an array'}." if ty == STRING or ty.name == "array" else "")
            if is_slab(ty): self.fail("E243", "A Slab cannot be cloned: its ids would index the copy unchecked", n)
            if ty.name == "slice":
                if self.buffer_element_kind(ty.elem, site=args[1]) not in {"copy", "dependent"}:
                    self.fail("E122", "clone requires a slice of copyable elements", args[1])
                ty = Ty("buffer", ty.elem)
            if self.contains_owning_buffer(ty):
                self.fail("E122", "clone requires a buffer of copyable elements", args[1])
            return Ty("error", ty)
        count = args[at + 1]
        self.check_as(Ty("usize"), count)
        if name == "byte_builder.with_capacity": return Ty("error", BYTE_BUILDER)
        if name == "buffer.fill":
            element = self.expr(args[2])
            if self.buffer_element_kind(element, site=args[2]) not in {"copy", "dependent"}:
                self.fail("E122", f"buffer.fill requires a concrete copyable element, found {element}", args[2])
        return Ty("error", slab_type(element) if name == "slab_reserve" else Ty("buffer", element))

    def os_call(self, name, args, n):
        """os.args(host, mut alloc) / os.env(host, mut alloc, name): the Host proves the
        authority and the allocator owns the result. The Host is checked, then erased
        from the call, so the backends see the allocator at index 0."""
        arity = 2 if name == "os.args" else 3
        if not n.attrs.get("host_erased"):
            usage = "os.args(host, mut alloc)" if name == "os.args" else "os.env(host, mut alloc, name)"
            if len(args) != arity: self.fail("E108", f"{name} expects {usage}", n)
            host = args[0].children[0] if args[0].kind == "prefix" and args[0].value == "ref" else args[0]
            host_ty = self.expr(host)
            if host_ty.name == "ref" and host_ty.elem is not None: host_ty = host_ty.elem
            if re.sub(r"\bm\d+__", "", host_ty.name) != "Host" or not self.capability_type(host_ty):
                self.fail("E140", f"{name} requires the Host capability as its first argument", args[0],
                          "Take fn main(host: Host) and pass host.")
            n.children.remove(args[0])
            n.attrs["host_erased"] = True
            args = args[1:]
        elif len(args) != arity - 1:
            self.fail("E108", f"{name} expects an allocator" + ("" if name == "os.args" else " and a name"), n)
        self.allocation_authority(args[0])
        if name == "os.env":
            key = self.expr(args[1], readonly_slice=True)
            if key != Ty("str"): self.expect_type(Ty("slice", Ty("u8")), key, args[1])
        return Ty("error", Ty("buffer", Ty("u8")))
    refused_joins = ()  # E303 of each task.join that task_forms left in the program for refuse_join
    def refuse_join(self, n):
        """task.join of a name that no spawn made. When the value of that local has an error, only that one is reported."""
        from crank_lang.frontend.task_forms import NOT_A_HANDLE
        name = n.attrs["join_of"]
        binding = next((scope[name] for scope in reversed(self.scopes) if name in scope), None)
        if binding is None: self.fail("E303", NOT_A_HANDLE, n)
        binding.ty  # of a FailedBinding, this ends the statement
        self.fail("E303", NOT_A_HANDLE, n, f"{name} holds no task: bind it with let {name} = try spawn scope, f(...).")
    def call(self, n):
        expected = n.attrs.pop("expected_result", None)
        success = n.attrs.pop("expected_success", None)
        if self.distinct:
            from crank_lang.frontend.distinct_types import operation, check_operation
            found = operation(self, n)
            if found is not None: return check_operation(self, n, *found)
        if "format_pieces" in n.attrs:
            from crank_lang.frontend.format_calls import expand
            known = expand(self, n)
            if known is not None: return known
        callee = n.children[0]
        if "join_of" in n.attrs: self.refuse_join(n)
        if "open_data" in n.attrs: self.refuse_open(n)
        if n.children[-1].attrs.get("variant_payload"):
            owner = callee.children[0]
            declaration = self.nominal_declaration(owner.attrs.get("applied_type", Ty(owner.value)), n) if owner.kind == "name" else None
            if declaration is None or declaration.kind != "enum": self.fail("E190", f"{owner.token.text} is not an enum", owner)
        if callee.kind == "name" and callee.value == "read_stdin":
            self.fail("E204", "read_stdin is not a function", n, "Write io.read_all(mut allocator), from core:io.")
        if (callee.kind == "member" and callee.value in OS_INTRINSIC_MEMBERS and callee.children[0].kind == "name"
                and callee.children[0].value == "os" and not any("os" in scope for scope in self.scopes)):
            # os.args / os.env are qualified host intrinsics.
            callee = n.children[0] = Node("name", callee.token, "os." + callee.value)
        if callee.kind == "member" and callee.children[0].kind == "name":
            target = callee.children[0]
            owner = target.value
            owner_type = target.attrs.get("applied_type", Ty(owner))
            declaration = self.nominal_declaration(owner_type, n)
            if declaration and declaration.kind == "enum" and self.index_sink is not None:
                self.index_sink.reference(target.token, owner, declaration, None)
            if declaration and declaration.kind == "enum":
                variant = self.constructor_variant(declaration, callee.value)
                if variant is None: self.fail("E190", f"Unknown variant {self.type_display(owner_type)}.{callee.value}", n)
                tag,v = variant; payload = v.attrs["type"]; args = n.children[1:]
                if self.index_sink is not None: self.index_sink.reference(callee.token, callee.value, v, owner_type)
                if len(args) != (0 if payload == VOID else 1):
                    written = f"{self.type_display(owner_type)}.{callee.value}"
                    if payload == VOID: self.fail("E190", f"{written} has no payload", n, f"Write {written}.")
                    if args: self.fail("E190", f"{written} takes one payload, found {len(args)} values", n)
                    if "named_fields" in v.attrs: self.fail("E190", f"{written} needs its fields", n, f"Write {written} {{ {v.attrs['named_fields']} }}.")
                    self.fail("E190", f"{written} needs a payload of type {self.type_display(payload)}", n, f"Write {written}(value).")
                if args and ("named_fields" in v.attrs) != args[0].attrs.get("variant_payload", False):
                    self.fail("E190", f"{callee.value} has named fields; construct it with {callee.value} {{ field: value }}"
                              if "named_fields" in v.attrs else f"{callee.value} has no named fields; construct it with {callee.value}(value)", n)
                if args and "named_fields" in v.attrs:
                    args[0].value = payload.name
                    if payload.args: args[0].attrs["instance_type"] = payload
                if args:
                    self.expect_data(payload, args[0])
                    got = self.expr(args[0])
                    if payload.name == "slice" and got.name in {"array", "buffer"}:
                        self.fail("E714", f"{callee.value} borrows its payload only through a slice", args[0], "Write a[0..] or view(a).")
                    self.expect_type(payload,got,args[0])
                n.attrs.update({"enum_constructor":owner_type if owner_type.args else owner,"tag":tag})
                return owner_type
        if callee.kind == "name" and callee.value == "closure_in" and not any(callee.value in scope for scope in self.scopes):
            from crank_lang.frontend import closures_escaping
            if not getattr(self, "escaping_probe", False):
                self.fail("E231", "closure_in is only available while checking escaping closures", n)
            return closures_escaping.check_creation(self, n)
        source_args = None
        if (callee.kind == "name" and callee.value in getattr(self, "closure_templates", ())
                and not any(callee.value in scope for scope in self.scopes)):
            from crank_lang.frontend import closures
            # Specialization replaces ref fn arguments with synthetic captures.
            source_args = n.children[1:]
            template = self.closure_templates[callee.value]
            # A ref fn is never a scalar, even if specialization removes it.
            # Shared constructors check the literal's captures after specialization.
            if template.attrs.get("dyn_params") and any(p.attrs.get("dyn_mut") for p in template.attrs["params"]):
                from crank_lang.frontend.dyn_views import arguments
                arguments(self, template, n.children[1:])
            checked = closures.specialise_call(self, n, self.fallible_expected(expected, success, template.attrs["return"]))
            if checked is not None: return checked
            callee = n.children[0]
        # Resolve the original name once, innermost scope first. A member
        # rewritten to a trait dispatcher below is never a local call.
        binding = None
        if callee.kind == "name" and "names_top_level" not in callee.attrs:
            for scope in reversed(self.scopes):
                binding = scope.get(callee.value)
                if binding is not None: break
        if binding is not None:
            owned = binding.ty.elem if binding.ty.name == "ref" and binding.ty.elem is not None else binding.ty
            if owned.name == "fn" and owned.size == "own":
                from crank_lang.frontend import closures_escaping
                callee.attrs["resolved"] = owned
                return closures_escaping.check_own_call(self, n, owned)
            if is_function_type(binding.ty):
                callee.attrs["resolved"] = binding.ty
                return self.indirect_call(n, binding.ty)
            if binding.ty.name == "ref" and binding.ty.elem is not None and is_function_type(binding.ty.elem):
                self.fail("E101", f"{callee.value} is a reference to a function value, and only the value can be called", n,
                          "Bind the value, as in let f = handlers[0]; a function returns it as fn(...), not as ref fn(...).")
            # In an imported module a local may have the name of a function of the entry, which that module cannot see.
            if callee.value in self.functions: self.fail("E101", f"Unknown function {callee.value}", n)
        if self.trait_dispatch and callee.kind == "member":
            from crank_lang.frontend.traits import resolve_call
            resolve_call(self, n)
        name, args = self.call_parts(n)
        n.attrs["callee"] = name
        # A resolved ordinary function needs none of the intrinsic dispatch
        # below. Keep priority for registry names and internal operations.
        fn = self.functions.get(name)
        if fn is not None and name not in BUILTINS and not name.startswith("@"):
            return self.declared_call(n, name, fn, args, source_args, expected, success)
        if name == "error_message" or name == "error_name":
            from crank_lang.frontend.error_handlers import check_text_call
            return check_text_call(self, n, name, args)
        if name in KEY_POLICY_INTRINSICS:
            from crank_lang.frontend.key_policies import check_call
            return check_call(self, n, name, args)
        if name.startswith("@simd."):
            from crank_lang.frontend.simd import check_call
            return check_call(self, n, name.removeprefix("@simd."), args)
        if name.startswith(PTR_INTRINSIC_PREFIX): return self.check_ptr_operation(n, name[len(PTR_INTRINSIC_PREFIX):], args)
        if name.startswith("@c."):
            from crank_lang.frontend.c_interop import check_c_operation
            return check_c_operation(self, n, name[len("@c."):], args)
        if name in ALLOCATOR_INTRINSICS:
            for form, operation in ALLOCATOR_FORMS.items():
                if name == operation: self.fail("E204", f"{name} is not a function", n, f"Write {_ALLOCATING_CALLS[form]}.")
            if name == "native_allocator":
                if not self.unsafe_depth: self.fail("E210", "native_allocator requires lexical unsafe", n)
                self.unsafe_operations += 1
                if len(args) != 1 or args[0].kind != "name" or args[0].value not in self.native_providers:
                    self.fail("E210", "native_allocator expects a declared native allocator descriptor", n)
                n.attrs["native_provider_symbol"] = self.native_providers[args[0].value].attrs["c_symbol"]
                return Ty("error", Ty("NativeAllocator"))
            if name == "system_allocator":
                if args: self.fail("E108", "system_allocator expects no arguments", n)
                return Ty("SystemAllocator")
            if name == "allocator_of": return self.owner_allocator(args, n)
            in_core = self.current is not None and bool(self.current.attrs.get("core_module"))
            # core.io and core.fs name the errors for a failed read and for input that does not fit.
            arity = 3 if name == "allocator_read_stdin" else 4
            if not in_core:
                self.fail("E204", f"{name} is reserved to core.* modules", n,
                          "Use io.read_all or io.read_stream from core:io." if name == "allocator_read_stdin" else "Use core.fs with the host.files capability.")
            causes = args[-2:]
            if len(args) != arity: self.fail("E108", f"{name} expects {arity} arguments", n)
            self.allocation_authority(args[0])
            if name == "allocator_read_file": self.check_as(Ty("i32"), args[1])
            error = self.expr(causes[0])
            self.check_as(error, causes[1])
            if not all(cause.kind == "variant" or "enum_constructor" in cause.attrs for cause in causes) or not self.records[error.name].attrs.get("error_enum"):
                self.fail("E103", f"{name} expects two error enum constructors", causes[0])
            return Ty("error", Ty("buffer", Ty("u8")), error)
        if name in ARENA_INTRINSICS:
            if name == "arena":
                form = "Write arena(mut heap, bytes), with mut heap = system_allocator()."
                if len(args) != 2: self.fail("E108", "arena expects an allocator and a byte budget", n, form)
                self.allocation_authority(args[0])
                if args[0].attrs["allocator_provider_type"].name != "SystemAllocator":
                    self.fail("E172", "An arena takes its block from the system allocator", args[0], form)
                self.check_as(Ty("usize"), args[1])
                return Ty("error", Ty("Arena"))
            if name in ARENA_FORMS.values():
                self.fail("E204", f"{name} is not a function", n, f"Write {_ALLOCATING_CALLS[ALLOCATOR_NAMES[name]]}.")
            if name == "arena_from_address":
                # The kernel's allocator hook: memory the embedder already owns
                # (docs/status/kernel-suitability.md 3.1, 3.2). Only a native freestanding
                # build can reach it; hosted builds report allocation failure.
                if not self.unsafe_depth:
                    self.fail("E375", "arena_from_address requires lexical unsafe", n)
                self.unsafe_operations += 1
                if len(args) != 2: self.fail("E108", "arena_from_address expects a base address and a byte count", n)
                for arg in args: self.check_as(Ty("usize"), arg)
                return Ty("error", Ty("Arena"))
            if name == "arena_from_slice":
                if len(args) != 1: self.fail("E108", "arena_from_slice expects one mutable fixed byte array", n)
                target = args[0]
                if target.kind != "prefix" or target.value != "mut" or target.children[0].kind != "name":
                    self.fail("E172", "arena_from_slice requires mut and a direct local fixed byte array", target)
                place = target.children[0]
                region = self.expr(place)
                if region.name != "array" or region.elem != Ty("u8"):
                    self.fail("E172", "arena_from_slice requires a fixed byte array", place)
                self.mutable(place)
                return Ty("error", Ty("Arena"))
            if len(args) != 1: self.fail("E108", f"{name} expects one arena", n)
            target = args[0]
            if target.kind != "prefix" or target.value != "mut":
                self.missing_storage_mut(name, "Arena", target)
            place = target.children[0]
            self.expect_type(Ty("Arena"), self.expr(place), place)
            self.mutable(place, owning_ok=True)
            return Ty("usize") if name == "arena_remaining" else VOID
        if name in ALLOCATOR_FORMS:
            return self.allocating_call(name, args, n, self.fallible_expected(expected, success, Ty("error", VOID)))
        if name in BYTE_BUILDER_INTRINSICS:
            return self.byte_builder_call(name, args, n)
        if name in OS_INTRINSICS:
            return self.os_call(name, args, n)
        if name == "read_host_file":
            self.fail("E204", "read_host_file is removed", n, "Use dir.read_file beneath host.files, or fs.read_path with host.anywhere.")
        if name == "write_host_file":
            self.fail("E204", "write_host_file is removed", n, "Use dir.write_file or dir.replace_file beneath host.files.")
        if name in HOST_FILE_INTRINSICS or name in HOST_NETWORK_GRANT_INTRINSICS or name == HOST_NETWORK_LISTEN or name in HOST_NETWORK_SERVE:
            return self.host_file_call(name, args, n)
        if name in {"write_stdout","write_stderr"}:
            in_core = self.current is not None and bool(self.current.attrs.get("core_module"))
            if not in_core:
                self.fail("E204", f"{name} is reserved to core.* modules", n,
                          "Use io.write_all from core:io, or io.write_stream with the host.stdout Stream." if name == "write_stdout" else "Use io.write_stream with the host.stderr Stream.")
            if len(args)!=1: self.fail("E108",f"{name} expects one byte array, slice, or buffer",n)
            self.expect_type(Ty("slice",Ty("u8")),self.expr(args[0], readonly_slice=True),args[0])
            return Ty("error",VOID)
        if name == "view":
            if len(args) != 1: self.fail("E108", "view expects one array, buffer, view, or str", n)
            ty = self.read_through(args[0], self.expr(args[0], readonly_slice=True), owning=True)
            # A str view borrows the immutable UTF-8 bytes without copying them.
            # Views are never writable through let bindings, and a str is not a
            # mutable place, so no write can reach the read-only data.
            if ty.name == "str": return _BYTE_VIEW
            if ty.name not in {"array", "buffer", "slice"}: self.fail("E103", "view requires array-like storage", n)
            if self.argument_field_path(args[0]): args[0].attrs["field_place"] = True
            self.require_viewable(ty, n)
            return Ty("slice", ty.elem)
        if name in {"slab_push", "slab_clear"}:
            if len(args) != (2 if name == "slab_push" else 1):
                self.fail("E108", f"{name} expects a mutable slab" + (" and an item" if name == "slab_push" else ""), n)
            target = args[0]
            if target.kind != "prefix" or target.value != "mut":
                self.missing_storage_mut(name, "slab", target)
            place = target.children[0]
            ty = self.expr(place, projection_base=True)
            self.check_projection(place, ty, owning_ok=True)
            if not is_slab(ty):
                self.fail("E247", f"{name} requires a Slab", place)
            self.mutable(place, owning_ok=True)
            if name == "slab_clear":
                return VOID
            self.expect_data(ty.elem, args[1])
            self.check_as(ty.elem, args[1])
            self.mark_settled_read(args[1], ty.elem, self.shared_roots(place), n, [(place, ty)])  # as for buffer.push
            return Ty("error", id_type(ty.elem))
        if name == "id_index":
            if len(args) != 1:
                self.fail("E108", "id_index expects one Id", n)
            if not is_id(self.value_expr(args[0])):
                self.fail("E248", "id_index requires an Id", args[0])
            # An Id has the u32 layout, so every backend lowers this as a widening cast.
            n.kind, n.value, n.children = "cast", None, [args[0]]
            n.attrs["type"] = Ty("usize"); n.attrs["id_index"] = True
            return Ty("usize")
        if name == "buffer.capacity":
            if len(args) != 1:
                self.fail("E108", "buffer.capacity expects one buffer", n)
            ty = self.read_through(args[0], self.expr(args[0], projection_base=True), owning=True)
            if is_slab(ty): self.fail("E247", "buffer.capacity requires a Buffer: a Slab reports only its len", args[0])
            if ty.name != "buffer" or self.buffer_element_kind(ty.elem, site=args[0]) not in {"owning", "copy", "dependent"}:
                self.fail("E122", "buffer.capacity requires a buffer with copyable or eligible owning elements", args[0])
            return Ty("usize")
        if name in BUFFER_MUTATION_INTRINSICS:
            arity, description = {
                "buffer.push": (2, "a mutable buffer and an item"),
                "buffer.pop": (1, "one mutable buffer"),
                "buffer.grow": (2, "a mutable buffer and a minimum capacity"),
                "buffer.append": (2, "a mutable buffer and a slice of its elements"),
                "buffer.extend": (3, "a mutable buffer, a count, and the value of the new elements"),
                "buffer.truncate": (2, "a mutable buffer and the number of elements to keep"),
                "buffer.replace": (3, "a mutable buffer, an index, and an item"),
                "buffer.swap_remove": (2, "a mutable buffer and an index"),
                "buffer.swap": (3, "a mutable buffer and two indices"),
            }[name]
            if len(args) != arity:
                self.fail("E108", f"{name} expects {description}", n)
            target = args[0]
            if target.kind != "prefix" or target.value != "mut":
                self.missing_storage_mut(name, "buffer", target)
            place = target.children[0]
            ty = self.expr(place, projection_base=True)
            self.check_projection(place, ty, owning_ok=True)
            if ty.name != "buffer" or self.buffer_element_kind(ty.elem, site=place) not in {"owning", "copy", "dependent"}:
                self.fail("E122", f"{name} requires a buffer with copyable or eligible owning elements", place)
            if is_slab(ty):
                self.fail("E247", f"{name} requires a Buffer: a Slab is append-only", place)
            self.mutable(place, owning_ok=True)
            if self.argument_field_path(place): place.attrs["field_place"] = True
            if name == "buffer.pop":
                return Ty("error", ty.elem)
            argument = args[1]
            if name in {"buffer.append", "buffer.extend", "buffer.truncate"} and self.buffer_element_kind(ty.elem, site=place) != "copy":
                self.fail("E122", f"{name} requires a buffer with copyable elements", place,
                          "Remove owning elements one by one with buffer.pop." if name == "buffer.truncate" else "")
            if name == "buffer.append":
                self.expect_type(Ty("slice", ty.elem), self.expr(argument, readonly_slice=True), argument)
                return Ty("error", VOID)
            expected = ty.elem if name == "buffer.push" else Ty("usize")
            self.expect_data(expected, argument)
            self.check_as(expected, argument)
            self.mark_settled_read(argument, expected, self.shared_roots(place), n,
                                   [(place, ty)] if name == "buffer.push" else ())
            if name == "buffer.swap":
                self.check_as(Ty("usize"), args[2])
                self.mark_settled_read(args[2], Ty("usize"), self.shared_roots(place))
                return VOID
            if name == "buffer.truncate": return VOID
            if name == "buffer.extend":
                self.expect_data(ty.elem, args[2])
                self.expect_type(ty.elem, self.expr(args[2]), args[2])
                self.mark_settled_read(args[2], ty.elem, self.shared_roots(place))
            if name in BUFFER_INDEXED_MUTATION_INTRINSICS:
                if name == "buffer.replace":
                    self.expect_data(ty.elem, args[2])
                    self.check_as(ty.elem, args[2])
                    self.mark_settled_read(args[2], ty.elem, self.shared_roots(place))
                return ty.elem
            return Ty("error", VOID)
        if name == "bytes_move":
            if len(args) != 4: self.fail("E108", "bytes_move expects a mutable []u8, a start, an end and a destination", n)
            self.read_into_view(name, args[0])
            lent = self.shared_roots(args[0].children[0])
            for position in args[1:]:
                self.check_as(Ty("usize"), position)
                self.mark_settled_read(position, Ty("usize"), lent)
            return VOID
        if name == "identity_token":
            if args: self.fail("E108", "identity_token takes no arguments", n)
            return Ty("u64")
        if name == "__time_monotonic_ns":
            if args: self.fail("E108", "__time_monotonic_ns takes no arguments", n)
            return Ty("i64")
        if name == "__time_wall_ns":
            if args: self.fail("E108", "__time_wall_ns takes no arguments", n)
            return Ty("i64")
        if name == "__time_sleep_ns":
            if len(args) != 1: self.fail("E108", "__time_sleep_ns takes the nanoseconds to sleep", n)
            self.check_as(Ty("i64"), args[0])
            return VOID
        if name == "live_allocations":
            if args: self.fail("E108", "live_allocations takes no arguments", n)
            return Ty("usize")
        if name == "closure_env_address":
            # The address of element 0 of a closure environment buffer.
            if len(args) != 1: self.fail("E108", "closure_env_address expects one environment buffer", n)
            ty = self.read_through(args[0], self.expr(args[0], projection_base=True), owning=True)
            if ty.name != "buffer" or is_slab(ty): self.fail("E108", "closure_env_address requires a Buffer", args[0])
            return Ty(ENV_POINTER)
        if name == "closure_env_read":
            if "dyn_table" in n.attrs:
                # The generated record contains typed adapter references only.
                self.expr(args[0])
                return Ty(ENV_POINTER)
            if "dyn_receiver" in n.attrs:
                # The generated view maker erases a checked receiver loan.
                self.expect_type(Ty("ref", n.attrs["dyn_receiver"]), self.expr(args[0]), args[0])
                return Ty(ENV_POINTER)
            # A read-only view of the environment record at an EnvPtr; the
            # lowering names the record type, which it alone knows.
            if len(args) != 2 or args[1].kind != "name" or args[1].value not in self.records:
                self.fail("E108", "closure_env_read expects an EnvPtr and an environment record type", n)
            self.expect_type(Ty(ENV_POINTER), self.expr(args[0]), args[0])
            return Ty("ref", Ty(args[1].value))
        if name in INT_TYPE_INTRINSICS:
            operand = args[0] if len(args) == 1 else None
            if operand is None or operand.kind != "name" or operand.value not in LANGUAGE_INTEGERS:
                self.fail("E380", f"{name} expects one integer type", operand or n,
                          f"It accepts {', '.join(sorted(LANGUAGE_INTEGERS))}.")
            ty = Ty(operand.value)
            low, high = INTEGER_RANGES[ty.name]
            # Like a named constant, the literal has the type that is written, not that of its place.
            typed = {"resolved": ty, "constant_type": ty}
            if name == "int.max_value" or low == 0:
                n.kind, n.value, n.children = "literal", high if name == "int.max_value" else 0, []
                n.attrs.update(typed)
            else:
                n.kind, n.value, n.children = "prefix", "-", [Node("literal", n.token, -low, attrs=typed)]
                n.attrs["resolved"] = ty
            n.attrs["named_limit"] = name
            return ty
        if name == "int.convert":
            # The conversion that reports a value outside the target instead of trapping as `as` does.
            if len(args) != 2: self.fail("E108", f"{name} expects an integer type and a value", n)
            target = args[0].value if args[0].kind == "name" else None
            if target not in LANGUAGE_INTEGERS and target not in self.generics:
                self.fail("E380", f"{name} expects an integer type and an integer", args[0],
                          f"It accepts {', '.join(sorted(LANGUAGE_INTEGERS))}.")
            source = self.value_expr(args[1])
            self.number_operand(source, args[1], name)
            if target in self.generics: self.number_operand(Ty(target), args[0], name)
            if source.name not in LANGUAGE_INTEGERS and source.name not in self.generics:
                self.fail("E380", f"{name} is not defined for {source}", args[1],
                          f"It accepts {', '.join(sorted(LANGUAGE_INTEGERS))}.")
            return Ty("error", Ty(target))
        if name == "int.truncate":
            if len(args) != 2: self.fail("E108", f"{name} expects an integer type and a value", n)
            target = args[0].value if args[0].kind == "name" else None
            source = self.value_expr(args[1])
            self.number_operand(source, args[1], name)
            if target in self.generics: self.number_operand(Ty(target), args[0], name)
            for ty, at in ((target, args[0]), (source.name, args[1])):
                if ty not in LANGUAGE_INTEGERS and ty not in self.generics:
                    self.fail("E380", f"{name} expects an integer type and an integer", at,
                              f"It accepts {', '.join(sorted(LANGUAGE_INTEGERS))}.")
            if {target, source.name} <= LANGUAGE_INTEGERS and INTEGER_TYPES[target].bits > INTEGER_TYPES[source.name].bits:
                self.fail("E380", f"{name}: {target} is wider than {source}", args[0], "Use `as` to widen a value.")
            return Ty(target)
        if name in INT_WIDE_INTRINSICS:
            arity = 3 if name == "int.add_carry" else 2
            if len(args) != arity: self.fail("E108", f"{name} expects {arity} operands", n)
            ty = self.value_expr(args[0])
            if ty.name not in {"u32", "u64"}:
                self.fail("E380", f"{name} is not defined for {ty}", args[0], "It accepts u32, u64.")
            self.check_as(ty, args[1])
            if name == "int.add_carry": self.expect_type(BOOL, self.value_expr(args[2]), args[2])
            return self.wide_record("Carry" if name == "int.add_carry" else "Wide", ty)
        if name in NUMERIC_INTRINSICS:
            arity = 2 if name in INT_BINARY_INTRINSICS else 1
            if len(args) != arity: self.fail("E108", f"{name} expects {arity} operand{'s' if arity > 1 else ''}", n)
            ty = self.value_expr(args[0])
            self.number_operand(ty, args[0], name)
            if ty.name in self.generics and name not in FLOAT_INTRINSICS:
                # Checked again for each concrete type.
                for arg in args[1:]: self.check_as(ty, arg)
                return Ty("error", ty) if name in INT_CHECKED_INTRINSICS else ty
            domain = {"f32", "f64"} if name in FLOAT_INTRINSICS else LANGUAGE_INTEGERS
            if ty.name not in domain:
                self.fail("E380", f"{name} is not defined for {ty}", args[0],
                          f"It accepts {', '.join(sorted(domain))}.")
            if name == "int.byte_swap" and INTEGER_TYPES[ty.name].bits == 8:
                self.fail("E380", f"{name} of {ty} would do nothing", args[0], "It swaps the bytes of a type of 16 bits or more.")
            for arg in args[1:]: self.check_as(ty, arg)
            if name in TRAPPING_NUMERIC_INTRINSICS:
                operand = args[1]
                constant = operand.value if operand.kind == "literal" and type(operand.value) is int else (
                    -operand.children[0].value if operand.kind == "prefix" and operand.value == "-"
                    and operand.children[0].kind == "literal" and type(operand.children[0].value) is int else None)
                bits = INTEGER_TYPES[ty.name].bits
                if constant is not None and name in INT_COUNT_INTRINSICS and not 0 <= constant < bits:
                    self.fail("E382", f"{name} with count {constant} always traps", operand, f"The count must be in 0..{bits - 1}.")
                if constant == 0 and name in INT_DIVISION_INTRINSICS:
                    self.fail("E382", f"{name} by zero always traps", operand)
            if name in INT_CHECKED_INTRINSICS: return Ty("error", ty)
            return ty
        if name in {"f64_to_bits", "f32_to_bits"}:
            # The IEEE 754 bit pattern, unchanged; NaN payloads are kept.
            source, bits = ("f64", "u64") if name == "f64_to_bits" else ("f32", "u32")
            if len(args) != 1: self.fail("E108", f"{name} expects one {source} operand", n)
            self.check_as(Ty(source), args[0])
            return Ty(bits)
        if name in {"f64_from_bits", "f32_from_bits"}:
            # The float with this IEEE 754 bit pattern; every pattern is a value, so it never fails.
            bits, target = ("u64", "f64") if name == "f64_from_bits" else ("u32", "f32")
            if len(args) != 1: self.fail("E108", f"{name} expects one {bits} operand", n)
            self.check_as(Ty(bits), args[0])
            return Ty(target)
        if name == "bytes_find":
            if len(args) != 3: self.fail("E108", "bytes_find expects a []u8 slice, a byte and a start", n)
            if self.value_expr(args[0]) != Ty("slice", Ty("u8")): self.fail("E108", "bytes_find expects a []u8 slice", args[0])
            for arg, want in zip(args[1:], (Ty("u8"), Ty("usize"))): self.expect_type(want, self.value_expr(arg), arg)
            return Ty("usize")
        if name in {"load_little_endian", "store_little_endian"}:
            # The primitives of core:bytes read and write: the bytes, the type, the offset, and the value to write.
            count = 3 if name == "load_little_endian" else 4
            if len(args) != count: self.fail("E108", f"{name} expects {count} operands", n)
            target = args[1].value if args[1].kind == "name" else None
            if target in self.generics: self.number_operand(Ty(target), args[1], name)
            if target not in self.generics and (target not in LANGUAGE_INTEGERS or INTEGER_TYPES[target].bits == 8):
                hint = ("A single byte is an element: data[at]." if target in LANGUAGE_INTEGERS else
                        "Choose an integer field such as u16 or i32 and encode the value explicitly.")
                self.fail("E380", f"{target or 'this'} is not an integer of 16, 32 or 64 bits", args[1], hint)
            lent = None
            if name == "store_little_endian":
                self.read_into_view(name, args[0])
                lent = self.shared_roots(args[0].children[0])
            elif self.value_expr(args[0]) != Ty("slice", Ty("u8")):
                self.fail("E108", f"{name} expects a []u8 slice", args[0])
            for arg, want in zip(args[2:], (Ty("usize"), Ty(target))):
                self.check_as(want, arg)
                if lent is not None: self.mark_settled_read(arg, want, lent)
            return VOID if name == "store_little_endian" else Ty(target)
        if name in {"print", "assert", "assert_equal", "fail"}:
            types = []
            for a in args:
                if types and name == "assert_equal": self.expect_data(types[0], a)
                types.append(self.read_through(a, self.read_operand(a) if name == "assert_equal" else self.expr(a)))
            if any(borrowed_type(t) for t in types):
                self.fail('E172', 'Inspect a borrowed result before formatting or comparing it', n)
            if name == "assert_equal" and len(args) == 2:
                from crank_lang.frontend.simd import check_binary, shape_of
                if any(shape_of(self, ty) for ty in types):
                    comparison = Node("binary", n.token, "==", args)
                    check_binary(self, comparison, *types)
                    comparison.attrs["resolved"] = BOOL
                    n.children = [Node("name", n.token, "assert"), comparison]
                    n.attrs["callee"] = "assert"
                    return VOID
            if name in {"print", "assert_equal"}:
                if self.distinct:
                    from crank_lang.frontend.distinct_types import mentions
                    for arg, ty in zip(args, types):
                        if mentions(self, ty):
                            self.fail("E405", f"Cannot {name} a value of distinct type {self.type_name(ty)}", arg,
                                      "Unwrap it in its declaring module, or print a value derived from it.")
                for arg, ty in zip(args, types):
                    hidden = self.exposes_private(ty)
                    if hidden:
                        self.fail(self.private_code(hidden), "Cannot print or compare values that expose another module's private fields", arg)
            if name == "print":
                for arg, ty in zip(args, types):
                    if is_id(ty): self.fail("E249", "An Id is not a number: print id_index(id)", arg)
                    self.reject_token(ty, arg)
                    if not self.printable(ty):
                        self.fail("E193", f"Cannot print {ty}; every field and variant payload must be printable", arg,
                                  "Handle error unions with try/catch, or match the enum and print its handled payload.")
                    self.collect_float_widths(ty, self.printed_float_widths)
                return VOID
            if name == "assert" and len(args) == 1: self.expect_type(BOOL, types[0], args[0]); return VOID
            if name == "assert_equal" and len(args) == 2:
                types = self.match_text(args[0], types[0], args[1], types[1])
                if any(self.contains_owning_buffer(ty, include_byte_builder=True) for ty in types):
                    self.fail("E122", "Cannot compare values containing ByteBuilder or owning buffer elements", n)
                left, right = types
                if left.name in self.records: self.reject_reference_comparison(left, n)
                if left.name != right.name and left.name in _VIEWED_NAMES and right.name in _VIEWED_NAMES:
                    # As with ==, storage of different kinds compares element by element.
                    left, right = left.elem, right.elem
                self.expect_type(left, right, args[1]); return VOID
            if name == "fail" and len(args) == 1:
                if self.ret.name != "error" or self.in_fallible_test():
                    self.fail("E151", "fail requires an error-returning function", n, "In a test, use assert or a try that fails." if self.current.kind == "test" else "")
                if types[0] != self.ret.size:
                    from crank_lang.frontend.error_handlers import convert_fail
                    convert_fail(self, n, args[0], types[0])
                return self.ret
            self.fail("E108", f"Invalid arguments to {name}", n)
        if not fn:
            if name == "dyn":
                self.fail("E171", "Create a borrowed trait view at a dyn parameter or in a let binding typed ref dyn Trait", n)
            import difflib  # only a failed lookup needs suggestions
            hint = difflib.get_close_matches(name, list(self.functions), n=1)
            if name in {"wrapping_add", "wrapping_mul"}: self.fail("E384", f"{name} is spelled int.{name}", n)
            if name == "sqrt":
                self.fail("E384", "sqrt is spelled float.sqrt", n,
                          "float.sqrt of a number below zero is NaN and does not trap. Test x < 0.0 first where that is a mistake.")
            if name == "[]": self.fail("E130", "Type values are only supported as comptime call arguments", n)
            self.fail("E101", f"Unknown function {name}", n, f"Did you mean {hint[0]}?" if hint else "")
        return self.declared_call(n, name, fn, args, source_args, expected, success)

    def declared_call(self, n, name, fn, args, source_args, expected, success):
        if self.index_sink is not None:
            self.index_sink.reference(n.children[0].token, name, fn, None)
        if fn.attrs.get("dyn_return") and not n.attrs.get("dyn_local"):
            self.fail("E171", "Bind a borrowed trait result to an annotated ref dyn local", n)
        if source_args is None: source_args = args
        if fn.attrs.get("instance_checked"):
            from crank_lang.frontend.traits import instance_call
            name, fn, args = instance_call(self, n, fn, args)
        if fn.attrs.get("foreign") and not self.unsafe_depth:
            self.fail("E211", f"Foreign call {name} requires a lexical unsafe block", n)
        if fn.attrs.get("foreign"): self.unsafe_operations += 1
        cap = fn.attrs["using"]
        if cap and cap not in self.caps: self.fail("E140", f"Call to {name} requires using {cap}", n, f"Declare using {cap} or bind it with a with block.")
        if cap and "context" in self.active_iteration:
            self.fail("E112", "Capability call overlaps mutable iteration of a context field", n)
        params = fn.attrs["params"]
        unbound = None
        if len(params) != len(args):
            expected = self.fallible_expected(expected, success, fn.attrs["return"])
            # G1.1: a call passes every comptime argument or none of them.
            schedule = self._inference_schedule(fn, params, args)
            if schedule is None: self.argument_count_error(fn, args, n)
            pairs, early, comptime_names = schedule
            unbound, sources = set(comptime_names), {}
        else: pairs = zip(params, args)
        if fn.attrs.get("base_atomic") and not self.same_module(fn):
            if unbound is None: self.check_atomic_orders(fn, params, args)
            else: self.check_atomic_orders(fn, [p for p, _ in pairs], [a for _, a in pairs])
        if self.dyn_views and fn.attrs.get("dyn_params"):
            from crank_lang.frontend.dyn_views import arguments
            arguments(self, fn, args)
        mapping = {}
        # Only a pair with a mutable argument can overlap. Nested calls still
        # check their own arguments, and every call records places for origins.
        remaining_mut = 0
        if len(args) > 1:
            for p in params:
                if p.attrs.get("mutable"): remaining_mut += 1
        check_overlap = remaining_mut != 0
        if check_overlap:
            accesses, lenders, lent = {}, [], set()
        for p, arg in pairs:
            if p.attrs["comptime"]:
                if p.attrs["type"] == _USIZE:
                    value = affine.expression(arg,self.integer_params)
                    if not value.terms: affine.concrete(value,arg.token)
                    elif not (affine.proves(value,self.assumptions,self.integer_params) and affine.proves(affine.Affine(affine.MAX_VALUE).combine(value,-1,arg.token),self.assumptions,self.integer_params)):
                        self.fail("E181", "Cannot prove compile-time argument is within 0..2147483647; add a where constraint",arg)
                    mapping[p.value] = value
                    continue
                argument_type = type_operand(arg, parameters=self.generics, types=self._named_types)
                if mentions_arena(argument_type): self.fail("E172", "Allocation authorities cannot be compile-time type arguments", arg)
                self.data.check_argument(argument_type, self.generics, arg)
                argument_type = self.resolve_data_type(argument_type, arg)
                # The concrete copy is checked again, so a view is refused wherever its body would store it.
                self.valid_type(argument_type, arg, allow_slice=True)
                if fn.attrs.get("base_atomic") and not self.same_module(fn) \
                        and not cell_element(argument_type) and argument_type.name not in self.generics \
                        and argument_type not in self.data.invalid_cells:
                    self.fail("E760", f"atomic.AtomicCell({argument_type}) is not allowed", arg,
                              "A cell holds bool, an integer, f32 or f64.")
                arg.attrs["comptime_type"] = argument_type
                mapping[p.value] = argument_type
                if fn.attrs.get("bounds"):
                    from crank_lang.frontend.traits import bind_associated, check_bound
                    check_bound(self, fn, p, argument_type, arg)
                    bind_associated(self, fn, p.value, argument_type, mapping, arg)
                continue
            explicit = arg.kind == "prefix" and arg.value == "mut"
            actual = arg.children[0] if explicit else arg
            if p.attrs["mutable"] != explicit:
                if explicit and self.index_sink is not None and any(item is arg for item in source_args):
                    self.index_sink.excess_mut(arg.token, fn, p)
                self.fail("E111", f"Parameter {p.value} {'requires' if p.attrs['mutable'] else 'does not accept'} an explicit mut argument", arg,
                          self.argument_mode_hint(fn, p, source_args, arg))
            declared = p.attrs["type"]
            mentioned = None
            pending = untyped = False
            if unbound is not None:
                # The schedule already classified every source argument.
                # A mut prefix, however, schedules the outer argument while
                # inference asks about the place beneath it.
                untyped = _untyped_argument(p, actual) if explicit else early <= 0
                early -= 1
                if unbound and expected is not None and untyped:
                    self.infer_result(fn, expected, mapping, unbound, sources, n)
                    expected = None
                mentioned = self._declared_mentions(declared, comptime_names)
                pending = not mentioned.isdisjoint(unbound)
            # A bare name with no bindings cannot change. Applied types
            # still need substitution to resolve and sync their records.
            want = declared
            if not pending and (mapping or declared.elem is not None or declared.size is not None
                                or declared.args or declared.name == "@simd.Vector"):
                want = self.substitute(declared, mapping)
            readonly = p.attrs.get("readonly", False)
            if pending and untyped:
                self.untyped_argument_error(fn, name, p, arg, actual, unbound, sources)
            if not pending: self.expect_data(want, actual)
            if readonly:
                got = self.read_through(actual, self.expr(actual, projection_base=True), owning=True)
                if not pending and self.owns_value(want): self.borrow_place(actual)
            elif explicit:
                # A call-scoped mut place may project through owning elements; the
                # callee gets a borrowed reference and no owner can escape the call.
                got = self.expr(actual, projection_base=True)
                self.check_projection(actual, got, owning_ok=True)
            elif fn.attrs.get("foreign"):
                # A foreign argument is a pointer operand: c.null and c.function_of
                # lower to one C expression in the call, with no storage.
                self.pointer_operand += 1
                try: got = self.expr(actual, readonly_slice=want.name == "slice")
                finally: self.pointer_operand -= 1
            else:
                got = self.typed_constant(actual, want) or self.expr(actual, readonly_slice=want.name == "slice")
            if mentioned and not untyped:
                self.infer_comptime(declared, got, mapping, unbound, sources, (p.value, got), name, arg, fn)
            if pending:
                missing = mentioned & unbound
                if missing:
                    hint = f"Argument {p.value} has type {self.type_display(got)}, which does not match {want} exactly; write the comptime arguments."
                    storage = self.slice_storage_hint(fn, name, p, want, got, actual, explicit, missing)
                    if storage is None:
                        self.fail("E360", f"Comptime parameter {min(missing)} of {self.function_display(name)} is not determined by the call's arguments", arg, hint)
                    raise Fault("E360", f"Comptime parameter {min(missing)} of {self.function_display(name)} is not determined by the call's arguments", arg.token,
                                f"{hint} {storage}", notes=((f"Parameter {p.value} is declared here as {want}", p.token),))
                want = self.substitute(want, mapping)
                if readonly and self.owns_value(want): self.borrow_place(actual)
            injected = explicit and got.name in ALLOCATOR_TYPES and want == Ty("Allocator")
            if injected:
                if actual.kind != "name": self.fail("E172", "Allocator injection requires a direct mutable provider name", actual)
                arg.attrs["allocator_provider_type"] = got
                n.attrs.setdefault("allocator_injections", {})[params.index(p)] = got
            else: self.expect_type(want, got, actual)
            readonly_place = readonly and actual.kind in {"name", "member", "index", "enum_borrow", "deref"}
            if (explicit or readonly_place) and not injected and want.name != "slice" and not self.compatible(got, want):
                self.fail("E103", "Mutable arguments require the parameter's storage type", actual,
                          "Construct an explicitly typed value before borrowing it mutably.")
            if explicit: self.mutable(actual, owning_ok=True)
            if explicit and cap and self.root(actual) == "context":
                self.fail("E112", "A mutable context field cannot also be accessed through a using capability in the same call", arg)
            path = self.argument_field_path(actual)
            if path: actual.attrs["field_place"] = True
            bounds = self.subslice_bounds(actual)
            if bounds: arg.attrs["subslice_span"] = True
            if not check_overlap: continue
            # After the last mutable parameter, reads can conflict only with
            # earlier loans. mentioned_roots includes every shared root plus
            # index operands, record fields and callees. A disjoint result
            # needs neither a second walk nor an entry for a future writer.
            trailing = not remaining_mut
            if trailing and not lent: continue
            settled = False
            if not explicit and not readonly and lent and not fn.attrs.get("foreign") and not arg.attrs.get("capture"):
                if lent.isdisjoint(self.mentioned_roots(arg)):
                    if trailing: continue
                else:
                    settled = self.mark_settled_read(arg, want, lent, n, lenders, mentions_lent=True)
                    if trailing and settled: continue
            roots = self.shared_roots(actual)
            previous = accesses.keys() if explicit else lent
            possible_overlap = not settled and not previous.isdisjoint(roots)
            if explicit:
                lenders.append((actual, VOID if injected else want))
                lent.update(roots)
                remaining_mut -= 1
            if possible_overlap: root = self.root(actual)
            for r in self.report_order(actual, roots) if possible_overlap else ():
                here = bounds if bounds and r == bounds[0] else None
                for old_place, old_path, was_mut, span, taken in accesses.get(r, ()):
                    if not (explicit or was_mut): continue
                    # Two fields of one record, also where r is what its views borrow (lent_apart).
                    if self.root(old_place) == root and self.paths_disjoint(path, old_path): continue
                    if self.shown_apart(actual, old_place, r): continue
                    # An inner call that made a new plain value is over: nothing of it stays in use.
                    if not was_mut and taken is not None and self.made_plain(old_place, taken): continue
                    if here and span and disjoint_spans(here, span, self.active_slice_orders()):
                        # origins.py reads this to keep the storage check range-precise too.
                        arg.attrs["disjoint_subslice"] = True
                        continue
                    midpoint = self.midpoint_hint(old_place, actual) if explicit and was_mut else None
                    self.fail("E112", f"Overlapping access to {r!r} in call to {name}", arg,
                              midpoint if midpoint
                              else "Make an explicit value copy before the call." if explicit and was_mut
                              else KEPT_VIEW if self.shows(actual) or not explicit and self.shows(old_place)
                              else "Bind the value with let before the call.")
            if trailing: continue
            taken = None if explicit or readonly else want
            for r in roots:
                span = bounds if bounds and r == bounds[0] else None
                accesses.setdefault(r, []).append((actual, path, explicit, span, taken))
        if unbound: self.infer_result(fn, expected, mapping, unbound, sources, n)
        if unbound is not None: self.rewrite_inferred_call(n, name, params, args, mapping, unbound)
        if constraints := fn.attrs.get("constraints"):
            integer_names = {p.value for p in params if p.attrs["comptime"] and p.attrs["type"] == _USIZE}
            for condition in affine.constraints(constraints, integer_names):
                required = condition.substitute(mapping,n.token)
                if not affine.proves(required,self.assumptions,self.integer_params):
                    arguments = ", ".join(f"{key} = {value}" for key,value in mapping.items())
                    declaration = ", ".join(affine.describe(c) for c in constraints)
                    self.fail("E182", f"Cannot prove compile-time requirements for {name} with {arguments}", n,
                              f"Required: {declaration}. Supply valid arguments or strengthen the caller's where constraints.")
        if mapping and self.distinct: self.generic_calls.setdefault(self.current.value, []).append((name, mapping, n))
        if mapping: self.instances.add((name, tuple(str(mapping.get(p.value, "")) for p in params if p.attrs["comptime"])))
        result = fn.attrs["return"]
        if not mapping and result.elem is None and result.size is None and not result.args and result.name != "@simd.Vector":
            return result
        return self.substitute(result, mapping)
    def host_file_call(self, name, args, n):
        """Core-only host I/O primitives return host statuses (HOST-ABI.md).
        Core wrappers check the capability and translate the result into
        their respective error enums."""
        if not (self.current is not None and self.current.attrs.get("core_module")):
            self.fail("E204", f"{name} is reserved to core.* modules", n, "Use core.fs, core.io or core.random with a host capability.")
        if name == HOST_NETWORK_LISTEN:
            if len(args) != 1: self.fail("E108", f"{name} expects 1 argument", n)
            self.check_as(Ty("i32"), args[0])
            return Ty("i32")
        if name in HOST_NETWORK_SERVE:
            return self.host_serve_call(name, args, n)
        if name in HOST_NETWORK_GRANT_INTRINSICS:
            arity = 2 if name.endswith(("_read", "_write", "_wait")) else 1
            if len(args) != arity:
                self.fail("E108", f"{name} expects {arity} arguments", n)
            self.check_as(Ty("i32"), args[0])
            if name.endswith("_wait"):
                self.check_as(Ty("i32"), args[1])
            if name.endswith("_read"):
                return self.read_into_view(name, args[1])
            if name.endswith("_write"):
                self.expect_type(Ty("slice", Ty("u8")), self.expr(args[1], readonly_slice=True), args[1])
            return Ty("i32")
        if name in HOST_CANCELLABLE_IO:
            if not args: self.fail("E108", f"{name} requires a cancellation token", n)
            self.host_file_call(HOST_CANCELLABLE_IO[name], args[:-1], n)
            self.check_as(TASK_CANCEL, args[-1])
            return Ty("i32")
        if name == "host_process_pipeline":
            if len(args) != 4: self.fail("E108", f"{name} expects 4 arguments", n)
            for arg in args[:3]:
                self.expect_type(Ty("slice", Ty("u8")), self.expr(arg, readonly_slice=True), arg)
            return self.read_into_view(name, args[3])
        arity = {"host_process_stop": 1, "host_process_wait_any": 1, "host_net_take": 0, "host_net_close": 1, "host_net_read": 1, "host_net_write": 1,
                 "host_file_writeback": 3, "host_file_sync_data": 1,
                 "host_file_close": 1, "host_process_close": 1, "host_process_inherit": 1, "host_file_sync": 1, "host_file_size": 1, "host_file_kind": 1, "host_stdin_read": 1, "host_random_fill": 1, "host_dir_create": 3, "host_dir_change": 3,
                 "host_dir_rename": 3, "host_file_read_at": 3}.get(name, 2)
        if len(args) != arity: self.fail("E108", f"{name} expects {arity} argument{'s' if arity != 1 else ''}", n)
        if name in {"host_net_read_cancel", "host_net_write_cancel"}:
            if name == "host_net_read_cancel":
                self.read_into_view(name, args[0])
            else:
                self.expect_type(Ty("slice", Ty("u8")), self.expr(args[0], readonly_slice=True), args[0])
            self.check_as(TASK_CANCEL, args[1])
            return Ty("i32")
        if name in {"host_stdin_read", "host_random_fill", "host_net_read", "host_process_stop", "host_process_wait_any"}: return self.read_into_view(name, args[0])
        # The program and its arguments, each ended by a zero byte; the two handles of its captured output.
        if name in {"host_process_run", "host_process_start"}:
            self.expect_type(Ty("slice", Ty("u8")), self.expr(args[0], readonly_slice=True), args[0])
            return self.read_into_view(name, args[1])
        if name in {"host_file_modified_ns", "host_file_read", "host_file_read_at", "host_dir_list", "host_process_read"}:
            self.check_as(Ty("i32"), args[0])
            if name == "host_file_read_at": self.check_as(Ty("u64"), args[2])
            return self.read_into_view(name, args[1])
        if name == "host_file_writeback":
            self.check_as(Ty("i32"), args[0])
            self.check_as(Ty("u64"), args[1])
            self.check_as(Ty("u64"), args[2])
            return Ty("i32")
        # The size of an open file, or a negative status; the size to cut or grow one to.
        if name in {"host_file_size", "host_file_truncate"}:
            self.check_as(Ty("i32"), args[0])
            if name == "host_file_size": return Ty("i64")
            self.check_as(Ty("u64"), args[1])
            return Ty("i32")
        # The places of the []u8 arguments; the others are i32.
        texts = {"host_net_write": {0}, "host_path_open": {0}, "host_process_inherit": {0}, "host_dir_rename": {1, 2}}.get(name, {1})
        for index, arg in enumerate(args):
            if index in texts: self.expect_type(Ty("slice", Ty("u8")), self.expr(arg, readonly_slice=True), arg)
            else: self.check_as(Ty("i32"), arg)
        return Ty("i32")
    def host_serve_call(self, name, args, n):
        """The operations of core/server.crk; the table is the program's own memory (runtime/c/c_server_runtime.h).

        host_net_serve(operation, mut table, name, value) -> i64
        host_net_serve_read(operation, table, name, mut into) -> i32
        host_net_serve_write(table, name, data) -> i32"""
        words, bytes_ = Ty("slice", Ty("u64")), Ty("slice", Ty("u8"))
        arity = 3 if name == "host_net_serve_write" else 4
        if len(args) != arity: self.fail("E108", f"{name} expects {arity} arguments", n)
        if arity == 4: self.check_as(Ty("i32"), args[0])
        table, peer, last = args[-3:]
        self.check_as(Ty("u64"), peer)
        if name == "host_net_serve":
            if table.kind != "prefix" or table.value != "mut": self.fail("E111", f"{name} requires an explicit mut []u64 argument", table)
            self.expect_type(words, self.expr(table.children[0]), table)
            self.mutable(table.children[0])
            self.check_as(Ty("i64"), last)
            return Ty("i64")
        self.expect_type(words, self.expr(table, readonly_slice=True), table)
        if name == "host_net_serve_read": return self.read_into_view(name, last)
        self.expect_type(bytes_, self.expr(last, readonly_slice=True), last)
        return Ty("i32")
    def read_into_view(self, name, target):
        if target.kind != "prefix" or target.value != "mut":
            self.fail("E111", f"{name} requires an explicit mut []u8 argument", target)
        place = target.children[0]
        self.expect_type(Ty("slice", Ty("u8")), self.expr(place), place)
        self.mutable(place)
        return Ty("i32")

    def trait_argument_count_error(self, callee, args, call, diagnostic):
        """Recover the written signature after dispatch inserted type arguments.
        A missing receiver-method operand can make an inserted type look like a
        value to generic inference. Only translate errors at this call itself.
        """
        if diagnostic.token is not call.token and diagnostic.token is not callee.token: return
        if not call.children or call.children[0] is callee or callee.children[0].kind != "name": return
        tag = (callee.children[0].value, callee.value)
        declaration = self.trait_dispatch.get(tag)
        if declaration is None: return
        params = declaration.attrs["params"]
        # Associated functions take an explicit Self. Receiver calls infer it.
        if not declaration.attrs.get("trait_associated"):
            params = params[1:]
        if len(args) != len(params):
            self.report_argument_count(self.function_display(".".join(tag)), declaration, params, args, call)

    def argument_count_error(self, fn, args, call):
        """Show the two call forms only when the caller can omit comptime arguments."""
        params = fn.attrs["params"]
        # Trait dispatch can insert hidden type operands before checking the call.
        if fn.attrs.get("trait_dispatch") or fn.attrs.get("trait_impl"):
            self.fail("E108", f"{fn.value} expects {len(params)} arguments, found {len(args)}", call)
        infer = not fn.attrs.get("foreign") and not fn.attrs.get("instance_checked")
        self.report_argument_count(self.function_display(fn.value), fn, params, args, call, infer)

    @staticmethod
    def report_argument_count(name, fn, params, args, call, infer=False):
        expected = f"{len(params)} argument" + ("" if len(params) == 1 else "s")
        comptime = [p.value for p in params if p.attrs["comptime"]]
        hint = ""
        if comptime and infer:
            expected += f" ({len(params) - len(comptime)} with comptime inference)"
            if len(comptime) == 1:
                hint = f"Pass {comptime[0]} first or omit it when it can be inferred."
            else:
                hint = f"Pass all comptime arguments ({', '.join(comptime)}) or omit them together when they can be inferred."
        declaration = f"{name} declared here"
        if params:
            declaration += (" with parameter " if len(params) == 1 else " with parameters ") + ", ".join(p.value for p in params)
        notes = [(declaration, fn.token)]
        if len(args) > len(params):
            notes.append(("First extra argument", args[len(params)].token))
        raise Fault("E108", f"{name} expects {expected}, found {len(args)}", call.token, hint, notes=tuple(notes)) from None

    def missing_storage_mut(self, name, storage, target):
        hint = ""
        if target.kind == "name" and target.token.kind == "id" and target.value == target.token.text:
            hint = f"If the storage is writable, pass mut {target.value} as the first argument of {name}."
        self.fail("E111", f"{name} requires an explicit mut {storage} argument", target, hint)

    @staticmethod
    def argument_mode_hint(fn, param, args, arg):
        if fn.attrs.get("base_atomic") and not param.attrs["mutable"]:
            return "Every atomic operation takes the cell by ref; drop the mut."
        # Inference may visit literals last. Report the position in the source call.
        position = next((i for i, item in enumerate(args, 1) if item is arg), None)
        if position is None: return ""
        target = f"Argument {position} corresponds to parameter {param.value}."
        if param.attrs["mutable"]:
            return f"{target} Pass a writable place with mut."
        if param.attrs.get("readonly"):
            return f"{target} Use ref for this read-only borrow."
        return f"{target} Remove mut from this argument."

    def function_display(self, name):
        return re.sub(r"\bm\d+__", "", name)
    def type_display(self, ty):
        return self.data.display_type(ty, self.current)
    def inference_pairs(self, fn, params, args):
        schedule = self._inference_schedule(fn, params, args)
        return None if schedule is None else schedule[0]
    def _inference_schedule(self, fn, params, args):
        """Order runtime arguments and remember the boundary between typed and contextual arguments.

        Numeric literals bind nothing (G1.4), so they are checked after the arguments that can.
        Nor does Option.Some(x) without its type arguments, which takes them from the parameter.
        Neither does a string literal for a []T parameter: its []u8 comes from the parameter.
        """
        runtime, names = [], []
        for p in params:
            if p.attrs["comptime"]: names.append(p.value)
            else: runtime.append(p)
        if not names or len(runtime) != len(args) or fn.attrs.get("foreign"): return None
        pairs, late = [], []
        for pair in zip(runtime, args):
            (late if _untyped_argument(*pair) else pairs).append(pair)
        early = len(pairs)
        pairs.extend(late)
        return pairs, early, frozenset(names)
    def _declared_mentions(self, ty, names):
        # Only the declaration is shared. Each call still binds its own types
        # and detects conflicting evidence even after every name is bound.
        # Affine equality ignores cancelled symbols, so key by identity and
        # retain the type to prevent id reuse during this check.
        key = id(ty), names
        found = self._inference_mentions.get(key)
        if found is None:
            found = self._inference_mentions[key] = ty, frozenset(self.unbound_in(ty, names))
        return found[1]
    def unbound_in(self, ty, unbound):
        found, pending = set(), [ty]
        while pending:
            item = pending.pop()
            if item.name in unbound: found.add(item.name)
            elif "." in item.name and item.name.split(".", 1)[0] in unbound: found.add(item.name.split(".", 1)[0])
            if isinstance(item.size, affine.Affine): found |= item.size.symbols & unbound
            if item.elem is not None: pending.append(item.elem)
            pending.extend(item.args)
        return found
    def mentions_unbound(self, ty, unbound):
        return bool(self.unbound_in(ty, unbound))
    def untyped_argument_error(self, fn, name, p, arg, actual, unbound, sources):
        """Show which arguments already supplied a type before this literal was checked."""
        want = p.attrs["type"]
        missing = self.unbound_in(want, unbound)
        params = [q.value for q in fn.attrs["params"] if q.attrs["comptime"]]
        notes = [(f"Parameter {p.value} is declared here as {self.function_display(str(want))}", p.token)]
        for key in params:
            if key not in sources: continue
            (origin, _), value, site = sources[key]
            shown = self.type_display(value) if isinstance(value, Ty) else str(value)
            notes.append((f"From {origin}, {key} = {shown}", site.token))
        if "open_data" in actual.attrs:
            hint = "write the type arguments on the constructor"
        elif (_string_literal(actual) and want.name == "slice" and want.elem.name in missing
              and not p.attrs["mutable"] and not p.attrs.get("readonly")):
            hint = f"wrap the string literal in view(...) to infer {want.elem.name} as u8"
        elif _numeric_literal(actual) and want.name in missing:
            hint = "give the literal a type in a local binding"
        else:
            hint = ""
        explicit = (f"Pass {params[0]} first" if len(params) == 1 else
                    f"Pass all comptime arguments in order ({', '.join(params)})")
        hint = f"{explicit}, or {hint}." if hint else f"{explicit}."
        raise Fault("E360", f"Comptime parameter {min(missing)} of {self.function_display(name)} is not determined by the call's arguments",
                    arg.token, hint, notes=tuple(notes))
    def slice_storage_hint(self, fn, name, p, want, got, actual, explicit, missing):
        """What to write when an array or Buffer is passed where []T alone would bind T.

        Inference matches types exactly (G1.2), so the storage binds nothing. Its element
        type is still the T the user meant; name it and the two spellings that supply it.
        """
        element = want.elem
        if want.name != "slice" or element is None or element.elem is not None or element.args \
                or element.size is not None or element.name not in missing:
            return None
        if got.elem is None or not (got.name == "array" or got.name == "buffer" and got.size is None):
            return None
        parameter, shown = element.name, self.type_display(got.elem)
        comptime = [q.value for q in fn.attrs["params"] if q.attrs["comptime"]]
        call = self.function_display(name)
        written = f"{call}({shown}, ...)" if comptime == [parameter] else f"{parameter} = {shown} in {call}({', '.join(comptime)}, ...)"
        kind = "an array" if got.name == "array" else "a Buffer"
        reason = f"{parameter} is inferred only from a slice, and this argument is {kind} of {shown}."
        if explicit:
            # mut []T takes the storage itself: mut view(x) is E110.
            return f"{reason} Write {written}."
        place = actual.token.text if actual.kind == "name" else None
        view = f"view({place})" if place else "view(...) around the argument"
        return f"{reason} Pass {view} to infer {parameter}, or write {written}."
    def infer_result(self, fn, expected, mapping, unbound, sources, n):
        """Only complete missing arguments. Already bound arguments are checked
        against the result by the ordinary expression checker (including views)."""
        if expected is None or not unbound: return
        result = fn.attrs["return"]
        if expected.name == "error" and result.name != "error": expected = expected.elem
        if self.mentions_unbound(result, unbound):
            self.infer_comptime(result, expected, mapping, unbound, sources,
                               ("expected result", expected), fn.value, n, fn)
    def infer_comptime(self, declared, got, mapping, unbound, sources, source, name, arg, fn):
        """G1.2-G1.5: bind comptime parameters by exact structural match; no conversion, no solving."""
        def bind(parameter, value):
            if parameter in unbound:
                unbound.discard(parameter)
                mapping[parameter] = value
                sources[parameter] = (source, value, arg)
                if isinstance(value, Ty): self.bind_inferred_type(fn, parameter, value, mapping, arg)
            elif parameter in sources and mapping[parameter] != value:
                (first, first_type), first_value, origin = sources[parameter]
                show = lambda v: self.type_display(v) if isinstance(v, Ty) else str(v)
                second = source[0]
                hint = (f"From {first} ({show(first_type)}), {parameter} = {show(first_value)}. "
                        f"From {second} ({show(source[1])}), {parameter} = {show(value)}.")
                if first == second and arg.kind == "return" and origin.kind == "return" and origin is not arg:
                    evidence = f"Returns of callback {first}"
                    hint = (f"Use one result type for all returns. The earlier return gives {parameter} = {show(first_value)} "
                            f"and this return gives {parameter} = {show(value)}.")
                elif first == second and origin.kind == "closure":
                    evidence = f"Types in callback {first}"
                elif first == second:
                    subject = "The expected result" if first == "expected result" else f"Argument {first}"
                    self.fail("E361", f"{subject} of {self.function_display(name)} requires conflicting values for comptime parameter {parameter}", arg,
                              f"In {show(first_type)}, {parameter} would have to be both {show(first_value)} and {show(value)}.")
                elif "expected result" in (first, second):
                    argument = second if first == "expected result" else first
                    evidence = f"Argument {argument} and the expected result"
                else:
                    evidence = f"Arguments {first} and {second}"
                notes = ()
                if origin.token != arg.token:
                    notes = ((f"{parameter} was inferred as {show(first_value)} here", origin.token),)
                raise Fault("E361", f"{evidence} of {self.function_display(name)} determine different values for comptime parameter {parameter}", arg.token,
                            hint, notes=notes)
        if declared.elem is None and not declared.args and declared.size is None:
            if declared.name in unbound or declared.name in sources: bind(declared.name, got)
            return
        if declared.args:
            if got.args and got.name == declared.name: arguments = got.args
            else:
                template, arguments = self.data.applications.get(got.name, (None, ())) if got.elem is None else (None, ())
                if template != declared.name: return
            if len(arguments) == len(declared.args):
                for inner, actual in zip(declared.args, arguments):
                    self.infer_comptime(inner, actual, mapping, unbound, sources, source, name, arg, fn)
            return
        if declared.name == "@simd.Vector" and got.name in self.data.concrete:
            got = self.data.concrete[got.name].attrs.get("simd_shape", got)
        if declared.name != got.name or got.elem is None: return
        size = declared.size
        if declared.name in {"array", "@simd.Vector"}:
            if isinstance(size, affine.Affine) and size.constant == 0 and len(size.terms) == 1 and size.terms[0][1] == 1 \
                    and (size.terms[0][0] in unbound or size.terms[0][0] in sources):
                bind(size.terms[0][0], affine.as_affine(got.size))
        elif size != got.size: return
        self.infer_comptime(declared.elem, got.elem, mapping, unbound, sources, source, name, arg, fn)
    def bind_inferred_type(self, fn, parameter, value, mapping, arg):
        """The checks an explicit Type argument gets, run as soon as inference binds it,
        so later arguments see the associated types (T.Item) it fixes."""
        p = next(p for p in fn.attrs["params"] if p.value == parameter)
        if p.attrs["type"] != _TYPE_TYPE: return
        if fn.attrs.get("base_atomic") and not self.same_module(fn) \
                and not cell_element(value) and value.name not in self.generics \
                and value not in self.data.invalid_cells:
            self.fail("E760", f"atomic.AtomicCell({value}) is not allowed", arg,
                      "A cell holds bool, an integer, f32 or f64.")
        if fn.attrs.get("bounds"):
            from crank_lang.frontend.traits import bind_associated, check_bound
            check_bound(self, fn, p, value, arg)
            bind_associated(self, fn, parameter, value, mapping, arg)
    def comptime_argument_node(self, value, token):
        """The explicit comptime argument a user could have typed, or None when it has no spelling."""
        if isinstance(value, affine.Affine):
            node = Node("literal", token, value.constant) if value.constant or not value.terms else None
            for symbol, coefficient in value.terms:
                term = Node("name", token, symbol)
                if coefficient != 1: term = Node("binary", token, "*", [Node("literal", token, coefficient), term])
                node = term if node is None else Node("binary", token, "+", [node, term])
            return node
        if value.elem is None and not value.args:
            return Node("name", token, value.name) if value.size is None else None
        if value.name == "@simd.Vector":
            head, inner = value.name, (value.elem, affine.as_affine(value.size))
        elif value.args: head, inner = value.name, value.args
        elif value.name == "buffer" and value.size in (None, "slab"): head, inner = "Slab" if value.size == "slab" else "Buffer", (value.elem,)
        elif value.size == "id": head, inner = "Id", (value.elem,)
        elif value.name == "slice": head, inner = "[]", (value.elem,)
        else: return None
        children = [self.comptime_argument_node(item, token) for item in inner]
        return None if None in children else Node("call", token, None, [Node("name", token, head), *children])
    def rewrite_inferred_call(self, n, name, params, args, mapping, unbound):
        """G1.7: rewrite a call that omitted its comptime block to the explicit form."""
        if unbound:
            self.fail("E360", f"Comptime parameter {min(unbound)} of {self.function_display(name)} is not determined by the call's arguments", n,
                      "Annotate the result or a closure signature, or write the comptime arguments.")
        explicit = []
        for p in params:
            if not p.attrs["comptime"]: continue
            value = mapping[p.value]
            node = self.comptime_argument_node(value, n.token)
            if node is None or isinstance(value, Ty) != (p.attrs["type"] == _TYPE_TYPE):
                self.fail("E360", f"Comptime parameter {p.value} of {self.function_display(name)} would be {value}, which cannot be written as a comptime argument", n,
                          "Only named types and explicit type applications are comptime type arguments.")
            if isinstance(value, Ty):
                if mentions_arena(value): self.fail("E172", "Allocation authorities cannot be compile-time type arguments", n)
                self.data.check_argument(value, self.generics, n)
                self.valid_type(value, n, allow_slice=True)
                node.attrs["comptime_type"] = value
            explicit.append(node)
        callee = n.children[0]
        if callee.kind != "name": callee = Node("name", callee.token, name)
        n.children[:] = [callee, *explicit, *args]
        shown = ", ".join(self.type_display(v) if isinstance(v, Ty) else str(v) for v in (mapping[p.value] for p in params if p.attrs["comptime"]))
        self.inferred_calls.append((n.token, f"{self.function_display(name)}({shown}, ...)"))
    def byte_builder_call(self, name, args, node):
        arity = 2 if name in {"byte_builder.reserve", "byte_builder.append_slice"} else 1
        if len(args) != arity:
            self.fail("E108", f"{name} expects {arity} argument{'s' if arity != 1 else ''}", node)
        usize = Ty("usize")
        target = args[0]
        if name in BYTE_BUILDER_MUTATION_INTRINSICS:
            if target.kind != "prefix" or target.value != "mut":
                self.missing_storage_mut(name, "ByteBuilder", target)
            place = target.children[0]
            ty = self.expr(place, projection_base=True)
            self.check_projection(place, ty, owning_ok=True)
            self.expect_type(BYTE_BUILDER, ty, place)
            self.mutable(place, owning_ok=True)
            if self.argument_field_path(place): place.attrs["field_place"] = True
            if name == "byte_builder.clear":
                return VOID
            argument = args[1]
            if name == "byte_builder.append_slice":
                self.expect_type(Ty("slice", Ty("u8")), self.expr(argument, readonly_slice=True), argument)
                # As for any call: the slice may not read the place the builder is lent from.
                root, path = self.root(place), self.argument_field_path(place)
                for r in self.report_order(argument, self.shared_roots(argument)):
                    own = self.argument_field_path(argument) if r == self.root(argument) else ()
                    if r == root and not self.paths_disjoint(own, path) and not self.shown_apart(argument, place, r):
                        self.fail("E112", f"Overlapping access to {r!r} in call to {name}", argument,
                                  "Make an explicit value copy before the call.")
            else:
                self.check_as(usize, argument)
                self.mark_settled_read(argument, usize, self.shared_roots(place))
            return Ty("error", VOID)
        readonly = name in BYTE_BUILDER_INSPECTION_INTRINSICS
        if readonly and target.kind == "prefix" and target.value == "mut":
            # len(mut b) and capacity(mut b) read through a mutable place; the read needs no more.
            place = target.children[0]
            self.expect_type(BYTE_BUILDER, self.expr(place, projection_base=True), place)
            self.mutable(place, owning_ok=True)
            node.children[node.children.index(target)] = place
            return usize
        self.expect_type(BYTE_BUILDER, self.expr(target, projection_base=readonly), target)
        return usize if readonly else Ty("buffer", Ty("u8"))

    def slice_binding(self, name):
        return next((scope[name] for scope in reversed(self.scopes) if name in scope), None)

    def guarded_block(self, guard, truth, body, iteration_root=None):
        """Keep integer order facts only on the edge that established them."""
        if not body or guard.kind not in {"binary", "prefix"}:
            return self.block(body, iteration_root)
        previous = len(self.slice_orders)
        pending = [(guard, truth)]
        # A true conjunction or false disjunction establishes both operands.
        while pending:
            test, selected = pending.pop()
            if test.kind == "prefix" and test.value == "!":
                pending.append((test.children[0], not selected))
                continue
            if test.kind != "binary":
                continue
            if test.value == ("and" if selected else "or"):
                pending.extend((child, selected) for child in test.children)
                continue
            if test.value not in {"<", "<=", ">", ">=", "==", "!="}:
                continue
            op = test.value if selected else {
                "<": ">=", "<=": ">", ">": "<=", ">=": "<", "==": "!=", "!=": "=="
            }[test.value]
            if op == "!=":
                continue
            left, right = test.children
            if op in {">", ">="}:
                left, right = right, left
            lhs, rhs = slice_guard_operand(left), slice_guard_operand(right)
            if lhs is None or rhs is None:
                continue
            (x, dx), (y, dy) = lhs, rhs
            a, b = self.slice_binding(x), self.slice_binding(y)
            if any(v is None or v.mutable or v.borrowed_alias or v.ty.name not in LANGUAGE_INTEGERS for v in (a, b)):
                continue
            # x + dx <= y + dy proves x + (dx - dy) <= y. Keep only
            # nonnegative weights, as required by transitive_orders.
            gap = dx - dy + int(op in {"<", ">"})
            if gap >= 0:
                self.slice_orders.append((x, a, y, b, gap))
            if op == "==" and gap <= 0:
                self.slice_orders.append((y, b, x, a, -gap))
        try:
            self.block(body, iteration_root)
        finally:
            del self.slice_orders[previous:]

    def active_slice_orders(self):
        # A shadow or closure parameter with the same spelling is unrelated.
        if not self.slice_orders: return ()
        edges = [(a.slice_symbol or x, b.slice_symbol or y, gap) for x, a, y, b, gap in self.slice_orders
                 if self.slice_binding(x) is a and self.slice_binding(y) is b]
        return transitive_orders(edges)

    def subslice_bounds(self, n):
        """Checked affine bounds over immutable integers and this base's length."""
        if n.kind != "slice" or n.children[0].kind != "name": return None
        base = n.children[0].value

        def stable(e):
            if e.kind == "literal" and type(e.value) is int:
                return SliceBound(affine.Affine(e.value), {})  # also full-width u64 literals
            try:
                # The bound still runs and traps in source order, so a quotient by a
                # positive literal that divides every part is its exact affine value.
                form = affine.expression(e, exact_division=True)
            except Fault as error:
                # A non-affine bound, a quotient that is not exact or a proof over budget
                # is still a valid slice by itself. Require the ordinary whole-root loan.
                if error.diagnostic.code != "E180": raise
                return None
            # Inspect the original leaves too. A mutable read is not stable
            # even if it cancels or is multiplied by zero during normalization.
            ranges, pending, copies = {}, [e], {}
            while pending:
                term = pending.pop()
                if term.kind == "member":
                    if term.value != "len" or term.children[0].value != base: return None
                    ranges[base + ".len"] = INTEGER_RANGES["usize"]
                elif term.kind == "name":
                    binding = self.slice_binding(term.value)
                    if binding is None or binding.mutable or binding.ty.name not in LANGUAGE_INTEGERS:
                        return None
                    symbol = binding.slice_symbol or term.value
                    if binding.slice_symbol:
                        copies[term.value] = symbol
                    ranges[symbol] = INTEGER_RANGES[binding.ty.name]
                else:
                    pending.extend(term.children)
            if copies:
                terms = {}
                for name, coefficient in form.terms:
                    key = copies.get(name, name)
                    terms[key] = terms.get(key, 0) + coefficient
                form = affine.Affine(form.constant, tuple(terms.items()))
            return SliceBound(form, ranges)

        start, end = stable(n.children[1]), stable(n.children[2])
        return (base, start, end) if start and end else None
    def midpoint_hint(self, left, right):
        """Advice for two adjacent slices of one base that meet at one unproven expression.

        x[a..n / 2] beside x[n / 2..b] is refused because a rounded quotient has no affine
        form, though both bounds are one value. Bound once to an immutable integer local it
        is a plain symbol, and the same proof accepts the split. This only words the
        refusal: nothing here is accepted.
        """
        if left.kind != "slice" or right.kind != "slice": return None
        base = left.children[0]
        if base.kind != "name" or right.children[0].kind != "name" or right.children[0].value != base.value:
            return None

        def text(e, nested=False):
            # Only what a let can hold unchanged: integer literals, immutable integer
            # names, this base's length and arithmetic on them. A call, a cast or a
            # mutable read returns None, and the ordinary hint stays.
            if e.kind == "literal":
                return str(e.value) if type(e.value) is int and not e.attrs.get("byte") else None
            if e.kind == "name":
                binding = self.slice_binding(e.value)
                if binding is None or binding.mutable or binding.ty.name not in LANGUAGE_INTEGERS: return None
                return e.value
            if e.kind == "member":
                inner = e.children[0] if len(e.children) == 1 else None
                if e.value != "len" or inner is None or inner.kind != "name" or inner.value != base.value: return None
                return f"{base.value}.len"
            if e.kind == "binary" and e.value in {"+", "-", "*", "/", "%"} and len(e.children) == 2:
                parts = [text(child, True) for child in e.children]
                if None in parts: return None
                joined = f"{parts[0]} {e.value} {parts[1]}"
                return f"({joined})" if nested else joined
            return None

        def same(a, b):
            return (a.kind == b.kind and a.value == b.value and len(a.children) == len(b.children)
                    and all(same(x, y) for x, y in zip(a.children, b.children)))

        for low, high in ((left, right), (right, left)):
            middle = low.children[2]
            # A name is already a symbol and a literal a constant: binding either changes nothing.
            if middle.kind != "binary" or not same(middle, high.children[1]): continue
            shown = text(middle)
            if shown is None: continue
            # The outer bounds must be provable as they stand, or the bound local would not be enough.
            outer = Node("slice", low.token, children=[base, low.children[1], high.children[2]])
            if self.subslice_bounds(outer) is None: continue
            local = self.hint_local_name(("mid", "middle", "split_at"))
            if local is None: continue
            return (f"Both slices meet at {shown}, which is not proven equal to itself across two bounds. "
                    f"Bind it once before the call with let {local} = {shown}, then write {local} as the end of one slice of "
                    f"{base.value} and the start of the other.")
        return None
    def shared_roots(self, n):
        """read_roots, and for a view-carrying record the roots it borrows from."""
        return self.with_view_sources(self.read_roots(n))
    def with_view_sources(self, roots):
        # Resolve each written name once. Only the original names are looked
        # up, even when a borrowed source shadows an unrelated outer name.
        for name in tuple(roots):
            for scope in reversed(self.scopes):
                binding = scope.get(name)
                if binding is not None:
                    if binding.view_sources: roots.update(binding.view_sources)
                    break
        return roots
    def fixed_place(self, n, ty):
        """Whether a mut argument is a name or a field path without an index, passed as the address of
        storage that no write of its root can move. A slice or a trait view is passed as what it
        points to, and a type parameter may stand for one."""
        if ty.name in {"slice", "ref", "Allocator", "void"} or ty.name.startswith(("dyn", "mutdyn$")) or ty.name in self.generics: return False
        while n.kind == "member": n = n.children[0]
        return n.kind == "name" and n.value != "context" and not n.attrs.get("capture")
    def plain_data(self, ty):
        """Numbers, bool, and arrays, records and enums of them: nothing owned, borrowed or pointed to."""
        return self.ask_type(Checker._only_plain_data, ty)
    def _only_plain_data(self, ty):
        from crank_lang.semantics.ownership import affine
        seen, pending = set(), [ty]
        while pending:
            ty = pending.pop()
            if ty in seen: continue
            seen.add(ty)
            if not isinstance(ty, Ty) or ty.name in self.generics: return False
            if ty.name == "array": pending.append(ty.elem)
            elif ty.name not in NUMBERS and ty != BOOL:
                declaration = self.value_declaration(ty)
                if declaration is None or declaration.kind not in {"type", "enum"} or affine(ty, self.records): return False
                pending += [held for _, held in self.value_fields(ty) if held != VOID]
        return True
    def made_plain(self, argument, want):
        """Whether an argument makes a new value of plain_data: a call, a try of one, or a literal.
        Lowering turns a constructor into such a literal, and a wrap or unwrap into its operand."""
        made = argument.children[0] if argument.kind == "prefix" and argument.value == "try" else argument
        while made.attrs.get("distinct_operation") in {"wrap", "unwrap"}: made = made.children[1]
        return (made.kind == "call" or made.kind in _NEW_VALUES) and all(
            ty is not None and self.plain_data(ty) for ty in (want, argument.attrs.get("resolved")))
    def mark_settled_read(self, argument, want, lent, call=None, lenders=(), *, mentions_lent=False):
        """Whether a call argument may read the roots that earlier arguments lend as mut.

        A mut argument is only an address until the callee starts, and arguments
        are evaluated left to right, each into a value of its own. So the read is
        sound when nothing of its value can point into those roots (plain_data, a
        record too: it is copied) and evaluating it cannot move or change them,
        which could leave the address stale. Forms
        not listed here are refused. A closure capture is refused too: it stands
        for the place, whose write during the call would go unseen. The mark
        tells the origin checker, which still refuses every write of a lent root.

        An inner call may also change the root, as in push(mut p.out, next(mut p)),
        when every earlier mut argument that reaches it is a fixed_place of the same
        name (lenders): the root stays where it is, so the address stays right, and
        the callee sees what the inner call left. settled_write tells the origin
        checker."""
        if argument.attrs.get("capture") or not lent: return False
        if not mentions_lent and lent.isdisjoint(self.mentioned_roots(argument)): return False
        if any(ty is None or not self.plain_data(ty) for ty in (want, argument.attrs.get("resolved"))): return False
        again = lenders if lenders and "task_spawn" not in call.attrs else ()
        wrote = False
        pending = [argument]
        while pending:
            n = pending.pop()
            if "comptime_type" in n.attrs: continue
            if n.kind in _NEW_VALUES or n.kind == "call" and "enum_constructor" in n.attrs or n.attrs.get("distinct_operation") in {"wrap", "unwrap"}:
                # The parts are copied into it. The callee of such a call is a type, no operand.
                if not self.plain_data(n.attrs["resolved"]): return False
                pending.extend(operand_nodes(n)[n.kind == "call":])
                continue
            if n.kind not in SETTLED_READ_KINDS or any(key.startswith(("raw_", "c_", "volatile_")) for key in n.attrs): return False
            if n.kind == "prefix" and n.value not in {"-", "!", "try"} and lent & self.mentioned_roots(n.children[0]):
                if n.value != "mut" or not again or not self.lent_again(n, again): return False
                wrote = True
            if n.kind in {"index", "slice"} and again and any(self.lends(c, self.mentioned_roots(n.children[0])) for c in n.children[1:]): return False
            if n.kind != "call":
                pending.extend(n.children)
                continue
            callee = n.children[0]
            if n.attrs.get("indirect") or callee.kind != "name": return False
            fn = self.functions.get(callee.value)
            if fn is None:
                if callee.value not in SETTLED_READ_INTRINSICS and not (again and callee.value in BUFFER_MUTATION_INTRINSICS): return False
            elif fn.attrs.get("foreign") or "context" in lent and fn.attrs["using"]: return False
            pending.extend(n.children[1:])
        argument.attrs["settled_read"] = True
        if wrote: argument.attrs["settled_write"] = call.attrs["settled_write"] = True
        return True
    def lent_again(self, n, lenders):
        """Whether every earlier mut argument that shares a root with n is a fixed_place of the same name."""
        base, _ = self.field_path(n)
        if base.kind != "name" or base.attrs.get("capture"): return False
        roots = self.mentioned_roots(n)
        return all(self.fixed_place(place, ty) and self.root(place) == base.value
                   for place, ty in lenders if roots & self.mentioned_roots(place))
    def lends(self, n, roots):
        """Whether a call in n takes a place of these roots as mut."""
        return n.kind == "prefix" and n.value == "mut" and bool(roots & self.mentioned_roots(n)) or any(self.lends(c, roots) for c in operand_nodes(n))
    def mentioned_roots(self, n):
        """shared_roots of every name in n, index operands included."""
        if not n.children and n.kind != "record":
            return self.with_view_sources({n.value}) if n.kind == "name" and n.value else set()
        names, pending = set(), [n]
        while pending:
            item = pending.pop()
            if item.kind == "name" and item.value: names.add(item.value)
            pending.extend(operand_nodes(item))
        return self.with_view_sources(names)
    def report_order(self, n, roots):
        """roots in a stable order for diagnostics: the names written in n, in
        source order, then the roots they borrow from, in declaration order."""
        if len(roots) < 2: return roots
        written = []
        remaining = set(roots)
        pending = [n]
        while pending and len(remaining) > 1:
            node = pending.pop()
            root = self.root(node)
            if root:
                if root in remaining:
                    written.append(root)
                    remaining.remove(root)
                continue
            pending.extend(reversed(node.children))
        # One remaining root must come last regardless of declaration order.
        if len(remaining) == 1: return written + list(remaining)
        declared = {name: i for i, name in enumerate(name for scope in self.scopes for name in scope)}
        return written + sorted(remaining, key=lambda r: (declared.get(r, len(declared)), r))
    def read_roots(self, n):
        root = self.root(n)
        if root: return {root}
        if not n.children: return set()
        # Accumulate into a single set. A place contributes its root, not
        # the operands of its indexes. mentioned_roots handles those separately.
        result, pending = set(), [n]
        while pending:
            node = pending.pop()
            children = node.children
            # The name of a function is no storage.
            if node.kind == "call" and children and children[0].kind == "name" and self.slice_binding(children[0].value) is None:
                children = children[1:]
            for child in children:
                root = self.root(child)
                if root: result.add(root)
                elif child.children: pending.append(child)
        return result

def compile_source(source):
    from crank_lang.support.compiler_profile import phase
    with phase("parse"):
        parser = Parser(source)
        try: program = parser.program()
        except RecursionError:
            parser.diagnostics.append(Diagnostic("E003", "Source nesting exceeds the prototype limit", parser.t))
            program = Node("program", parser.tokens[0])
    diagnostics = list(parser.diagnostics)
    from crank_lang.frontend.modules import PRELUDE_NAMES
    if not diagnostics and (re.search(rf"\b(?:{'|'.join(PRELUDE_NAMES)})", source) or program.attrs.get("enums_read")
                            or program.attrs.get("applied_aliases")
                            or any(trait.attrs["types"] for trait in program.attrs.get("traits", {}).values())
                            or any(node.kind == "import" for node in program.children)):
        # The loader binds concrete associated types even in a single file.
        # It also resolves imports, the prelude and the error enums of builtins.
        from crank_lang.frontend.modules import ModuleLoader
        loader = ModuleLoader()
        from pathlib import Path
        entry = Path(__file__).resolve().parents[2] / "<source>.crk"
        loader.inline_sources[entry] = source
        try:
            with phase("checking"):
                program, checker, diagnostics, _ = loader.load(entry)
        except Fault as error:
            return program, parser, Checker(program), error.diagnostics
        except RecursionError:
            return program, parser, Checker(program), [Diagnostic("E003", "Type or expression nesting exceeds the prototype limit", parser.t)]
        return program, parser, checker, diagnostics
    construct_units(program)
    checker = Checker(program)
    if not diagnostics:
        try:
            with phase("checking"):
                diagnostics += checker.check()
        except RecursionError: diagnostics.append(Diagnostic("E003", "Type or expression nesting exceeds the prototype limit", parser.t))
    return program, parser, checker, diagnostics


_C_KEYWORDS = frozenset("auto break case char const continue default do double else enum extern float for goto if inline int long register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while _Alignas _Alignof _Atomic _Bool _Complex _Generic _Imaginary _Noreturn _Static_assert _Thread_local".split())

def validate_foreign_declaration(fn, c_records=None):
    """The C ABI is closed: scalars, slices of them, and with base:c pointers, CFn and extern "C" types."""
    from crank_lang.frontend.c_interop import foreign_call_type, foreign_slice
    c_records = c_records or {}
    def reject(message, node=fn): raise Fault("E210", message, node.token)
    symbol = fn.attrs.get("c_symbol", "")
    if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", symbol) or symbol in _C_KEYWORDS
            or symbol == "main" or symbol.startswith(("uni_", "UNI_", "u_function_"))):
        reject(f"Reserved or invalid C symbol {symbol!r}")
    if not fn.attrs.get("foreign") or fn.attrs.get("foreign_abi") != "C" or (fn.children and not fn.attrs.get("callback")) or fn.attrs.get("using") or fn.attrs.get("constraints"):
        reject('extern "C" declarations cannot have a body, using, or constraints')
    names = set()
    for param in fn.attrs["params"]:
        if param.value in names: reject(f"Duplicate foreign parameter {param.value}", param)
        names.add(param.value)
        ty = param.attrs["type"]
        view = foreign_slice(ty, c_records)
        if (param.attrs.get("comptime") or param.attrs.get("readonly")
                or not (view or foreign_call_type(ty, c_records))
                or (param.attrs.get("mutable") and not view)):
            reject("Foreign parameters require a number, bool, []T or mut []T of numbers or extern C types, or a base:c pointer, CFn or extern C type", param)
    if not foreign_call_type(fn.attrs["return"], c_records, allow_void=True):
        reject("Foreign results require a number, bool, void, or a base:c pointer, CFn or extern C type")

def validate_native_provider_declaration(node):
    # Reuse the scalar ABI symbol restrictions without broadening that ABI.
    probe = Node("fn", node.token, node.value, attrs={**node.attrs, "params": [], "return": VOID})
    validate_foreign_declaration(probe)
    if node.kind != "foreign_allocator" or node.children or set(node.attrs) & {"params", "return", "using", "constraints"}:
        raise Fault("E210", "Invalid native allocator descriptor declaration", node.token)


def _declared_native_only_token(program):
    evidence = getattr(program, "source_native_only_token", None)
    if evidence is not None: return evidence
    declarations = getattr(program, "foreign_functions", {}) or getattr(program, "native_providers", {})
    if declarations: return next(iter(declarations.values())).token
    return None


# A program holds native-only evidence only if a source spells one of these: an extern
# declaration sets "foreign", unsafe is a scope of its own, a C operation needs the module
# base:c, and NativeAllocator comes from its name or from native_allocator. The loader
# never maps another name to one of them. A comment or a string may spell one too.
_NATIVE_ONLY_SPELLINGS = ("extern", "unsafe", "NativeAllocator", "native_allocator", '"base:c"')


def may_spell_native_only(sources):
    """False only if no program made of these sources has a native_only_feature_token."""
    return any(spelling in source for source in sources for spelling in _NATIVE_ONLY_SPELLINGS)


def native_only_feature_token(program):
    """Find native-only source evidence, including unspecialized generic bodies."""
    evidence = _declared_native_only_token(program)
    if evidence is not None: return evidence
    roots = program.functions.values() if hasattr(program, "functions") else [program]
    pending = list(roots)
    pop, extend = pending.pop, pending.extend
    # Every hit reports node.token, so attribute order within a node is free;
    # the push order below fixes which node is found first. Most nodes carry
    # only "resolved", so one pass over attrs replaces seven lookups.
    type_keys, nested_keys, c_operation_keys = _NATIVE_TYPE_KEYS, _NATIVE_NESTED_KEYS, _C_OPERATION_KEYS
    while pending:
        node = pop()
        attrs = node.attrs
        if node.kind == "cast" and not c_operation_keys.isdisjoint(attrs): return node.token
        nested = False
        for key, value in attrs.items():
            if key in type_keys:
                if isinstance(value, Ty) and (value.name == "NativeAllocator" or (
                        (value.elem is not None or value.args) and _mentions_native_allocator(value))):
                    return node.token
            elif key == "foreign":
                if value: return node.token
            elif key in nested_keys:
                nested = True
        extend(node.children)
        if nested:
            for key in ("body", "else", "arms", "params"): extend(attrs.get(key, ()))
    return None


_NATIVE_TYPE_KEYS = frozenset(("type", "resolved", "return"))
# The marks check_unsafe_c_operation leaves on a base:c pointer operation. The
# C layer is native only (SPEC "base:c types, pointers and callbacks") even
# when no extern is declared: other engines have no C object to point into.
_C_OPERATION_KEYS = frozenset(("c_pointer_of", "c_cast", "c_offset", "c_read", "c_write", "c_slice_from", "c_non_null"))
_NATIVE_NESTED_KEYS = frozenset(("body", "else", "arms", "params"))


def _mentions_native_allocator(ty):
    types = [ty]
    while types:
        ty = types.pop()
        if not isinstance(ty, Ty): continue
        if ty.name == "NativeAllocator": return True
        types.append(ty.elem)
        types.extend(ty.args)
    return False


def reject_foreign_features(program, target, evidence=None):
    """Fail before unsupported engines can emit or silently skip a scope.

    evidence is an optional explicit LoweredNativeEvidence from the producer
    of program. It replaces only the body walk, and only for that program.
    """
    from crank_lang.support.compiler_profile import phase
    for library in getattr(program, "c_inputs", None) or getattr(program, "attrs", {}).get("c_inputs", ()):
        raise Fault("E212", f"{library.name} brings C inputs, which require native Linux, native macOS "
                    f"(system libraries only) or native Windows x64 (system sqlite3 only). {target} is unsupported", library.token)
    with phase("native evidence"):
        if evidence is None:
            token = native_only_feature_token(program)
        else:
            from crank_lang.ir.ir import LoweredNativeEvidence
            if type(evidence) is not LoweredNativeEvidence:
                raise TypeError("evidence must come from lower_with_native_evidence")
            token = (_declared_native_only_token(program) if evidence.certifies(program)
                     else native_only_feature_token(program))
    if token is not None:
        raise Fault("E212", f"C interop and native allocators require the native target; {target} is unsupported", token)
