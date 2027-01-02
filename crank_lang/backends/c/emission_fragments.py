"""Content identities, fragment recording, and request-local C emission."""
import copy
from dataclasses import dataclass
from hashlib import sha256
import pickle


@dataclass(slots=True, eq=False)
class _MarkerFacts:
    """Memoized substring probes of a single immutable body, shared across packing."""
    known: int = 0
    present: int = 0


@dataclass(frozen=True, slots=True)
class _Body:
    text: str
    helpers: frozenset
    uses_process: bool = False
    uses_network: bool = False
    markers: _MarkerFacts | None = None


@dataclass(frozen=True, slots=True)
class _Fragment:
    """A body cached by content, with everything its emission read and added."""
    body: _Body
    dependencies: tuple  # (function name, content digest) of each function read
    types: tuple         # the types it spelled, in order of first use
    selections: tuple    # _SELECTIONS its emission turned on


# What an emitted body adds to the emitter besides its text and helpers: the
# runtime parts the bundle needs. A body only ever turns one on.
_SELECTIONS = ("uses_files", "uses_dirs", "uses_file_time", "uses_random",
               "uses_process", "uses_network", "reads_at")


class _ContentDigest:
    """The write end of one digest; refuses content that must not be cached."""
    LIMIT = 1 << 23

    def __init__(self):
        self.sha256 = sha256()
        self.size = 0
        self.tasks = False

    def write(self, data):
        self.size += len(data)
        if self.size > self.LIMIT:
            raise ValueError("Function content is too large to digest")
        # Task lowering reads the call graph through its own analyses. Any
        # mention, even in a name or a string, keeps a function uncached.
        self.tasks = self.tasks or b"task" in bytes(data)
        self.sha256.update(data)
        return len(data)


def _token_content():
    """A reducer for the tokens of one digest.

    The emitter reads a token's position only for trap sites and debug lines,
    and _program_facts refuses both, so text that only moved in its file keeps
    its digest. A token of the same file as the token before it leaves the
    file out: the walk has one order, so the shorter form names one file.
    """
    file = None

    def reduce(token):
        nonlocal file
        if token.file == file:
            return type(token), (token.kind, token.text)
        file = token.file
        return type(token), (token.kind, token.text, file)
    return reduce


def _node_content(node):
    # By position, without a field name for each value. A node that carries
    # any other state keeps the complete form.
    if len(vars(node)) != 5:
        return node.__reduce_ex__(pickle.HIGHEST_PROTOCOL)
    return type(node), (node.kind, node.token, node.value, node.children, node.attrs)


def _inline_node_content(token_type, file):
    """Fold a same-file token into the node in a kept declaration's key.

    The declaration token already names the file. Six arguments distinguish
    the inline form from the ordinary five, even when node.value is a tuple.
    File changes and loose tokens still use the ordinary token stream.
    """
    def reduce(node):
        token = node.token
        if type(token) is token_type and token.file == file and len(node.__dict__) == 5:
            return type(node), (node.kind, token.kind, token.text, node.value, node.children, node.attrs)
        return _node_content(node)
    return reduce


def _type_content(ty):
    if len(ty.__dict__) != 4:
        return ty.__reduce_ex__(pickle.HIGHEST_PROTOCOL)
    # Omit only trailing constructor defaults. Scalar and slice types
    # recur throughout checked expressions, including nested element types.
    # Up to three fields also let pickle use its short tuple instructions.
    if type(ty.args) is tuple and not ty.args:
        if ty.size is not None:
            return type(ty), (ty.name, ty.elem, ty.size)
        if ty.elem is not None:
            return type(ty), (ty.name, ty.elem)
        return type(ty), (ty.name,)
    return type(ty), (ty.name, ty.elem, ty.size, ty.args)


def _declaration_content(node):
    """A declaration without the revisions of its original text.

    They name that text, positions included. The emitter reads the lowered
    form instead.
    """
    return (node.kind, node.token, node.value, node.children,
            {key: value for key, value in node.attrs.items()
             if not (key.startswith("source_") and key.endswith("_sha256"))})


def _content(value, *, inline_declaration=False):
    """(digest, mentions a task) of checked IR, or None if it has no canonical form.

    The pickle memo holds the three classes of the IR under fixed numbers and
    nothing else, so the bytes depend on values alone, never on which equal
    objects are shared. A cycle or an unknown object has no digest.
    """
    from crank_lang.frontend.frontend import Node, Token, Ty
    sink = _ContentDigest()
    try:
        pickler = pickle.Pickler(sink, protocol=pickle.HIGHEST_PROTOCOL)
        pickler.fast = True
        pickler.memo = {id(kind): (index, kind) for index, kind in enumerate((Node, Token, Ty))}
        pickler.dispatch_table = {Node: _node_content, Token: _token_content(), Ty: _type_content}
        if inline_declaration and type(value[1]) is Token:
            pickler.dispatch_table[Node] = _inline_node_content(Token, value[1].file)
        pickler.dump(value)
    except (RecursionError, pickle.PickleError, TypeError, AttributeError, ValueError):
        return None
    return sink.sha256.digest(), sink.tasks


class _FunctionContents:
    """The digest of each function of one request, and what walks of that content found.

    A fact is a flat tuple of names, numbers and flags that one walk of a
    function read from nothing but its content, or from that and the names of
    the program's functions; it never holds a node or a position. Content that
    was walked for the last request is not walked again. The emitter keys text
    by the digests of nearly the same functions, so few are extra work. The facts of a request replace those of the last one when it is
    published, so they cover one program and end with clear() or close().
    """
    __slots__ = ("previous", "staged", "digests")

    def __init__(self, previous):
        self.previous = previous or {}
        self.staged = {}
        self.digests = {}  # id of a function -> (that function, its digest or None)

    def digest(self, function):
        known = self.digests.get(id(function))
        if known is None or known[0] is not function:
            known = self.digests[id(function)] = function, _content(_declaration_content(function))
        return known[1]

    def _key(self, question, function, names):
        content = self.digest(function)
        if content is None:
            return None
        if names is None:
            return question, content[0]
        held = self.staged.get(question)
        if held is None:
            # One object per request stands for the names, so keys compare it once.
            names = frozenset(names)
            before = self.previous.get(question)
            held = self.staged[question] = before if before == names else names
        return question, content[0], held

    def kept(self, question, function, names=None):
        key = self._key(question, function, names)
        found = self.previous.get(key)
        if found is not None:
            self.staged[key] = found
        return found

    def keep(self, question, function, fact, names=None):
        key = self._key(question, function, names)
        if key is not None:
            self.staged[key] = fact


class _ObservedFunctions(dict):
    """The program's functions, recording each one an emission reads.

    Whether a name exists needs no record: the names are in the environment.
    A read of the whole table depends on every body, so it is not cached.
    """
    __slots__ = ("read", "whole")

    def __init__(self, functions):
        super().__init__(functions)
        self.begin()

    def begin(self):
        self.read = {}
        self.whole = False

    def __getitem__(self, name):
        self.read[name] = None
        return super().__getitem__(name)

    def get(self, name, default=None):
        if name in self:
            self.read[name] = None
        return super().get(name, default)

    def values(self):
        self.whole = True
        return super().values()

    def items(self):
        self.whole = True
        return super().items()


class _ObservedSpellings(dict):
    """The emitter's memo of C type names, recording each type a body spells.

    Spelling a type is what declares it, so repeating the same requests in
    the same order declares the same types in the same order.
    """
    __slots__ = ("used",)

    def __init__(self, spellings):
        super().__init__(spellings)
        self.used = {}

    def get(self, ty, default=None):
        self.used[ty] = None
        return super().get(ty, default)


class _FragmentRecorder:
    """Record and replay C function bodies by content and the inputs they read."""
    function_table = _ObservedFunctions

    def __init__(self, backend, previous, previous_environment, contents):
        self.backend = backend
        self._contents = contents
        self.previous = previous
        self.previous_environment = previous_environment
        self.environment = None
        self.staged = {}
        self.hits = 0
        self.emitted = 0
        self._digests = {}
        self._pending = None
        self._program = None
        self._functions = None
        self._spellings = None

    def _program_facts(self):
        """What any body's text may depend on besides functions it reads, or None.

        Declarations are included whole, because the emitter memoizes answers
        that read the parameters of a callee's callee.
        """
        backend, ir = self.backend, self.backend.ir
        if (backend.audit_ir or backend.trap_reports or backend.release_reports
                or backend.debug_lines or backend.no_trap or backend.memory_limit is not None
                or backend.provider_enabled or backend.task_file_pair_experiment
                or ir.foreign_functions or ir.native_providers or ir.exports):
            return None
        records = _content((
            tuple((name, _declaration_content(record)) for name, record in ir.records.items()),
            ir.closure_environments, sorted(ir.must_consume), sorted(ir.must_close),
            ir.module_names, ir.made_names))
        if records is None:
            return None
        declarations = tuple(
            (name, function.attrs["return"], function.attrs.get("using"),
             tuple((parameter.value, parameter.attrs["type"], bool(parameter.attrs.get("mutable")),
                    bool(parameter.attrs.get("readonly"))) for parameter in function.attrs["params"]))
            for name, function in ir.functions.items())
        return (records[0], declarations, frozenset(function.value for function in ir.tests))

    def set_environment(self, environment):
        facts = self._program_facts()
        if facts is None:
            return
        self.environment = (environment, facts)
        if self.previous_environment != self.environment:
            self.previous = {}
        self._functions = self.function_table(self.backend.ir.functions)
        self._program = copy.copy(self.backend.ir)
        self._program.functions = self._functions
        self._spellings = self.backend.ctype_spellings = _ObservedSpellings(self.backend.ctype_spellings)

    def _digest(self, name):
        if name not in self._digests:
            function = dict.get(self._functions, name)
            self._digests[name] = None if function is None else self._contents.digest(function)
        return self._digests[name]

    def lookup(self, function, signature):
        self._changed_dependency = None
        if self.environment is None:
            return None
        content = self._digest(function.value)
        if content is None or content[1]:
            return None
        key = function.value, signature, content[0]
        fragment = self.previous.get(key)
        if fragment is not None:
            for name, digest in fragment.dependencies:
                current = self._digest(name)
                if current is None or current[0] != digest:
                    # The module recorder reports this miss. Do not query
                    # the same prefix again just to identify the change.
                    self._changed_dependency = name
                    fragment = None
                    break
        if fragment is not None:
            self.staged[key] = fragment
            self.hits += 1
            # A hit already records its complete type list. Replay first
            # declarations in order, including types nested spellings add.
            # Only a miss needs to observe reads of already declared types.
            for ty in fragment.types:
                if ty not in self._spellings:
                    self.backend.ctype(ty)
            self._select(fragment.selections)
            self._hit_key = key
            return fragment.body
        # The fragment holds every type and selection the body uses, not only
        # the ones it is the first to use.
        backend = self.backend
        self._pending = key, backend.ir, self._selected()
        self._functions.begin()
        self._spellings.used = {}
        backend.ir = self._program
        for name in _SELECTIONS:
            backend.__dict__.pop(name, None)
        return None

    def _selected(self):
        return tuple(name for name in _SELECTIONS if getattr(self.backend, name, False))

    def _select(self, selections):
        for name in selections:
            setattr(self.backend, name, True)

    def capture(self, body):
        if self._pending is None:
            return
        key, self.backend.ir, earlier = self._pending
        self._pending = None
        types, selections = tuple(self._spellings.used), self._selected()
        self._select(earlier)
        self.emitted += 1
        if self._functions.whole:
            return
        dependencies = []
        for name in self._functions.read:
            if name == key[0]:
                continue  # The key holds its own content.
            content = self._digest(name)
            if content is None:
                return
            dependencies.append((name, content[0]))
        return self._stage(key, body, tuple(dependencies), types, selections)

    def _stage(self, key, body, dependencies, types, selections):
        """Store a complete fragment. Only module emission returns a body for marker indexing."""
        self.staged[key] = _Fragment(body, dependencies, types, selections)


class _EmissionTransaction:
    """Request-local fragment recording and reference scanning for C emission."""
    def __init__(self, previous_references=None, previous_facts=None):
        self.fragments = None
        self.contents = _FunctionContents(previous_facts)
        # (names, {text: the names it refers to}) of the last request, and of this one.
        self.previous_references = previous_references
        self.staged_references = None

    def contents_for(self, ir):
        """The digests for the walks of ir, or None where no text is keyed by them (_program_facts)."""
        if ir.foreign_functions or ir.native_providers or ir.exports:
            return None
        return self.contents

    def references(self, named, scan):
        """scan(text), without scanning a text of the last request again.

        The answer depends on the text and on named alone, so the kept ones
        serve only a request whose names are all equal. They are keyed by the
        whole text and replaced by those this request asked for, so they hold
        one program and end with the session's clear() or close().
        """
        held = self.previous_references
        known = held[1] if held is not None and held[0] == named else {}
        found = {}
        self.staged_references = (named, found)

        def referenced(text):
            names = found.get(text)
            if names is None:
                names = known.get(text)
                if names is None:
                    names = frozenset(scan(text))
                found[text] = names
            return names
        return referenced

    def set_environment(self, environment):
        if self.fragments is not None:
            self.fragments.set_environment(environment)

    def lookup(self, function, signature, *, disabled=False):
        if self.fragments is not None:
            return self.fragments.lookup(function, signature)

    def capture(self, function, signature, body, helpers, *, disabled=False, uses_process=False, uses_network=False):
        if self.fragments is not None:
            return self.fragments.capture(_Body(body, frozenset(helpers), uses_process, uses_network))


@dataclass(frozen=True, slots=True)
class CEmission:
    source: str
    manifest: dict
    native_header: str
    native_modules: dict
    native_entry: str
    body_hits: int
    eligible_bodies_emitted: int
    bundle_reused: bool = False
