"""Target-neutral destruction policy and lexical cleanup scheduling.

Plans contain language fields/tags, never emitted expressions. The backend renders
ReleaseBuffer as release plus clearing the descriptor, and ClearTag as tag zeroing.
Scope entries hold opaque backend values. Unwind is non-consuming: code emission
may need the same scopes for several control-flow exits. Deferred evaluation and
restoring its captured environment/capabilities remain the caller's responsibility.
"""
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from typing import TypeAlias

from crank_lang.frontend.error_handlers import diverges
from crank_lang.frontend.frontend import Ty, niche_tag
from crank_lang.integer_types import LANGUAGE_INTEGERS

# Types whose values own nothing.
_WITHOUT_DESTRUCTION = LANGUAGE_INTEGERS | {'void', 'bool', 'str', 'f32', 'f64', 'Allocator', 'SystemAllocator'}


@dataclass(frozen=True)
class ReleaseArena:
    """Destroy an arena whose carved owners have all been released."""


@dataclass(frozen=True)
class ReleaseNativeProvider:
    """Close after child cleanup, invalidating the owning authority first."""


@dataclass(frozen=True)
class ReleaseBuffer:
    """Release buffer storage and clear its descriptor."""


@dataclass(frozen=True)
class OnSuccess:
    payload: 'DestructionPlan'


@dataclass(frozen=True)
class ForEach:
    """Destroy logical array elements in ascending order, starting at zero."""
    count: int
    element: 'DestructionPlan'


@dataclass(frozen=True)
class ForEachBuffer:
    """Destroy committed buffer elements in ascending order."""
    element: 'DestructionPlan'


@dataclass(frozen=True)
class DestroyField:
    name: str
    plan: 'DestructionPlan'


@dataclass(frozen=True)
class OnVariant:
    tag: int
    payload: 'DestructionPlan'


@dataclass(frozen=True)
class CallDrop:
    """Call the type's Cleanup body with the value's address, before its fields are destroyed."""
    function: str


@dataclass(frozen=True)
class ClearTag:
    """Set the enum tag to zero after destroying its active owning payload."""


DESTROY = "__destroy_"  # before the name of a record: the function that destroys it (destruction_functions.py)
LONG = 24        # steps from which a destruction is a function; measured over the applications, examples and tests/pass
VERY_LONG = 100  # steps from which every end of a value calls it, not only a failing exit


def nested_plan(action):
    """The plan of the part that an action destroys, or None for one that ends the value itself."""
    return getattr(action, 'plan', None) or getattr(action, 'element', None) or getattr(action, 'payload', None)


DestructionAction: TypeAlias = ReleaseNativeProvider | ReleaseArena | ReleaseBuffer | OnSuccess | ForEach | ForEachBuffer | DestroyField | OnVariant | ClearTag | CallDrop


@dataclass(frozen=True)
class DestructionPlan:
    ty: Ty
    owns: bool
    actions: tuple[DestructionAction, ...] = ()
    # The function that runs the actions on the address of a value (destruction_functions.py), and whether
    # every end of a value calls it or only an exit that propagates an error.
    function: str | None = None
    always: bool = False

    def called(self, failing: bool) -> bool:
        return self.function is not None and (failing or self.always)


class DestructionPlans:
    """Cached plans for an immutable set of concrete IR records."""
    def __init__(self, records=None, named=frozenset()):
        """named: the records and enums whose destruction becomes a function where it is long."""
        self.records = records if records is not None else {}
        self.named = named
        self.functions = {}  # the name of such a function -> its type
        self._steps = {}
        self._plans = {}
        self._drops = {}
        self._active = set()

    def plan(self, ty: Ty) -> DestructionPlan:
        found = self._plans.get(ty)  # one hash of the type on a hit
        if found is not None:
            return found
        if ty in self._active:
            raise ValueError(f'Recursive destruction type: {ty}')
        self._active.add(ty)
        try:
            result = self._plan(ty)
            self._plans[ty] = result
            return result
        finally:
            self._active.remove(ty)

    def _plan(self, ty):
        if ty.name == 'ref':
            return DestructionPlan(ty, False)
        if ty.name == 'slice':
            if ty.elem is None:
                raise ValueError('Missing slice element type')
            return DestructionPlan(ty, False)
        if ty.name == 'NativeAllocator':
            return DestructionPlan(ty, True, (ReleaseNativeProvider(),))
        if ty.name == 'Arena':
            return DestructionPlan(ty, True, (ReleaseArena(),))
        if ty.name == 'ByteBuilder':
            return DestructionPlan(ty, True, (ReleaseBuffer(),))
        if ty.name == 'buffer':
            if ty.elem is None:
                raise ValueError('Missing buffer element type')
            element = self.plan(ty.elem)
            prefix = (ForEachBuffer(element),) if element.owns else ()
            return DestructionPlan(ty, True, (*prefix, ReleaseBuffer()))
        if ty.name in {'error', 'array'}:
            if ty.elem is None:
                raise ValueError(f'Missing element type: {ty.name}')
            if ty.name == 'array' and (type(ty.size) is not int or ty.size < 0):
                raise ValueError(f'Array length must be concrete and nonnegative: {ty}')
            child = self.plan(ty.elem)
            actions = ()
            if child.owns:
                if ty.name == 'error':
                    actions = (OnSuccess(child),)
                elif ty.name == 'array':
                    actions = (ForEach(ty.size, child),)
            return DestructionPlan(ty, child.owns, actions)
        if ty.name in self.records:
            record = self.records[ty.name]
            children = [(f, self.plan(f.attrs['type'])) for f in record.children]
            owns = any(plan.owns for _, plan in children)
            if record.kind == 'enum' and niche_tag(record):
                actions = ()
            elif record.kind == 'enum':
                actions = tuple(OnVariant(i, plan) for i, (_, plan) in enumerate(children, 1)
                                if plan.owns) + (ClearTag(),)
            else:
                actions = tuple(DestroyField(f.value, plan) for f, plan in reversed(children)
                                if plan.owns)
            drop = record.attrs.get('drop')
            if isinstance(drop, str):
                actions, owns = (CallDrop(drop), *actions), True
            if owns and ty.name in self.named:
                steps = self._steps[ty] = sum(self._count(action) for action in actions)
                if steps >= LONG:
                    function = DESTROY + ty.name
                    self.functions[function] = ty
                    return DestructionPlan(ty, owns, actions, function, steps >= VERY_LONG)
            return DestructionPlan(ty, owns, actions)
        if ty.name in _WITHOUT_DESTRUCTION:
            return DestructionPlan(ty, False)
        if ty.name == 'fn' and ty.size is None:
            return DestructionPlan(ty, False)
        if ty.name in {'Ptr', 'MutPtr', 'NullablePtr', 'NullableMutPtr', 'CFn'}:
            return DestructionPlan(ty, False)  # raw and C function pointers own nothing
        if ty.name == 'EnvPtr':
            # The environment buffer, not its address, owns the captures.
            return DestructionPlan(ty, False)
        raise ValueError(f'Unknown destruction type: {ty}')

    def _count(self, action):
        """The steps of an action: a test or an address, and the end of the value or all steps of its part."""
        nested = nested_plan(action)
        if nested is None: return 2
        if nested.ty not in self._steps: self._steps[nested.ty] = sum(self._count(part) for part in nested.actions)
        return 2 + self._steps[nested.ty]

    def ignored(self, drop) -> tuple:
        """What the drop at the start of an arm that ignores its owners ends: (tag, plan of its payload) if the arm
        has one variant, else (None, plan of the matched enum)."""
        plan, tags = self.plan(drop.attrs['type']), drop.attrs['arm_tags']
        payloads = {action.tag: action.payload for action in plan.actions if isinstance(action, OnVariant)}
        if drop.attrs['tag_known']: return tags[0], payloads[tags[0]]
        if plan.always: return None, plan
        return None, replace(plan, function=None, actions=tuple(action for action in plan.actions if not isinstance(action, OnVariant) or action.tag in tags))

    def calls_drop(self, ty) -> bool:
        """True when destroying ty runs a Cleanup body, so a second destruction is observable."""
        return bool(self.drop_functions(ty))

    def drop_functions(self, ty) -> tuple[str, ...]:
        """The Cleanup bodies that destroying ty may run, each once, in plan order."""
        known = self._drops.get(ty)  # one hash of the type on a hit
        if known is not None:
            return known
        found, pending = {}, list(reversed(self.plan(ty).actions))
        while pending:
            action = pending.pop()
            if isinstance(action, CallDrop): found[action.function] = None
            nested = nested_plan(action)
            if nested is not None: pending.extend(reversed(nested.actions))
        known = self._drops[ty] = tuple(found)
        return known


@dataclass(frozen=True)
class Owner:
    value: object
    ty: Ty
    temporary: bool = False
    forgotten: bool = False
    # The IR node whose value a temporary owner holds, so a move of that node
    # forgets this owner whatever local the backend copied its address into.
    identity: object = None


@dataclass(frozen=True)
class Deferred:
    expression: object
    environment: object
    capabilities: object


@dataclass
class Scope:
    owners: list[Owner] = field(default_factory=list)
    defers: list[Deferred] = field(default_factory=list)

    def add_owner(self, value, ty: Ty, temporary=False, identity=None) -> Owner:
        owner = Owner(value, ty, temporary, identity=identity)
        self.owners.append(owner)
        return owner

    def defer(self, expression, environment, capabilities) -> Deferred:
        """Shallow snapshot containers; expressions and contained values stay opaque."""
        deferred = Deferred(expression, copy(environment), copy(capabilities))
        self.defers.append(deferred)
        return deferred

    def mark(self) -> int:
        return len(self.owners)

    def release_temporaries(self, start: int) -> tuple[Owner, ...]:
        """Remove only temporaries since mark, returning reverse destruction order."""
        owners = self.owners
        if type(start) is not int or not 0 <= start <= len(owners):
            raise ValueError(f'Invalid owner mark: {start}')
        if start == len(owners):
            return ()  # nothing was registered since the mark
        suffix = owners[start:]
        owners[start:] = [owner for owner in suffix if not owner.temporary]
        return tuple([owner for owner in reversed(suffix) if owner.temporary and not owner.forgotten])


def join_owners(first, second):
    """Owners still tracked after both branches: a branch that moved one forgot it."""
    # A scope without owners at the first join point takes the second list as it is.
    return [[x if x.forgotten else y for x, y in zip(a, b)] + b[len(a):] if a else b[:]
            for a, b in zip(first, second)]


def owners_after(node, body, other):
    """Owners still tracked after an if. A branch whose end is never reached has no say:
    what it moved is still owned, and destroyed, on the path that goes on."""
    if body == other: return other
    leaves = diverges(node.attrs["body"])
    if leaves != diverges(node.attrs["else"]): return other if leaves else body
    return join_owners(body, other)


class CleanupScheduler:
    def __init__(self):
        self.scopes: list[Scope] = []

    def __len__(self):
        return len(self.scopes)

    @property
    def current(self) -> Scope:
        return self.scopes[-1]

    def push(self) -> Scope:
        scope = Scope()
        self.scopes.append(scope)
        return scope

    def pop(self) -> Scope:
        """Remove a scope after the caller has emitted its cleanup."""
        return self.scopes.pop()

    def forget(self, value=None, *, identity=None) -> None:
        """Stop tracking an owner the frontend proved moved or already destroyed.

        Only Cleanup owners are forgotten: E332 rules out a move on one of two paths that
        meet, so the emission point of the move or last-use drop decides it statically.
        A deferred call that takes an owner forgets it at each exit it is emitted for. That
        holds afterwards too: while the call is registered every later exit runs it as well.
        """
        for scope in self.scopes:
            scope.owners = [replace(owner, forgotten=True) if owner.value == value
                            or (identity is not None and owner.identity is identity) else owner
                            for owner in scope.owners]

    def renew(self, value) -> None:
        """Track an owner again: its binding got a new value after a move."""
        for scope in self.scopes:
            scope.owners = [replace(owner, forgotten=False) if owner.value == value and not owner.temporary else owner
                            for owner in scope.owners]

    def forgotten(self, value) -> bool:
        return any(owner.forgotten and owner.value == value for scope in self.scopes for owner in scope.owners)

    def snapshot(self):
        return [list(scope.owners) for scope in self.scopes]

    def restore(self, saved) -> None:
        for scope, owners in zip(self.scopes, saved):
            scope.owners = list(owners)

    @contextmanager
    def unchanged_owners(self):
        """Around a loop body: an outer Cleanup owner is moved only on a path that returns (E332),
        so after the loop it is owned as before."""
        saved = self.snapshot()
        yield
        self.restore(saved)

    def unwind(self, depth: int, pending_first: bool = False):
        """Yield inner-to-outer cleanup, without popping scopes or consuming entries.

        Owners are read after each scope's defers execute, allowing the caller to
        register and release deferred-expression temporaries between yielded items.
        Do not change the scope stack while iterating. With pending_first (a try
        that propagates) the pending arguments of each scope end before its defers.
        """
        if type(depth) is not int or not 0 <= depth <= len(self.scopes):
            raise ValueError(f'Invalid cleanup depth: {depth}')
        for scope in reversed(self.scopes[depth:]):
            if not scope.owners and not scope.defers:
                continue  # nothing is yielded for this scope, so nothing can register an owner in it
            pending = [owner for owner in reversed(scope.owners) if owner.temporary and not owner.forgotten] if pending_first else []
            yield from pending
            yield from reversed(scope.defers)
            # The owner list is read here, after the defers; each owner is filtered when it is reached.
            if pending:
                ended = {id(owner) for owner in pending}  # pending keeps them alive, so ids are identities
                for owner in reversed(scope.owners):
                    if not owner.forgotten and id(owner) not in ended:
                        yield owner
            else:
                for owner in reversed(scope.owners):
                    if not owner.forgotten:
                        yield owner
