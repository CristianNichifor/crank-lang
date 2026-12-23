"""Preserve provider selection and evaluation order through allocator lowering."""
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_POSITIONS, ARENA_FORMS
from crank_lang.ir.pass_verify import failure, nodes


class AllocatorEvidence:
    """Snapshot calls before the pass can erase explicit heap authorities."""

    def __init__(self, ir):
        self.calls = {}
        for name, fn in ir.functions.items():
            for node in nodes(fn.children):
                if node.kind != "call":
                    continue
                op, args = ir.call_parts(node)
                if op != "arena" and op not in ALLOCATOR_FORMS:
                    continue
                at = ALLOCATOR_POSITIONS.get(op, 0)
                if at >= len(args) or args[at].kind != "prefix" or args[at].value != "mut":
                    continue  # already lowered function from a previous compilation
                operand = args.pop(at)
                provider = operand.attrs.get("allocator_provider_type")
                if (not provider or len(operand.children) != 1 or operand.children[0].kind != "name"
                        or operand.children[0].attrs.get("resolved") != provider):
                    failure("allocator selection", name, operand, "missing or inconsistent provider evidence")
                if provider.name != "SystemAllocator":
                    direct = ARENA_FORMS.get(op) if provider.name == "Arena" else None
                    op = direct or ALLOCATOR_FORMS.get(op)
                    args.insert(0, operand)
                self.calls.setdefault(name, []).append((node, op, args))

    def verify(self, ir):
        for name, expected in self.calls.items():
            fn = ir.functions.get(name)
            calls = {id(node) for node, _, _ in expected}
            retained = [] if fn is None else [id(n) for n in nodes(fn.children) if id(n) in calls]
            if retained != [id(node) for node, _, _ in expected]:
                failure("allocator lowering", name, expected[0][0], "missing, reordered or duplicate allocation")
            for node, op, args in expected:
                actual, operands = ir.call_parts(node)
                if not op or actual != op or node.attrs.get("callee") != op:
                    failure("allocator lowering", name, node, "operation disagrees with allocator provider")
                if len(args) != len(operands) or any(x is not y for x, y in zip(args, operands)):
                    failure("allocator lowering", name, node, "allocator rewrite changed operand order")


def verify_providers(ir, stage, bodies=None):
    """Recheck retained authorities even when the lowering pass was skipped."""
    from crank_lang.frontend.frontend import ALLOCATOR_NAMES, ALLOCATOR_TYPES

    for name, fn in ir.functions.items():
        for node in nodes(fn.children) if bodies is None else bodies.of(fn):
            if node.kind != "call":
                continue
            op, args = ir.call_parts(node)
            if op not in ALLOCATOR_NAMES:
                continue
            operand = args[0] if args else None
            provider = operand and operand.attrs.get("allocator_provider_type")
            if (not provider or provider.name not in ALLOCATOR_TYPES or provider.name == "SystemAllocator"
                    or operand.kind != "prefix" or operand.value != "mut" or len(operand.children) != 1
                    or operand.children[0].kind != "name" or operand.children[0].attrs.get("resolved") != provider):
                failure(stage, name, node, "lowered allocation lacks matching provider authority")
            source = ALLOCATOR_NAMES[op]
            direct = ARENA_FORMS.get(source) if provider.name == "Arena" else None
            if op != (direct or ALLOCATOR_FORMS[source]):
                failure(stage, name, node, "lowered allocation uses the wrong provider operation")
