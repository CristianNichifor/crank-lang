"""Opt-in checks at concrete compiler boundaries. These checks never rewrite IR."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from crank_lang.frontend.frontend import Fault, Node, Token, Ty, expression_children
from crank_lang.ir.ir_verify import IRInvariantError


_target = ContextVar("ir_verification_target", default=None)


@contextmanager
def verification(target):
    token = _target.set(target)
    try:
        yield
    finally:
        _target.reset(token)


def enabled():
    return _target.get() is not None


def failure(stage, function, node, reason, *, target=None):
    if node is None or node.token is None:
        node = Node("verification", Token("id", "", 0, 0, 1, 1))
    raise IRInvariantError(
        f"{stage} [{target or _target.get()}], function {function}: {reason}", node)


def nodes(body):
    pending = list(reversed(body))
    pop, extend = pending.pop, pending.extend
    while pending:
        node = pop()
        yield node
        # Read after the yield: a consumer may have rewritten the node.
        attrs = node.attrs
        if "arms" in attrs:
            extend(reversed(attrs["arms"]))
        if "else" in attrs:
            extend(reversed(attrs["else"]))
        if "body" in attrs:
            extend(reversed(attrs["body"]))
        # Only a call or a node with fields has operands besides its children.
        operands = expression_children(node) if node.kind == "call" or "fields" in attrs else node.children
        if type(operands) is not list:
            operands = list(operands)
        if operands:
            extend(reversed(operands))


def _argument_type(want, got):
    if got is None:
        return False
    if want == got:
        return True
    if want.name == "slice" and got.name in {"array", "slice", "buffer"}:
        return want.elem == got.elem
    if want.name == got.name == "array":
        return want.size == got.size and _argument_type(want.elem, got.elem)
    if want.name == "error":
        return _argument_type(want.elem, got)
    if want.name in {"Ptr", "MutPtr", "NullablePtr", "NullableMutPtr", "CFn"}:
        from crank_lang.frontend.c_interop import pointer_converts
        return pointer_converts(want, got)
    return False


def result_payload(ir, stage, name, node, result):
    """Check each typed error tag even if the use and target agree."""
    from crank_lang.frontend.error_handlers import TEST_RESULT
    while isinstance(result, Ty) and result.name == "error":
        error = result.size
        if error is not None and result != TEST_RESULT:
            if (not isinstance(error, Ty) or error != Ty(error.name)
                    or error.name not in ir.records or not ir.records[error.name].attrs.get("error_enum")):
                failure(stage, name, node, "call result has an invalid error type")
        result = result.elem
    if not isinstance(result, Ty):
        failure(stage, name, node, "call lacks a concrete result type")
    return result


def _primitive(name):
    from crank_lang.frontend.builtin_registry import BUILTINS
    from crank_lang.frontend.c_interop import C_OPERATIONS
    from crank_lang.frontend.frontend import PTR_OPERATIONS
    from crank_lang.frontend.simd import OPERATIONS
    return (name in BUILTINS and name not in {"Buffer", "Id", "Slab", "[]", "closure_in", "context"}
            or name.startswith("@ptr.") and name[5:] in PTR_OPERATIONS
            or name.startswith("@simd.") and name[6:] in OPERATIONS
            or name.startswith("@c.") and name[3:] in C_OPERATIONS)


def concrete_calls(ir, stage, source_functions=()):
    if ir.imported:
        from crank_lang.ir.origin_verify import imported_origins
        imported_origins(ir, stage)
    from crank_lang.ir import dyn_dispatch_verify, dyn_rebind_verify, dyn_return_verify, indirect_verify
    dyn_dispatch_verify.verify(ir, stage)

    for name, fn in ir.functions.items():
        declared = states = None
        bound_calls, bindings = {}, {}
        for node in nodes(fn.children):
            if node.kind == "bind" and node.children:
                if node.attrs.get("dyn_trait") and not node.attrs.get("dyn_mut"):
                    dyn_rebind_verify.rebound(ir, stage, name, node)
                identity = node.attrs.get("binding")
                if identity is not None:
                    bindings[identity] = node
                value = node.children[0]
                if value.kind == "call":
                    bound_calls[id(value)] = identity
                elif ((value.kind == "prefix" and value.value == "try")
                      or (value.kind == "binary" and value.value == "catch")):
                    # A successful unwrapping still borrows the erased receiver.
                    # Both arms of a catch can contribute a lender.
                    for arm in value.children:
                        if arm.kind == "call":
                            target = ir.functions.get(arm.attrs.get("callee"))
                            if target and target.attrs.get("dyn_loan") == "caller":
                                bound_calls[id(arm)] = identity
            if node.kind == "return" and fn.attrs.get("dyn_return"):
                dyn_return_verify.returned(ir, stage, fn, node)
            if node.kind == "function_ref":
                indirect_verify.reference(ir, stage, name, node)
            if node.kind != "call":
                continue
            if (not node.children or node.children[0].kind != "name"
                    or not isinstance(node.children[0].value, str) or node.children[0].children):
                failure(stage, name, node, "invalid concrete call head")
            if "indirect" in node.attrs or str(node.attrs.get("callee", "")).startswith("fn value "):
                if declared is None:
                    declared = indirect_verify.declarations(fn)
                indirect_verify.indirect(ir, stage, fn, node, declared)
                continue
            callee, args = ir.call_parts(node)
            if node.attrs.get("callee") != callee:
                failure(stage, name, node, "concrete call names a different callee")
            if states is None and args and args[0].kind == "function_ref":
                from crank_lang.ir.origin_verify import DescriptorDefinitions
                states = DescriptorDefinitions(fn, ir)
            indirect_verify.receiver(ir, stage, name, node, args, bound_calls.get(id(node)), bindings, states)
            target = ir.functions.get(callee) or ir.foreign_functions.get(callee)
            if target is None:
                if callee in source_functions or not _primitive(callee):
                    failure(stage, name, node, f"unresolved concrete instance of {callee}")
                continue
            if target.value != callee:
                failure(stage, name, node, "concrete call target disagrees with its declaration")
            if target.attrs.get("dyn_loan") == "caller":
                dyn_dispatch_verify.borrowed_binding(ir, stage, fn, node, args, bound_calls.get(id(node)))
            if target.attrs.get("dyn_return"):
                dyn_return_verify.bound(ir, stage, name, node, args, bound_calls.get(id(node)))
            params = target.attrs["params"]
            if len(args) != len(params):
                failure(stage, name, node, f"concrete call to {callee} has the wrong arity")
            if node.attrs.get("resolved") != target.attrs["return"]:
                failure(stage, name, node, f"concrete call to {callee} disagrees with its result type")
            result_payload(ir, stage, name, node, target.attrs["return"])
            for index, (arg, param) in enumerate(zip(args, params)):
                mutable = arg.kind == "prefix" and arg.value == "mut"
                readonly = param.attrs.get("readonly")
                if (mutable != bool(param.attrs.get("mutable")) or mutable and (readonly or len(arg.children) != 1)
                        or arg.kind == "prefix" and arg.value == "ref" and param.attrs["type"].name != "ref"):
                    failure(stage, name, arg, f"concrete operand for {callee} has the wrong borrow mode")
                if mutable:
                    arg = arg.children[0]
                got, want = arg.attrs.get("resolved"), param.attrs["type"]
                injected = (mutable and want.name == "Allocator" and got is not None
                            and got.name in {"Arena", "Allocator", "NativeAllocator", "SystemAllocator"}
                            and node.attrs.get("allocator_injections", {}).get(index) == got)
                place = arg.kind in {"name", "member", "index", "enum_borrow", "deref"}
                if mutable and not (place or arg.kind == "slice" and want.name == "slice" or arg.attrs.get("raw_mutable")):
                    failure(stage, name, arg, f"mutable operand for {callee} requires storage")
                if (mutable or readonly and place) and not injected and want.name != "slice" and want != got:
                    failure(stage, name, arg, f"borrowed operand for {callee} disagrees with storage type")
                if not injected and not _argument_type(want, got):
                    failure(stage, name, arg, f"concrete operand for {callee} has type {got}, expected {want}")


def structural(ir, stage):
    from crank_lang.ir.ir_verify import verify_ir

    try:
        verify_ir(ir)
    except IRInvariantError as error:
        if not enabled():
            raise
        for name, fn in ir.functions.items():
            if error.node is fn or any(error.node is node for node in (*fn.attrs["params"], *nodes(fn.children))):
                break
        else:
            name = error.node.value or "<module>"
        reason = error.diagnostic.message.removeprefix("Compiler IR invariant: ")
        failure(stage, name, error.node, reason)
    if enabled() and ir.binding_info:
        from crank_lang.ir import loop_verify
        from crank_lang.ir.allocator_verify import verify_providers
        from crank_lang.ir.origin_verify import OriginEvidence
        from crank_lang.ir.place_verify import verify_places
        from crank_lang.ir.shared_bodies import SharedBodies

        # These replays only read the IR, so they share where its nodes are.
        # The listing ends with this call: the next one walks the IR again.
        bodies = SharedBodies()
        # Cached IR can be supplied directly, and even fresh IR has gone
        # through cleanup insertion since the original brand analysis.
        slab_proofs(ir, bodies)
        verify_providers(ir, stage, bodies)
        verify_places(ir, stage, bodies)
        OriginEvidence(ir, stage, verify_drops=True, bodies=bodies)
        for fn in ir.functions.values():
            loop_verify.ranges(fn, stage, bodies.of(fn))


class CleanupEvidence:
    """Compare the planned last-use actions with what the pass actually inserts."""

    def __init__(self, ir):
        from crank_lang.ir.origin_verify import OriginEvidence
        from crank_lang.semantics.liveness import live_block

        self.origins = OriginEvidence(ir, "drop insertion origin replay")
        self.before = {}
        self.retained = {}
        self.planned = {}
        for name, fn in ir.functions.items():
            body = tuple(nodes(fn.children))
            self.before[name] = body
            # Recompute the obligation on private nodes instead of accepting
            # the live_after metadata the drop planner is about to consume.
            copied = deepcopy(fn.children)
            live_block(copied)
            for original, replayed in zip(body, nodes(copied), strict=True):
                if "live_after" in replayed.attrs:
                    self.retained[id(original)] = (
                        set(replayed.attrs["live_after"])
                        | set(replayed.attrs["deferred_live"])
                        | set(original.attrs.get("task_keeps", ()))
                    )

    def record(self, statement, binding):
        self.planned.setdefault(id(statement), []).append(binding)

    def verify(self, ir):
        from crank_lang.semantics.liveness import effective_live

        stage = "drop insertion"
        for name, original in self.before.items():
            fn = ir.functions[name]
            retained = [id(node) for node in nodes(fn.children)
                        if node.kind != "drop" or not node.attrs.get("automatic")]
            # A drop follows its entire statement subtree in the same block.
            # The evidence comparison is done block by block to retain that edge.
            if retained != [id(node) for node in original]:
                failure(stage, name, fn, "cleanup rewrite removed or reordered source operations")
            for node in original:
                actions = self.planned.get(id(node))
                if actions is None:
                    continue
                obligation = self.retained.get(id(node))
                if obligation is None:
                    failure(stage, name, node, "automatic cleanup lacks liveness evidence")
                live = effective_live(ir, obligation) | self.origins.retained(node, obligation)
                for binding in actions:
                    if binding in live:
                        label = ir.binding_info[binding]["name"]
                        failure(stage, name, node, f"automatic cleanup would destroy live binding {label!r}")
            self._verify_blocks(name, fn.children)

    def _verify_blocks(self, name, body):
        previous = None
        actions = []
        for node in [*body, None]:
            if node is not None and node.kind == "drop" and node.attrs.get("automatic"):
                if previous is None:
                    failure("drop insertion", name, node, "automatic cleanup has no predecessor statement")
                actions.append(node.attrs.get("binding"))
                continue
            if previous is not None and actions != self.planned.get(id(previous), []):
                failure("drop insertion", name, previous, "missing, duplicate or reordered automatic cleanup")
            if node is not None:
                for key in ("body", "else"):
                    self._verify_blocks(name, node.attrs.get(key, ()))
            previous = node
            actions = []


def slab_proofs(ir, bodies=None):
    """Derive slab brands on a private copy without trusting existing proof tags."""
    originals = [(name, node) for name, fn in ir.functions.items()
                 for node in (nodes(fn.children) if bodies is None else bodies.of(fn)) if node.attrs.get("proof") == "slab-brand"]
    if not originals:
        return
    from crank_lang.semantics.origins import analyze_brands

    copied = deepcopy(ir)
    candidates = [node for fn in copied.functions.values() for node in nodes(fn.children)
                  if node.attrs.get("proof") == "slab-brand"]
    for node in candidates:
        node.attrs.pop("proof", None)
    try:
        analyze_brands(copied)
    except Fault as fault:
        name, original = next(((name, node) for name, node in originals
                               if node.token == fault.diagnostic.token), originals[0])
        failure("slab-brand proof", name, original, fault.diagnostic.message)
    for (name, original), candidate in zip(originals, candidates, strict=True):
        if candidate.attrs.get("proof") != "slab-brand":
            failure("slab-brand proof", name, original, "unchecked index has no rederived brand evidence")


def pruned_functions(before, after, stage, *, target=None):
    from crank_lang.ir.task_verify import sites
    from crank_lang.semantics.host_uses import HostUses

    graph = HostUses(before)
    alive = after.functions
    roots = set(before.exports.values()) | {fn.value for fn in before.tests} | ({"main"} & before.functions.keys())
    for name in sorted(roots - alive.keys()):
        failure(stage, name, before.functions.get(name), "entry definition was removed", target=target)
    for name in sorted(after.task_functions - alive.keys()):
        failure(stage, name, before.functions.get(name), "task table names a missing definition", target=target)
    for name, fn in alive.items():
        current = sites(after, name, stage, target=target)
        if name in before.functions:
            if name in after.task_functions or name in before.task_functions:
                if current != sites(before, name, stage, target=target):
                    failure(stage, name, fn, "pruning changed a task identity or worker", target=target)
            for edge in graph.direct(name)[1]:
                if edge.target not in alive:
                    failure(stage, name, edge.node, f"retained operation names removed definition {edge.target}", target=target)
        for node in nodes(fn.children):
            if node.kind == "function_ref" and node.value not in alive and node.value not in after.imported:
                failure(stage, name, node, f"function value names missing definition {node.value}", target=target)


def wasm_body(stage, function, node, code, locals_count, module, *, dead=(), lines=()):
    from crank_lang.backends.direct_wasm.wasm_code import (
        BLOCK, BR, BR_IF, BR_TABLE, CALL, ELSE, END, GLOBAL_GET, GLOBAL_SET, IF,
        LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP, Unsupported, decode_structure,
    )
    from crank_lang.backends.shared.resource_profile import _Reader

    def invalid(reason):
        failure(stage, function, node, reason, target="direct-wasm")

    try:
        instructions = decode_structure(code)
    except Unsupported as error:
        invalid(f"missing instruction validation evidence ({error})")
    depth, pc = [], 0
    boundaries = set()
    for op, index, raw in instructions:
        boundaries.add(pc)
        pc += len(raw)
        if op in (LOCAL_GET, LOCAL_SET, LOCAL_TEE) and index >= locals_count:
            invalid(f"Wasm local {index} is outside the {locals_count} declared slots")
        if op in (GLOBAL_GET, GLOBAL_SET) and index >= len(module._globals):
            invalid(f"Wasm global {index} is not declared")
        if op == CALL and (index >= len(module._functions) or index in dead):
            invalid(f"Wasm call names missing function {index}")
        if op == 0x11:
            operand = _Reader(raw[1:])
            if operand.leb() >= len(module._signatures) or operand.leb() != 0:
                invalid("Wasm indirect call has an invalid signature or table index")
        if op in (BR, BR_IF) and index > len(depth):
            invalid(f"Wasm branch depth {index} has no enclosing target")
        if op == BR_TABLE:
            operand = _Reader(raw[1:])
            if any(operand.leb() > len(depth) for _ in range(operand.leb() + 1)):
                invalid("Wasm branch table has a missing target")
        if op in (BLOCK, LOOP, IF):
            depth.append(op)
        elif op == ELSE:
            if not depth or depth[-1] != IF:
                invalid("Wasm else has no unmatched if")
            depth[-1] = ELSE
        elif op == END:
            if not depth:
                invalid("Wasm body has an unmatched end")
            depth.pop()
    if depth:
        invalid("Wasm body has an unclosed control block")
    for offset, file, line in lines:
        if offset not in boundaries or not file or line < 1:
            invalid("Wasm statement source range does not start on an instruction")


def wasm_module(stage, backend):
    from crank_lang.backends.shared.resource_profile import _Reader

    module = backend.module
    names = {index: name for name, index in backend.functions.items()}
    for index in (*module._table, *(index for kind, index in module._exports.values() if kind == 0),
                  *module._function_names, *module._local_names, *module._places):
        if not 0 <= index < len(module._functions):
            failure(stage, names.get(index, f"Wasm index {index}"), None,
                    "table, export or debug data names a missing function", target="direct-wasm")
    for index in range(len(module._imports), len(module._functions)):
        name = names.get(index, f"Wasm index {index}")
        fn = backend.ir.functions.get(name)
        if index not in module._bodies:
            failure(stage, name, fn, "Wasm definition has no body", target="direct-wasm")
        try:
            reader = _Reader(module._bodies[index])
            count = len(module._signatures[module._functions[index]][0])
            for _ in range(reader.leb()):
                count += reader.leb()
                if reader.byte() not in (0x7f, 0x7e, 0x7d, 0x7c, 0x7b):
                    failure(stage, name, fn, "unknown Wasm local carrier", target="direct-wasm")
        except (ValueError, IndexError) as error:
            failure(stage, name, fn, f"invalid Wasm function declaration ({error})", target="direct-wasm")
        if not reader or reader.data[-1] != 0x0b:
            failure(stage, name, fn, "Wasm function lacks its terminating end", target="direct-wasm")
        if any(not 0 <= slot < count for slot in module._local_names.get(index, ())):
            failure(stage, name, fn, "Wasm debug name refers to an undeclared local", target="direct-wasm")
        start = reader.pos
        lines = [(offset - start, file, line) for offset, file, line in module._lines.get(index, ())]
        wasm_body(stage, name, fn, reader.data[start:-1], count, module, lines=lines)


def task_handles(ir, stage, *, table=True):
    """The first replay runs before origin analysis constructs the task table."""
    from crank_lang.ir.task_verify import sites

    if table:
        for name in sorted(ir.task_functions - ir.functions.keys()):
            failure(stage, name, None, "task table names a missing definition")
    for name in ir.functions:
        sites(ir, name, stage, table=table)
