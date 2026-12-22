"""Audit structured cleanup at the point where a backend emits an exit."""

from crank_lang.backends.shared.backend_cleanup import Deferred, Owner
from crank_lang.ir.pass_verify import failure


def _expected(scopes, propagating):
    """The destruction order in SPEC.md, evaluated as each defer is emitted."""
    for scope in reversed(scopes):
        pending = set()
        if propagating:
            for owner in scope.owners[::-1]:
                if owner.temporary and not owner.forgotten:
                    pending.add(id(owner))
                    yield owner
        for deferred in scope.defers[::-1]:
            yield deferred
        # A deferred expression may move a registered owner or alter the list
        # of temporaries. Consult the current ownership state, not a stale copy.
        for owner in scope.owners[::-1]:
            if not owner.forgotten and id(owner) not in pending:
                yield owner


def _describe(action):
    if isinstance(action, Deferred):
        return "deferred expression"
    if isinstance(action, Owner):
        return f"{'temporary ' if action.temporary else ''}owner of type {action.ty}"
    return type(action).__name__


def exit_actions(scheduler, depth, pending_first, function, site, edge, *, target=None):
    """Check each top-level action immediately before the backend emits it.

    A deferred expression can emit a nested failure edge. Each edge has its
    own iterator and observes the scheduler only when the edge is generated.
    """
    def reject(detail):
        failure("exit cleanup", function.value, site or function, f"{edge}: {detail}", target=target)

    propagating = edge == "typed-error propagation"
    if not 0 <= depth <= len(scheduler):
        reject(f"invalid scope depth {depth}")
    if edge in {"return", "typed-error propagation"} and depth != 0:
        reject("function exit must unwind its outermost scope")
    if propagating != pending_first:
        reject("pending temporary policy disagrees with the exit kind")
    stack = tuple(scheduler.scopes)
    scopes = stack[depth:]
    # A duplicated registration corrupts both the scheduler and the order
    # derived from its scopes. Check identity before trusting either list.
    seen = set()
    for scope in scopes:
        for action in (*scope.owners, *scope.defers):
            if id(action) in seen:
                reject(f"duplicate registration of {_describe(action)}")
            seen.add(id(action))
    actual = iter(scheduler.unwind(depth, pending_first))
    sentinel = object()
    for expected in _expected(scopes, propagating):
        action = next(actual, sentinel)
        if action is sentinel:
            reject(f"missing cleanup for {_describe(expected)}")
        if action is not expected:
            reject(f"unexpected cleanup for {_describe(action)} while expecting {_describe(expected)}")
        yield action
    extra = next(actual, sentinel)
    if extra is not sentinel:
        reject(f"unexpected additional cleanup for {_describe(extra)}")
    if tuple(map(id, scheduler.scopes)) != tuple(map(id, stack)):
        reject("scope stack changed during cleanup")


def return_steps(steps, function, site):
    """The C return plan must reach its cleanup exactly once before returning."""
    from crank_lang.backends.shared.backend_sequence import StepKind

    tail = StepKind.CLEANUP_ALL, StepKind.RETURN
    kinds = tuple(step.kind for step in steps)
    if kinds[-2:] != tail or any(kind in tail for kind in kinds[:-2]):
        failure("exit cleanup", function.value, site, "return: expected one cleanup before leaving the function")
