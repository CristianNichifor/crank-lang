"""Addressable Stage 2 lowering using statically reserved shadow-stack frames.

Every expression aggregate is a snapshot address, except explicit borrow/place
operations. Frame slots are allocated at compile time, including loop temporaries.
Frames descend within the single bounded memory; normal returns restore the old
pointer. Export wrappers in direct_wasm reset it after traps. Internal calls never
reset it. This recovery contract depends on no imports/reentrant callbacks and
scalar-only public exports; external mutation of exported memory is unsupported.
"""
from frontend import Ty, VOID, BOOL
from backend_sequence import plan_call, Parameter, StepKind
from wasm_abi import SCALARS, is_aggregate, signature, align, STACK_BOTTOM, ALIGNMENT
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
        if not is_aggregate(ty):
            return address + load(ty)
        snapshot = self.slot(ty)
        return self.write(snapshot, address, ty) + snapshot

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

    def borrow(self, n):
        source = n.attrs["resolved"]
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
        if k == "name":
            return self.read(self.place(n), ty)
        if k in {"array", "record", "variant"}:
            operands = list(n.attrs["fields"].values()) if k == "record" else n.children
            code, slots = self.eager(operands)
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
                code += self.write(add_offset(destination, offset), local_get(slot), operand.attrs["resolved"])
            return code + destination
        if k == "member":
            source = n.children[0]
            source_ty = source.attrs["resolved"]
            if n.value == "len" and source_ty.name in {"array", "slice"}:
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
            code, slots = self.eager(n.children)
            code += local_get(slots[0]) + local_get(slots[1])
            code += call(self.backend.equality(n.children[0].attrs["resolved"], n.children[1].attrs["resolved"], n))
            return code + (OP["i32.eqz"] if n.value == "!=" else b"")
        if k == "call":
            return self.invoke(n)
        return super().expr(n)

    def invoke(self, n):
        name, args = self.backend.ir.call_parts(n)
        ty = n.attrs["resolved"]
        if name == "view":
            return self.borrow(args[0])
        if name not in self.backend.functions:
            if name == "assert_eq" and is_aggregate(args[0].attrs["resolved"]):
                code, slots = self.eager(args)
                code += local_get(slots[0]) + local_get(slots[1]) + call(self.backend.equality(args[0].attrs["resolved"], args[1].attrs["resolved"], n))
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
                    value = self.borrow(actuals[i])
                elif step.kind == StepKind.MUTABLE_PLACE:
                    value = self.place(actuals[i])
                else:
                    value = self.expr(actuals[i])
                part, slot = self.capture(value, Ty("u32") if params[i].mutable else step.target_type)
                code += part
                values[i] = slot
            elif step.kind in {StepKind.ADAPT, StepKind.CAPTURE_ADDRESS, StepKind.CAPTURE_VALUE}:
                # Numeric conversions are explicit IR casts; view adaptation and
                # mutable address capture were already performed above.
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
            value = self.borrow(n.children[0]) if ty.name == "slice" else self.expr(n.children[0])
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
            rhs_value = self.borrow(rhs) if ty.name == "slice" else self.expr(rhs)
            part, value = self.capture(rhs_value, ty if ty.name == "slice" else rhs.attrs["resolved"])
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
                value = self.borrow(n.children[0]) if ty.name == "slice" else self.expr(n.children[0])
                code = self.write(local_get(0), value, ty) if is_aggregate(ty) else value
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
    if left.name in {"array", "slice"} and right.name in {"array", "slice"}:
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
                    + const(layout(ty.elem).size, "i32") + OP["i32.mul"] + OP["i32.add"])
        code += compare(left.elem, right.elem, element(0, left), element(1, right)) + local_set(result)
        code += local_get(index) + const(1, "i64") + OP["i64.add"] + local_set(index)
        code += OP["br"] + uleb(0) + OP["end"] + OP["end"]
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
