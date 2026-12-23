"""Target-neutral execution recipes for the structured typed IR backend.

Emit steps in order, preserving nested BRANCH bodies. Indices address the
caller's operands, never AST nodes retained by a plan. The emitter keeps original
evaluated values separately from adapted/prepared slots: CLEAR_SOURCE always
clears the original value. Expressions can exit through `try`; no subsequent
step on that path executes. These are recipes, not an expression interpreter.

STAGE_OWNER captures the adapted argument in a cleanup-tracked temporary before
CLEAR_SOURCE invalidates the original. HANDOFF_OWNER copies that pending owner
to an untracked call value and clears the pending temporary. It cannot evaluate
language expressions or fail. INVOKE follows all handoffs without intervening
fallible work. Context lookup and call-result capture remain emitter concerns.

MUTABLE_PLACE resolves a place once; CAPTURE_ADDRESS freezes its address before
later operands run. Mutable slice arguments instead ADAPT then CAPTURE_VALUE.
BORROW includes view adaptation/capture, as in the existing backend's borrow.
CAPTURE_RESULT builds a constructor from all evaluated slots. CAPTURE_RETURN
captures the adapted return value without registering it for local cleanup.
INITIALIZE_RESULT selects lhs (and/or) or lhs success payload (catch); void
results require no storage. SET_RESULT likewise does nothing for void results.
CLEANUP_BRANCH cleans the scope opened by ENTER_SCOPE and closes that scope;
CLEANUP_ALL runs function cleanup. A BRANCH must emit its body only under its
gate; cleanup of an early exit remains the expression emitter's responsibility.

MARK_TEMPORARIES saves the current scope and its temporary checkpoint locally
to this recipe invocation. RELEASE_TEMPORARIES releases only new temporaries in
that marked scope, preserving existing owners and defers. Capture the condition
result before release; the caller tests it only after the recipe completes.
Nested expression recipes must not overwrite an outer recipe's checkpoint.
"""

from dataclasses import dataclass
from enum import Enum

from crank_lang.frontend.frontend import Ty, BOOL, VOID
from crank_lang.semantics.ownership import owns


class StepKind(Enum):
    MARK_TEMPORARIES = "mark_temporaries"
    RELEASE_TEMPORARIES = "release_temporaries"
    EVALUATE = "evaluate"
    BORROW = "borrow"
    READONLY_BORROW = "readonly_borrow"
    MUTABLE_PLACE = "mutable_place"
    CAPTURE_ADDRESS = "capture_address"
    ADAPT = "adapt"
    CAPTURE_VALUE = "capture_value"
    STAGE_OWNER = "stage_owner"
    CLEAR_SOURCE = "clear_source"
    HANDOFF_OWNER = "handoff_owner"
    INVOKE = "invoke"
    CAPTURE_RESULT = "capture_result"
    SNAPSHOT = "snapshot"
    COMBINE = "combine"
    STORE = "store"
    CAPTURE_RETURN = "capture_return"
    EMPTY_RETURN = "empty_return"
    CLEANUP_ALL = "cleanup_all"
    RETURN = "return"
    INITIALIZE_RESULT = "initialize_result"
    BRANCH = "branch"
    ENTER_SCOPE = "enter_scope"
    SET_RESULT = "set_result"
    CLEANUP_BRANCH = "cleanup_branch"


class Gate(Enum):
    TRUE = "true"
    FALSE = "false"
    FAILED = "failed"


@dataclass(frozen=True)
class Parameter:
    ty: Ty
    mutable: bool = False
    readonly: bool = False


@dataclass(frozen=True)
class Step:
    kind: StepKind
    index: int | None = None
    source_type: Ty | None = None
    target_type: Ty | None = None
    operator: str | None = None
    gate: Gate | None = None
    body: tuple["Step", ...] = ()


# Steps without an operand or type are the same value in every plan. Plans
# hold them by reference: a Step is frozen and holds no node, so sharing one
# is not state. Consumers compare steps by value, never by identity.
_MARK_TEMPORARIES = Step(StepKind.MARK_TEMPORARIES)
_RELEASE_TEMPORARIES = Step(StepKind.RELEASE_TEMPORARIES)
_INVOKE = Step(StepKind.INVOKE)
_ENTER_SCOPE = Step(StepKind.ENTER_SCOPE)
_CLEANUP_BRANCH = Step(StepKind.CLEANUP_BRANCH)
_RETURN_TAIL = (Step(StepKind.CLEANUP_ALL), Step(StepKind.RETURN))
_GATES = {"and": Gate.TRUE, "or": Gate.FALSE, "catch": Gate.FAILED}


def plan_eager(types) -> tuple[Step, ...]:
    """Evaluate operands once, left to right; caller then applies its operation."""
    return tuple(Step(StepKind.EVALUATE, i, ty) for i, ty in enumerate(types))


def plan_condition(source_type: Ty) -> tuple[Step, ...]:
    """Capture a checked boolean condition, releasing its owners before testing."""
    if source_type != BOOL:
        raise ValueError("Condition must have boolean type")
    return (_MARK_TEMPORARIES,
            Step(StepKind.EVALUATE, 0, source_type),
            Step(StepKind.INITIALIZE_RESULT, 0, source_type, BOOL),
            _RELEASE_TEMPORARIES)


def plan_constructor(types, result_type: Ty) -> tuple[Step, ...]:
    """Array elements, record fields in source order, or zero/one enum payload."""
    types = tuple(types)
    return (plan_eager(types)
            + (Step(StepKind.CAPTURE_RESULT, target_type=result_type),)
            + tuple(Step(StepKind.CLEAR_SOURCE, i, ty) for i, ty in enumerate(types)))


def plan_call(source_types, parameters, records) -> tuple[Step, ...]:
    """Plan an ordinary resolved call, with comptime parameters already erased.

    source_types describe actual expressions (unwrap mutable argument prefixes).
    records is the IR record/enum mapping used by ownership. No nodes or mapping
    are retained. The final INVOKE captures the result in the emitter as usual.
    """
    sources, params = tuple(source_types), tuple(parameters)
    if len(sources) != len(params):
        raise ValueError("Call argument and parameter counts differ")
    steps, handoffs = [], []
    add = steps.append
    for i, source in enumerate(sources):
        param = params[i]
        target = param.ty
        if param.readonly:
            if param.mutable: raise ValueError("A parameter cannot be mutable and readonly")
            add(Step(StepKind.READONLY_BORROW, i, source, target))
        elif param.mutable:
            add(Step(StepKind.MUTABLE_PLACE, i, source, target))
            if target.name == "slice":
                add(Step(StepKind.ADAPT, i, source, target))
                add(Step(StepKind.CAPTURE_VALUE, i, source, target))
            else:
                add(Step(StepKind.CAPTURE_ADDRESS, i, source, target))
        elif target.name == "slice":
            add(Step(StepKind.BORROW, i, source, target))
        else:
            add(Step(StepKind.EVALUATE, i, source, target))
            add(Step(StepKind.ADAPT, i, source, target))
            if owns(target, records):
                add(Step(StepKind.STAGE_OWNER, i, source, target))
                add(Step(StepKind.CLEAR_SOURCE, i, source, target))
                handoffs.append(Step(StepKind.HANDOFF_OWNER, i, target, target))
    steps += handoffs
    add(_INVOKE)
    return tuple(steps)


def plan_assignment(source_type: Ty, target_type: Ty,
                    operator: str = "=") -> tuple[Step, ...]:
    """Indices 0/1 mean destination/RHS; snapshot precedes any RHS effects."""
    if operator not in {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="}:
        raise ValueError(f"Unsupported assignment operator: {operator!r}")
    steps = [Step(StepKind.MUTABLE_PLACE, 0, target_type, target_type),
             Step(StepKind.CAPTURE_ADDRESS, 0, target_type, target_type)]
    if target_type.name == "slice":
        if operator != "=":
            raise ValueError("Slice descriptors only support plain assignment")
        # A descriptor points at the RHS storage, not a copied array temporary.
        return tuple(steps + [Step(StepKind.BORROW, 1, source_type, target_type),
                              Step(StepKind.STORE, 1, target_type, target_type)])
    if operator != "=":
        steps.append(Step(StepKind.SNAPSHOT, 0, target_type, target_type))
    steps.append(Step(StepKind.EVALUATE, 1, source_type))
    if operator != "=":
        steps.append(Step(StepKind.COMBINE, 1, source_type, target_type,
                          operator=operator[:-1]))
    steps.extend((Step(StepKind.ADAPT, 1, source_type, target_type),
                  Step(StepKind.STORE, 1, source_type, target_type)))
    return tuple(steps)


def plan_return(source_type: Ty | None, target_type: Ty) -> tuple[Step, ...]:
    """EMPTY_RETURN produces void or an empty success error union as appropriate."""
    if source_type is None:
        steps = (Step(StepKind.EMPTY_RETURN, target_type=target_type),)
    elif target_type.name == "slice":
        steps = (Step(StepKind.BORROW, 0, source_type, target_type),
                 Step(StepKind.CAPTURE_RETURN, 0, target_type, target_type))
    elif source_type == target_type == VOID:
        # A void call runs; there is no value to keep.
        steps = (Step(StepKind.EVALUATE, 0, source_type), Step(StepKind.EMPTY_RETURN, target_type=target_type))
    else:
        steps = (Step(StepKind.EVALUATE, 0, source_type),
                 Step(StepKind.ADAPT, 0, source_type, target_type),
                 Step(StepKind.CAPTURE_RETURN, 0, source_type, target_type),
                 Step(StepKind.CLEAR_SOURCE, 0, source_type))
    return steps + _RETURN_TAIL


def plan_short_circuit(operator: str, left_type: Ty,
                       result_type: Ty) -> tuple[Step, ...]:
    """RHS index 1 exists only inside the conditional branch's cleanup scope."""
    gate = _GATES.get(operator)
    if gate is None:
        raise ValueError(f"Unsupported short-circuit operator: {operator!r}")
    body = (_ENTER_SCOPE,
            Step(StepKind.EVALUATE, 1, result_type),
            Step(StepKind.SET_RESULT, 1, result_type, result_type),
            Step(StepKind.CLEAR_SOURCE, 1, result_type),
            _CLEANUP_BRANCH)
    steps = (Step(StepKind.EVALUATE, 0, left_type),
             Step(StepKind.INITIALIZE_RESULT, 0, left_type, result_type,
                  operator=operator),
             Step(StepKind.BRANCH, 0, left_type, result_type,
                  gate=gate, body=body))
    if operator == "catch":
        steps += (Step(StepKind.CLEAR_SOURCE, 0, left_type),)
    return steps


def plan_move(ty: Ty, records) -> tuple[Step, ...]:
    """Capture operand 0 into values[0], then invalidate its owning source.

    The frontend validates move eligibility. CAPTURE_VALUE registers an owning
    result for cleanup until its consumer transfers it; this is not a handoff.
    Non-owning types need no source invalidation.
    """
    steps = (Step(StepKind.MUTABLE_PLACE, 0, ty, ty),
             Step(StepKind.CAPTURE_VALUE, 0, ty, ty))
    if owns(ty, records):
        steps += (Step(StepKind.CLEAR_SOURCE, 0, ty),)
    return steps
