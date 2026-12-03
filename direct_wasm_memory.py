"""Addressable value/error lowering using statically reserved shadow-stack frames.

Every expression aggregate is a snapshot address, except explicit borrow/place
operations. Frame slots are allocated at compile time, including loop temporaries.
Frames descend within the single bounded memory; normal returns restore the old
pointer. Export wrappers in direct_wasm reset it after traps. Internal calls never
reset it. Scalar-only public exports cannot expose frame pointers. The only host
callback is fallible-main output, after guest frames unwind and its descriptor is
captured in Wasm locals. External mutation of exported memory is unsupported.
"""
from frontend import Ty, VOID, BOOL
from backend_sequence import plan_call, Parameter, StepKind
from wasm_abi import SCALARS, is_aggregate, signature, align, STACK_BOTTOM, STACK_TOP, ALIGNMENT
from wasm_binary import (OP, BLOCK_VOID, VALTYPE, uleb, const, call, local_get,
                         local_set, global_get, global_set, memory_op,
                         memory_copy, memory_fill)
from direct_wasm import FunctionEmitter


def add_offset(address, offset):
    return address if not offset else address + const(offset, "i32") + OP["i32.add"]


def load(ty, offset=0):
    op = "i32.load8_u" if ty.name in {"u8", "bool"} else SCALARS[ty.name] + ".load"
    return memory_op(op, offset=offset)


def store(ty, offset=0):
    op = "i32.store8" if ty.name in {"u8", "bool"} else SCALARS[ty.name] + ".store"
    return memory_op(op, offset=offset)


def trap_if(condition):
    return condition + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]


class MemoryEmitter(FunctionEmitter):
    def __init__(self, backend, fn):
        self.backend, self.fn = backend, fn
        self.params = fn.attrs["params"]
        self.param_count = len(signature(fn)[0])
        self.locals, self.labels, self.env = [], [], {}
        self.frame_size = 0
        self.frame = self.local(Ty("u32"))
        self.setup = b""
        first = int(is_aggregate(fn.attrs["return"]))
        for i, p in enumerate(self.params, first):
            ty = p.attrs["type"]
            if p.attrs["mutable"] and ty.name != "slice":
                self.env[p.value] = local_get(i)
            else:
                # Slice descriptors copy even for mutable parameters; their data
                # pointer still refers to the caller's backing storage.
                address = self.slot(ty)
                self.env[p.value] = address
                self.setup += self.write(address, local_get(i), ty)

    def local(self, ty):
        index = self.param_count + len(self.locals)
        self.locals.append("i32" if is_aggregate(ty) else SCALARS[ty.name])
        return index

    def layout(self, ty):
        return self.backend.layouts.layout(ty, "wasm32")

    def slot(self, ty):
        layout = self.layout(ty)
        offset = align(self.frame_size, layout.alignment)
        self.frame_size = offset + layout.size
        if self.frame_size >= 1 << 32:
            self.backend.fail(self.fn, "function frame exceeds wasm32 address space")
        return add_offset(local_get(self.frame), offset)

    def write(self, destination, value, ty):
        if is_aggregate(ty):
            return destination + value + const(self.layout(ty).size, "i32") + memory_copy()
        return destination + value + store(ty)

    def read(self, address, ty):
        if ty == VOID:
            return b""
        if not is_aggregate(ty):
            return address + load(ty)
        snapshot = self.slot(ty)
        return self.write(snapshot, address, ty) + snapshot

    def zero(self, address, ty):
        return address + const(0, "i32") + const(self.layout(ty).size, "i32") + memory_fill()

    def adapt(self, value, source, target):
        """Adapt a pre-evaluated value, preserving recursively typed successes."""
        if source == target:
            return value
        if target.name == "error":
            payload = self.adapt(value, source, target.elem)
            if target.elem == VOID:
                evaluated, slot = payload, None
            else:
                evaluated, slot = self.capture(payload, target.elem)
            result = self.slot(target)
            code = evaluated + self.zero(result, target)
            if slot is not None:
                code += self.write(add_offset(result, self.layout(target).offset("value")), local_get(slot), target.elem)
            return code + result
        if source.name == target.name == "array" and source.size == target.size:
            code, original = self.capture(value, source)
            result = self.slot(target)
            index = self.local(Ty("usize"))
            code += self.zero(result, target) + const(0, "i64") + local_set(index)
            code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            code += local_get(index) + const(target.size, "i64") + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
            item = self.read(self.element(local_get(original), source, local_get(index)), source.elem)
            adapted = self.adapt(item, source.elem, target.elem)
            code += self.write(self.element(result, target, local_get(index)), adapted, target.elem)
            code += local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
            return code + OP["br"] + uleb(0) + OP["end"] + OP["end"] + result
        self.backend.fail(self.fn, f"unsupported value adaptation from {source} to {target}")

    def expression_as(self, node, target):
        if target.name == "slice":
            return self.borrow(node, target)
        return self.adapt(self.expr(node), node.attrs["resolved"], target)

    def error_value(self, ty, message):
        code, text = self.capture(message, Ty("str"))
        result = self.slot(ty)
        code += self.zero(result, ty)
        code += result + const(1, "i32") + store(Ty("i32"), self.layout(ty).offset("failed"))
        code += self.write(add_offset(result, self.layout(ty).offset("error")), local_get(text), Ty("str"))
        return code + result

    def equal_values(self, left, right, node):
        left_type, right_type = left.attrs["resolved"], right.attrs["resolved"]
        code, first = self.capture(self.expr(left), left_type)
        if left_type.name == "error":
            value = self.expression_as(right, left_type)
            right_type = left_type
        else:
            value = self.expr(right)
        part, second = self.capture(value, right_type)
        code += part + local_get(first) + local_get(second)
        return code + call(self.backend.equality(left_type, right_type, node))

    def epilogue(self):
        # Size is patched after all expression slots have been reserved.
        # Use a dedicated local holding the original incoming pointer instead.
        return local_get(self.saved_sp) + global_set(self.backend.stack_global)

    def generate(self):
        self.saved_sp = self.local(Ty("u32"))
        body = self.block(self.fn.children)
        if self.fn.attrs["return"] == VOID:
            body += self.epilogue()
        else:
            body += OP["unreachable"]
        size = align(max(self.frame_size, 1), ALIGNMENT)
        if size >= 1 << 32:
            self.backend.fail(self.fn, "aligned function frame exceeds wasm32 address space")
        prologue = global_get(self.backend.stack_global) + local_set(self.saved_sp)
        prologue += trap_if(local_get(self.saved_sp) + const(STACK_BOTTOM, "i32") + OP["i32.lt_u"])
        prologue += trap_if(local_get(self.saved_sp) + const(STACK_BOTTOM, "i32")
                            + OP["i32.sub"] + const(size, "i32") + OP["i32.lt_u"])
        prologue += (local_get(self.saved_sp) + const(size, "i32") + OP["i32.sub"]
                     + local_set(self.frame) + local_get(self.frame)
                     + global_set(self.backend.stack_global))
        return prologue + self.setup + body

    def capture(self, code, ty):
        index = self.local(ty)
        return code + local_set(index), index

    def base_place(self, n):
        return self.place(n) if n.kind in {"name", "member", "index"} else self.expr(n)

    def place(self, n):
        if n.kind == "name":
            return self.env[n.value]
        if n.kind == "member":
            source = n.children[0]
            offset = self.layout(source.attrs["resolved"]).offset("f_" + n.value)
            return add_offset(self.base_place(source), offset)
        if n.kind == "index":
            source, index = n.children
            source_type = source.attrs["resolved"]
            code, base = self.capture(self.base_place(source), source_type)
            evaluated, idx = self.capture(self.index_value(index), Ty("i64"))
            code += evaluated
            length = self.length(local_get(base), source_type)
            code += trap_if(local_get(idx) + const(0, "i64") + OP["i64.lt_s"])
            code += trap_if(local_get(idx) + length + OP["i64.ge_u"])
            return code + self.element(local_get(base), source_type, local_get(idx))
        self.backend.fail(n, "expression has no addressable storage")

    def index_value(self, n):
        ty = n.attrs["resolved"]
        code = self.expr(n)
        if SCALARS[ty.name] == "i32":
            code += OP["i64.extend_i32_s" if ty.name.startswith("i") else "i64.extend_i32_u"]
        return code

    def length(self, address, ty):
        if ty.name == "array":
            return const(ty.size, "i64")
        return address + load(Ty("usize"), self.layout(ty).offset("len"))

    def data(self, address, ty):
        if ty.name == "array":
            return address
        return address + memory_op("i32.load", offset=self.layout(ty).offset("data"))

    def element(self, address, ty, index64):
        return (self.data(address, ty) + index64 + OP["i32.wrap_i64"]
                + const(self.layout(ty.elem).size, "i32") + OP["i32.mul"] + OP["i32.add"])

    def borrow(self, n, target=None):
        source = n.attrs["resolved"]
        if target is not None and source.elem != target.elem:
            self.backend.fail(n, "view adaptation cannot change the backing element representation")
        if source.name == "slice":
            return self.expr(n)
        if source.name != "array":
            self.backend.fail(n, "only array/slice storage can be borrowed")
        target = Ty("slice", source.elem)
        result = self.slot(target)
        code, address = self.capture(self.base_place(n), source)
        code += result + local_get(address) + memory_op("i32.store", offset=self.layout(target).offset("data"))
        code += result + const(source.size, "i64") + store(Ty("usize"), self.layout(target).offset("len"))
        return code + result

    def expr(self, n):
        ty, k = n.attrs["resolved"], n.kind
        if k == "literal" and ty.name == "str":
            pointer, length = self.backend.intern_string(n.value, n)
            result = self.slot(ty)
            code = self.zero(result, ty)
            code += result + const(pointer, "i32") + memory_op("i32.store", offset=self.layout(ty).offset("data"))
            code += result + const(length, "i64") + store(Ty("usize"), self.layout(ty).offset("len"))
            return code + result
        if k == "prefix" and n.value == "try":
            source = n.children[0]
            source_type = source.attrs["resolved"]
            code, original = self.capture(self.expr(source), source_type)
            code += local_get(original) + load(Ty("i32"), self.layout(source_type).offset("failed"))
            code += OP["if"] + BLOCK_VOID
            message = self.read(add_offset(local_get(original), self.layout(source_type).offset("error")), Ty("str"))
            target = self.fn.attrs["return"]
            code += self.write(local_get(0), self.error_value(target, message), target)
            code += self.epilogue() + OP["return"] + OP["end"]
            return code + self.read(add_offset(local_get(original), self.layout(source_type).offset("value")), ty)
        if k == "binary" and n.value == "catch":
            left, right = n.children
            source_type = left.attrs["resolved"]
            code, original = self.capture(self.expr(left), source_type)
            code += local_get(original) + load(Ty("i32"), self.layout(source_type).offset("failed"))
            code += OP["if"] + (BLOCK_VOID if ty == VOID else VALTYPE["i32" if is_aggregate(ty) else SCALARS[ty.name]])
            code += self.expression_as(right, ty) + OP["else"]
            code += self.read(add_offset(local_get(original), self.layout(source_type).offset("value")), ty)
            return code + OP["end"]
        if k == "name":
            return self.read(self.place(n), ty)
        if k in {"array", "record", "variant"}:
            operands = list(n.attrs["fields"].values()) if k == "record" else n.children
            if k == "array":
                targets = [ty.elem] * len(operands)
            elif k == "record":
                fields = {f.value: f.attrs["type"] for f in self.backend.ir.records[ty.name].children}
                targets = [fields[name] for name in n.attrs["fields"]]
            else:
                targets = [self.backend.ir.records[ty.name].children[n.attrs["tag"] - 1].attrs["type"]] if operands else []
            code, slots = b"", []
            for operand, target in zip(operands, targets):
                part, slot = self.capture(self.expression_as(operand, target), target)
                code += part
                slots.append(slot)
            destination = self.slot(ty)
            # Zero padding/inactive payloads, but equality never reads them.
            code += destination + const(0, "i32") + const(self.layout(ty).size, "i32") + memory_fill()
            if k == "variant":
                code += destination + const(n.attrs["tag"], "i32") + store(Ty("u32"))
            for i, (operand, slot) in enumerate(zip(operands, slots)):
                if k == "array":
                    offset = i * self.layout(ty.elem).size
                elif k == "record":
                    offset = self.layout(ty).offset("f_" + list(n.attrs["fields"])[i])
                else:
                    offset = self.layout(ty).offset("payload", "v_" + str(n.attrs["tag"]))
                code += self.write(add_offset(destination, offset), local_get(slot), targets[i])
            return code + destination
        if k == "member":
            source = n.children[0]
            source_ty = source.attrs["resolved"]
            if n.value == "len" and source_ty.name in {"array", "slice", "str"}:
                code, base = self.capture(self.base_place(source), source_ty)
                return code + self.length(local_get(base), source_ty)
            return self.read(self.place(n), ty)
        if k == "index":
            return self.read(self.place(n), ty)
        if k == "slice":
            source, start, end = n.children
            source_type = Ty("slice", n.children[0].attrs["resolved"].elem)
            code, base = self.capture(self.borrow(source), source_type)
            part, first = self.capture(self.index_value(start), Ty("i64")); code += part
            part, last = self.capture(self.index_value(end), Ty("i64")); code += part
            code += trap_if(local_get(first) + const(0, "i64") + OP["i64.lt_s"])
            code += trap_if(local_get(last) + local_get(first) + OP["i64.lt_s"])
            code += trap_if(local_get(last) + self.length(local_get(base), source_type) + OP["i64.gt_u"])
            result = self.slot(ty)
            code += result + self.element(local_get(base), source_type, local_get(first)) + memory_op("i32.store")
            code += (result + local_get(last) + local_get(first) + OP["i64.sub"]
                     + store(Ty("usize"), self.layout(ty).offset("len")))
            return code + result
        if k in {"enum_is", "enum_take"}:
            source = n.children[0]
            source_type = source.attrs["resolved"]
            code, base = self.capture(self.base_place(source), source_type)
            test = local_get(base) + load(Ty("u32")) + const(n.attrs["tag"], "i32") + OP["i32.eq"]
            if k == "enum_is":
                return code + test
            code += trap_if(test + OP["i32.eqz"])
            payload = add_offset(local_get(base), self.layout(source_type).offset("payload", "v_" + str(n.attrs["tag"])))
            return code + self.read(payload, ty)
        if k == "binary" and n.value in {"==", "!="} and is_aggregate(n.children[0].attrs["resolved"]):
            code = self.equal_values(*n.children, n)
            return code + (OP["i32.eqz"] if n.value == "!=" else b"")
        if k == "call":
            return self.invoke(n)
        return super().expr(n)

    def invoke(self, n):
        name, args = self.backend.ir.call_parts(n)
        ty = n.attrs["resolved"]
        if name == "view":
            return self.borrow(args[0])
        if name == "fail":
            return self.error_value(ty, self.expr(args[0]))
        if name not in self.backend.functions:
            if name == "assert_eq" and is_aggregate(args[0].attrs["resolved"]):
                code = self.equal_values(*args, n)
                return code + trap_if(OP["i32.eqz"])
            return super().expr(n)
        fn = self.backend.ir.functions[name]
        params = [Parameter(p.attrs["type"], p.attrs["mutable"]) for p in fn.attrs["params"]]
        actuals = [a.children[0] if p.mutable else a for p, a in zip(params, args)]
        steps = plan_call((a.attrs["resolved"] for a in actuals), params, self.backend.ir.records)
        code, values = b"", {}
        for step in steps:
            i = step.index
            if step.kind in {StepKind.EVALUATE, StepKind.BORROW, StepKind.MUTABLE_PLACE}:
                # Mutable slices borrow storage into their own copied descriptor.
                if step.kind == StepKind.BORROW or (step.kind == StepKind.MUTABLE_PLACE and step.target_type.name == "slice"):
                    value = self.borrow(actuals[i], step.target_type)
                elif step.kind == StepKind.MUTABLE_PLACE:
                    if step.source_type != step.target_type:
                        self.backend.fail(actuals[i], "mutable argument must match its parameter's storage type")
                    value = self.place(actuals[i])
                else:
                    value = self.expr(actuals[i])
                capture_type = (Ty("u32") if params[i].mutable else
                                step.target_type if step.kind == StepKind.BORROW else step.source_type)
                if capture_type == VOID:
                    code += value
                    values[i] = None
                else:
                    part, slot = self.capture(value, capture_type)
                    code += part
                    values[i] = slot
            elif step.kind == StepKind.ADAPT:
                if not params[i].mutable:
                    value = b"" if values[i] is None else local_get(values[i])
                    part, slot = self.capture(self.adapt(value, step.source_type, step.target_type), step.target_type)
                    code += part
                    values[i] = slot
            elif step.kind in {StepKind.CAPTURE_ADDRESS, StepKind.CAPTURE_VALUE}:
                pass
            elif step.kind == StepKind.INVOKE:
                result = self.slot(ty) if is_aggregate(ty) else None
                if result is not None:
                    code += result
                code += b"".join(local_get(values[j]) for j in range(len(args)))
                code += call(self.backend.functions[name])
                if result is not None:
                    code += result
            else:
                self.backend.fail(n, f"ownership step outside Stage 2: {step.kind}")
        return code

    def statement(self, n):
        k = n.kind
        if k == "bind":
            ty = n.attrs["resolved"]
            value = self.expression_as(n.children[0], ty)
            address = self.slot(ty)
            # Generate initializer before shadowing its name.
            self.env[n.value] = address
            return self.write(address, value, ty)
        if k == "assign":
            lhs, rhs = n.children
            ty = lhs.attrs["resolved"]
            code, dest = self.capture(self.place(lhs), Ty("u32"))
            if n.value != "=":
                part, before = self.capture(self.read(local_get(dest), ty), ty)
                code += part
            # A slice assignment replaces the descriptor, not its backing data.
            # Borrow arrays before capture so writes through the new view reach
            # the original RHS storage rather than an aggregate snapshot.
            rhs_value = self.expression_as(rhs, ty)
            part, value = self.capture(rhs_value, ty)
            code += part
            result = local_get(value)
            if n.value != "=":
                result = local_get(before) + result + self.numeric("arithmetic", (n.value[:-1], ty.name), n)
            return code + self.write(local_get(dest), result, ty)
        if k == "return":
            ty = self.fn.attrs["return"]
            code = b""
            if n.children:
                # Slice results borrow the original backing before the descriptor
                # is copied out; an array snapshot would die with this frame.
                value = self.expression_as(n.children[0], ty)
                code = self.write(local_get(0), value, ty) if is_aggregate(ty) else value
            elif ty.name == "error":
                code = self.zero(local_get(0), ty)
            return code + self.epilogue() + OP["return"]
        if k == "if" and n.attrs.get("match_scope"):
            return self.block(n.attrs["body"])
        if k == "for":
            return self.for_loop(n)
        return super().statement(n)

    def for_loop(self, n):
        source = n.children[0]
        ty = source.attrs["resolved"]
        code, base = self.capture(self.place(source) if n.attrs["mutable"] else self.expr(source), ty)
        part, length = self.capture(self.length(local_get(base), ty), Ty("usize")); code += part
        index = self.local(Ty("usize"))
        code += const(0, "i64") + local_set(index)
        # Continue targets a block around the body, then executes the increment.
        code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        self.labels.extend([(object(), "break"), None])
        code += local_get(index) + local_get(length) + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
        code += OP["block"] + BLOCK_VOID
        self.labels.append((object(), "continue"))
        previous = self.env.copy()
        address = self.element(local_get(base), ty, local_get(index))
        if n.attrs["mutable"]:
            part, pointer = self.capture(address, Ty("u32")); code += part
            self.env[n.value] = local_get(pointer)
        else:
            slot = self.slot(ty.elem)
            code += self.write(slot, self.read(address, ty.elem), ty.elem)
            self.env[n.value] = slot
        code += self.block(n.attrs["body"])
        self.env = previous
        self.labels.pop()
        code += OP["end"] + local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
        code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
        self.labels.pop(); self.labels.pop()
        return code


def equality_helper(backend, left, right, node):
    """Structural equality; no padding or inactive enum payload bytes are read."""
    locals_ = []
    def new(w):
        index = 2 + len(locals_); locals_.append(w); return index
    def layout(ty): return backend.layouts.layout(ty, "wasm32")
    def compare(tya, tyb, a, b):
        if is_aggregate(tya):
            return a + b + call(backend.equality(tya, tyb, node))
        name = "i32" if tya == BOOL else tya.name
        return a + load(tya) + b + load(tyb) + call(backend.helper("comparison", "==", name, node=node))
    result = new("i32")
    code = const(1, "i32") + local_set(result)
    if left.name in {"array", "slice", "str"} and right.name in {"array", "slice", "str"}:
        def length(i, ty):
            return const(ty.size, "i64") if ty.name == "array" else local_get(i) + load(Ty("usize"), layout(ty).offset("len"))
        def data(i, ty):
            return local_get(i) if ty.name == "array" else local_get(i) + memory_op("i32.load")
        length_slot, index = new("i64"), new("i64")
        code += length(0, left) + local_set(length_slot)
        code += local_get(length_slot) + length(1, right) + OP["i64.eq"] + local_set(result)
        code += const(0, "i64") + local_set(index)
        code += OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
        code += local_get(result) + OP["i32.eqz"] + OP["br_if"] + uleb(1)
        code += local_get(index) + local_get(length_slot) + OP["i64.ge_u"] + OP["br_if"] + uleb(1)
        def element(i, ty):
            return (data(i, ty) + local_get(index) + OP["i32.wrap_i64"]
                    + const(1 if ty.name == "str" else layout(ty.elem).size, "i32") + OP["i32.mul"] + OP["i32.add"])
        code += compare(Ty("u8") if left.name == "str" else left.elem,
                        Ty("u8") if right.name == "str" else right.elem,
                        element(0, left), element(1, right)) + local_set(result)
        code += local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
        code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
    elif left.name == "error" and left != right:
        # Element-wise equality can compare []!T to []T without fabricating a
        # differently laid-out view: the RHS denotes an implicit success value.
        code += local_get(0) + load(Ty("i32"), layout(left).offset("failed")) + OP["i32.eqz"] + local_set(result)
        code += local_get(result) + OP["if"] + BLOCK_VOID
        code += compare(left.elem, right, add_offset(local_get(0), layout(left).offset("value")), local_get(1)) + local_set(result)
        code += OP["end"]
    elif left.name == "error":
        failed = layout(left).offset("failed")
        code += local_get(0) + load(Ty("i32"), failed) + local_get(1) + load(Ty("i32"), failed) + OP["i32.eq"] + local_set(result)
        code += local_get(result) + OP["if"] + BLOCK_VOID
        code += local_get(0) + load(Ty("i32"), failed) + OP["if"] + BLOCK_VOID
        offset = layout(left).offset("error")
        code += compare(Ty("str"), Ty("str"), add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
        if left.elem != VOID:
            code += OP["else"]
            offset = layout(left).offset("value")
            code += compare(left.elem, right.elem, add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
        code += OP["end"] + OP["end"]
    else:
        record = backend.ir.records[left.name]
        if record.kind == "enum":
            code += local_get(0) + load(Ty("u32")) + local_get(1) + load(Ty("u32")) + OP["i32.eq"] + local_set(result)
            for tag, variant in enumerate(record.children, 1):
                ty = variant.attrs["type"]
                if ty == VOID: continue
                code += local_get(result) + OP["if"] + BLOCK_VOID
                code += local_get(0) + load(Ty("u32")) + const(tag, "i32") + OP["i32.eq"] + OP["if"] + BLOCK_VOID
                offset = layout(left).offset("payload", "v_" + str(tag))
                code += compare(ty, ty, add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
                code += OP["end"] + OP["end"]
        else:
            for field in record.children:
                ty = field.attrs["type"]
                offset = layout(left).offset("f_" + field.value)
                code += local_get(result) + OP["if"] + BLOCK_VOID
                code += compare(ty, ty, add_offset(local_get(0), offset), add_offset(local_get(1), offset)) + local_set(result)
                code += OP["end"]
    return tuple(locals_), code + local_get(result)


def error_main_wrapper(backend, main):
    """Unwind guest frames and capture static output pointers before host calls.

    The wrapper owns one return slot. It resets the stack before entering main
    and releases its slot before env.write, so a host callback can reenter a
    public scalar export without invalidating the captured message descriptor.
    String bytes are immutable static data above STACK_TOP, not frame storage.
    """
    ty = main.attrs["return"]
    layout = backend.layouts.layout(ty, "wasm32")
    address = STACK_TOP - align(layout.size)
    if address < STACK_BOTTOM:
        backend.fail(main, "main error result exceeds the bounded stack")
    code = const(address, "i32") + global_set(backend.stack_global)
    code += const(address, "i32") + call(backend.functions["main"])
    # Local 0: failed, 1: message pointer, 2: message byte length, 3: exit code.
    code += const(address, "i32") + load(Ty("i32"), layout.offset("failed")) + local_set(0)
    error_offset = layout.offset("error")
    string_layout = backend.layouts.layout(Ty("str"), "wasm32")
    code += const(address, "i32") + memory_op("i32.load", offset=error_offset + string_layout.offset("data")) + local_set(1)
    code += const(address, "i32") + load(Ty("usize"), error_offset + string_layout.offset("len")) + OP["i32.wrap_i64"] + local_set(2)
    if ty.elem != VOID:
        code += const(address, "i32") + load(Ty("i32"), layout.offset("value")) + local_set(3)
    code += const(STACK_TOP, "i32") + global_set(backend.stack_global)
    code += local_get(0) + OP["if"] + VALTYPE["i32"]
    code += local_get(1) + local_get(2) + call(backend.write_import)
    newline, length = backend.intern_string("\n", main)
    code += const(newline, "i32") + const(length, "i32") + call(backend.write_import)
    code += const(1, "i32") + OP["else"] + local_get(3) + OP["end"]
    return ("i32", "i32", "i32", "i32"), code
