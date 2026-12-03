"""Experimental scalar typed IR -> core Wasm, without C or external compilers.

Every emitted function is checked against the supported subset, including dead
branches and unused functions. W001 means unsupported lowering, never fallback.
"""
from pathlib import Path
import json
import math
import struct
from frontend import Fault, Ty, VOID, BOOL
from ir import lower
from backend_sequence import plan_eager, plan_assignment, plan_return, StepKind
from wasm_binary import Module, OP, BLOCK_VOID, VALTYPE, uleb, local_get, local_set, const, call
import wasm_numeric

SCALARS = {"bool": "i32", "u8": "i32", "i32": "i32", "u32": "i32",
           "i64": "i64", "u64": "i64", "usize": "i64", "f32": "f32", "f64": "f64"}


class DirectWasmBackend:
    def __init__(self, checker):
        self.ir = checker if hasattr(checker, "exports") else lower(checker)
        self.module = Module()
        self.functions = {}
        self.helpers = {}
        self.manifest = {}

    def fail(self, node, message):
        raise Fault("W001", "Direct Wasm: " + message, node.token)

    def type(self, ty, node, allow_void=False):
        if ty == VOID and allow_void:
            return None
        if ty.name not in SCALARS:
            self.fail(node, f"unsupported type {ty}; this stage supports numeric scalars and bool")
        return SCALARS[ty.name]

    def validate(self):
        statements = {"bind", "assign", "return", "expr", "if", "while", "break", "continue"}
        expressions = {"literal", "name", "binary", "prefix", "cast", "call"}
        def expression(n):
            if n.kind not in expressions:
                self.fail(n, f"unsupported expression {n.kind}")
            self.type(n.attrs["resolved"], n, allow_void=True)
            if n.kind == "prefix" and n.value not in {"-", "!"}:
                self.fail(n, f"unsupported prefix {n.value}")
            if n.kind == "binary" and n.value == "catch":
                self.fail(n, "error handling is not supported yet")
            if n.kind == "name" and n.value == "context":
                self.fail(n, "capabilities are not supported yet")
            if n.kind == "call":
                name, args = self.ir.call_parts(n)
                if name not in self.ir.functions and name not in {"assert", "assert_eq", "sqrt"}:
                    self.fail(n, f"unsupported intrinsic {name}")
                for arg in args: expression(arg)
            else:
                for child in n.children: expression(child)
        def block(body):
            for n in body:
                if n.kind not in statements:
                    self.fail(n, f"unsupported statement {n.kind}")
                if n.kind == "bind": self.type(n.attrs["resolved"], n)
                if n.kind == "assign" and n.children[0].kind != "name":
                    self.fail(n, "only scalar local assignments are supported")
                for child in n.children: expression(child)
                for key in ("body", "else"):
                    block(n.attrs.get(key, ()))
        for fn in self.ir.functions.values():
            if fn.attrs.get("using"):
                self.fail(fn, "capability parameters are not supported yet")
            self.type(fn.attrs["return"], fn, allow_void=True)
            for p in fn.attrs["params"]:
                if p.attrs["mutable"]:
                    self.fail(p, "mutable parameters need addressable storage")
                self.type(p.attrs["type"], p)
            block(fn.children)
        if "main" in self.ir.functions:
            fn = self.ir.functions["main"]
            if fn.attrs["params"] or fn.attrs["return"] not in {VOID, Ty("i32")}:
                self.fail(fn, "main must take no parameters and return void or i32")

    def helper(self, category, *args, node):
        key = (category, *args)
        if key not in self.helpers:
            try:
                helper = getattr(wasm_numeric, category)(*args)
            except ValueError as error:
                self.fail(node, str(error))
            index = self.module.declare_function(helper.params, helper.result)
            self.module.define_function(index, helper.locals, helper.code)
            self.helpers[key] = index
        return self.helpers[key]

    def generate(self):
        self.validate()
        # Reserve all language-function indices before generating any helper.
        for name, fn in self.ir.functions.items():
            params = tuple(self.type(p.attrs["type"], p) for p in fn.attrs["params"])
            self.functions[name] = self.module.declare_function(params, self.type(fn.attrs["return"], fn, True))
        for name, fn in self.ir.functions.items():
            emitter = FunctionEmitter(self, fn)
            code = emitter.block(fn.children)
            # Checker proves returns syntactically; unreachable keeps Wasm stack
            # typing valid for branch-only returns without inventing a value.
            if fn.attrs["return"] != VOID: code += OP["unreachable"]
            self.module.define_function(self.functions[name], tuple(emitter.locals), code)
        for public, name in self.ir.exports.items():
            fn = self.ir.functions[name]
            self.export(public, "uni_" + name, self.functions[name], fn)
        for i, fn in enumerate(self.ir.tests):
            self.export(f"__test_{i}", "uni_" + fn.value, self.functions[fn.value], fn,
                        test_name=fn.attrs["test_name"])
        if "main" in self.ir.functions:
            main = self.ir.functions["main"]
            index = self.module.declare_function((), "i32", export="uni_run")
            code = call(self.functions["main"])
            if main.attrs["return"] == VOID: code += const(0, "i32")
            self.module.define_function(index, (), code)
            self.manifest["__run"] = {"symbol": "uni_run", "params": [], "return": "i32"}
        return self.module.encode(), self.manifest

    def export(self, public, symbol, index, fn, **extra):
        self.module.export_function(symbol, index)
        self.manifest[public] = {"symbol": symbol,
            "params": [str(p.attrs["type"]) for p in fn.attrs["params"]],
            "return": str(fn.attrs["return"]), **extra}


class FunctionEmitter:
    def __init__(self, backend, fn):
        self.backend, self.fn = backend, fn
        self.params = fn.attrs["params"]
        self.locals = []
        self.env = {p.value: i for i, p in enumerate(self.params)}
        self.labels = []

    def local(self, ty):
        index = len(self.params) + len(self.locals)
        self.locals.append(self.backend.type(ty, self.fn))
        return index

    def numeric(self, category, args, node):
        return call(self.backend.helper(category, *args, node=node))

    def eager(self, operands):
        code, slots = b"", []
        # Materialize operands once in the shared recipe order.
        for step in plan_eager(n.attrs["resolved"] for n in operands):
            n = operands[step.index]
            code += self.expr(n)
            if step.source_type != VOID:
                slot = self.local(step.source_type)
                code += local_set(slot)
                slots.append(slot)
        return code, slots

    def literal(self, value, ty, node):
        if ty == BOOL: value = int(value)
        if ty.name == "f32":
            try: value = struct.unpack("<f", struct.pack("<f", value))[0]
            except OverflowError: value = math.copysign(math.inf, value)
        return const(value, self.backend.type(ty, node))

    def expr(self, n):
        ty = n.attrs["resolved"]
        if n.kind == "literal":
            return self.literal(n.value, ty, n)
        if n.kind == "name": return local_get(self.env[n.value])
        if n.kind == "cast":
            source = n.children[0]
            return self.expr(source) + self.numeric("cast", (source.attrs["resolved"].name, ty.name), n)
        if n.kind == "prefix":
            child = n.children[0]
            if n.value == "!": return self.expr(child) + OP["i32.eqz"]
            if child.kind == "literal":
                return self.literal(-child.value, ty, n)
            if ty.name.startswith("f"):
                return self.expr(child) + self.numeric("negate", (ty.name,), n)
            return const(0, self.backend.type(ty, n)) + self.expr(child) + self.numeric("arithmetic", ("-", ty.name), n)
        if n.kind == "binary":
            left, right = n.children
            if n.value in {"and", "or"}:
                code = self.expr(left) + OP["if"] + VALTYPE["i32"]
                self.labels.append(None)
                if n.value == "and": code += self.expr(right) + OP["else"] + const(0, "i32")
                else: code += const(1, "i32") + OP["else"] + self.expr(right)
                self.labels.pop()
                return code + OP["end"]
            code, slots = self.eager(n.children)
            code += b"".join(local_get(i) for i in slots)
            operand_type = left.attrs["resolved"].name
            if n.value in {"==", "!=", "<", "<=", ">", ">="}:
                return code + self.numeric("comparison", (n.value, "i32" if operand_type == "bool" else operand_type), n)
            return code + self.numeric("arithmetic", (n.value, ty.name), n)
        if n.kind == "call":
            name, args = self.backend.ir.call_parts(n)
            code, slots = self.eager(args)
            code += b"".join(local_get(i) for i in slots)
            if name in self.backend.functions: return code + call(self.backend.functions[name])
            if name == "sqrt": return code + self.numeric("sqrt", (ty.name,), n)
            if name == "assert_eq":
                operand_type = args[0].attrs["resolved"].name
                code += self.numeric("comparison", ("==", "i32" if operand_type == "bool" else operand_type), n)
            if name in {"assert", "assert_eq"}:
                return code + OP["i32.eqz"] + OP["if"] + BLOCK_VOID + OP["unreachable"] + OP["end"]
        self.backend.fail(n, f"unsupported expression {n.kind}")

    def block(self, body):
        previous = self.env.copy()
        code = b"".join(self.statement(n) for n in body)
        self.env = previous
        return code

    def statement(self, n):
        k = n.kind
        if k == "bind":
            code = self.expr(n.children[0])
            slot = self.local(n.attrs["resolved"])
            self.env[n.value] = slot
            return code + local_set(slot)
        if k == "assign":
            lhs, rhs = n.children
            code, destination, before, value = b"", None, None, None
            for step in plan_assignment(rhs.attrs["resolved"], lhs.attrs["resolved"], n.value):
                if step.kind == StepKind.MUTABLE_PLACE: destination = self.env[lhs.value]
                elif step.kind == StepKind.SNAPSHOT:
                    before = self.local(step.target_type)
                    code += local_get(destination) + local_set(before)
                elif step.kind == StepKind.EVALUATE:
                    code += self.expr(rhs)
                    value = self.local(rhs.attrs["resolved"])
                    code += local_set(value)
                elif step.kind == StepKind.COMBINE:
                    code += local_get(before) + local_get(value) + self.numeric("arithmetic", (step.operator, step.target_type.name), n) + local_set(value)
                elif step.kind == StepKind.STORE: code += local_get(value) + local_set(destination)
                elif step.kind not in {StepKind.CAPTURE_ADDRESS, StepKind.ADAPT}:
                    self.backend.fail(n, f"unsupported assignment step {step.kind}")
            return code
        if k == "return":
            code = b""
            source = n.children[0].attrs["resolved"] if n.children else None
            for step in plan_return(source, self.fn.attrs["return"]):
                if step.kind == StepKind.EVALUATE: code += self.expr(n.children[0])
                elif step.kind == StepKind.RETURN: code += OP["return"]
                # Scalar values already sit on the Wasm operand stack. This
                # subset has no owners, defers, or representation adaptations.
                elif step.kind not in {StepKind.ADAPT, StepKind.CAPTURE_RETURN, StepKind.CLEAR_SOURCE,
                                      StepKind.EMPTY_RETURN, StepKind.CLEANUP_ALL}:
                    self.backend.fail(n, f"unsupported return step {step.kind}")
            return code
        if k == "expr":
            return self.expr(n.children[0]) + (OP["drop"] if n.children[0].attrs["resolved"] != VOID else b"")
        if k == "if":
            code = self.expr(n.children[0]) + OP["if"] + BLOCK_VOID
            self.labels.append(None)
            code += self.block(n.attrs["body"])
            if n.attrs["else"]: code += OP["else"] + self.block(n.attrs["else"])
            self.labels.pop()
            return code + OP["end"]
        if k == "while":
            break_label, continue_label = object(), object()
            code = OP["block"] + BLOCK_VOID + OP["loop"] + BLOCK_VOID
            self.labels.extend([(break_label, "break"), (continue_label, "continue")])
            code += self.expr(n.children[0]) + OP["i32.eqz"] + OP["br_if"] + uleb(1)
            code += self.block(n.attrs["body"]) + OP["br"] + uleb(0) + OP["end"] + OP["end"]
            self.labels.pop(); self.labels.pop()
            return code
        if k in {"break", "continue"}:
            depth = next(i for i, label in enumerate(reversed(self.labels)) if label is not None and label[1] == k)
            return OP["br"] + uleb(depth)
        self.backend.fail(n, f"unsupported statement {k}")


def build(checker, output):
    emitter = DirectWasmBackend(checker)
    binary, manifest = emitter.generate()
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    artifacts = [output / "module.wasm", output / "module.json", output / "module.ir.json"]
    artifacts[0].write_bytes(binary)
    artifacts[1].write_text(json.dumps(manifest, indent=2) + "\n")
    artifacts[2].write_text(json.dumps(emitter.ir.dump(), indent=2) + "\n")
    return artifacts, manifest
