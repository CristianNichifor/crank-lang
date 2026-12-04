"""Inferred origin sets for non-owning, read-only views.

A returned view may originate only from read-only slice parameters. Local views
pin all possible backing bindings until their final use. The analysis is deliberately
conservative about branches, loops, fields of the same root, and ambient contexts.
"""
from collections import defaultdict, deque
from frontend import Fault, BUFFER_TYPE_OPERANDS
from liveness import expression_children
from ownership import owns

TEMPORARY = -1
CONTEXT = -2


class Origins:
    def __init__(self, ir):
        self.ir = ir
        self.info = ir.binding_info
        self.summaries = {name: set() for name, fn in ir.functions.items()
                          if fn.attrs["return"].name == "slice"}
        self.enforce = False
        self.views = {}
        self.live = set()
        self.forced_loans = set()
        self.returned = set()
        self.function = None

    def fail(self, code, message, node):
        raise Fault(code, message, node.token)

    def loans(self):
        result = set(self.forced_loans)
        for identity in self.live:
            if identity in self.views and not self.info[identity]["mutable"]:
                result.update(self.views[identity])
        return result

    def check_read(self, roots, exclusive, node):
        if self.enforce and roots & exclusive:
            self.fail("E172", "Read overlaps an exclusive argument or active mutation", node)

    def check_write(self, roots, borrowed, exclusive, node):
        if self.enforce and roots & (self.loans() | borrowed | exclusive):
            names = [self.info[r]["name"] for r in sorted(roots) if r >= 0]
            self.fail("E172", f"Cannot mutate or move {', '.join(names) or 'storage'} while a read-only view or argument is live", node)

    def expression(self, node, borrowed=frozenset(), exclusive=frozenset()):
        kind = node.kind
        if kind == "name":
            identity = node.attrs.get("binding")
            if identity is None:
                return {CONTEXT} if node.value == "context" else set()
            roots = set(self.views.get(identity, {identity}))
            self.check_read(roots, exclusive, node)
            return roots
        if kind in {"member", "index", "slice"}:
            roots = self.expression(node.children[0], borrowed, exclusive)
            for child in node.children[1:]:
                self.expression(child, borrowed | roots, exclusive)
            return roots
        if kind == "prefix":
            roots = self.expression(node.children[0], borrowed, exclusive)
            if node.value == "move":
                self.check_write(roots, borrowed, exclusive, node)
                return {TEMPORARY}
            return roots if node.value == "try" else set()
        if kind == "call":
            return self.call(node, borrowed, exclusive)
        if kind == "binary":
            left = self.expression(node.children[0], borrowed, exclusive)
            left_type = node.children[0].attrs["resolved"]
            keep = left if left_type.name == "slice" or owns(left_type,self.ir.records) else set()
            self.expression(node.children[1], borrowed | keep, exclusive)
            return set()
        for child in expression_children(node):
            self.expression(child, borrowed, exclusive)
        if node.attrs.get("resolved") and node.attrs["resolved"].name in {"array", "buffer"}:
            return {TEMPORARY}
        if kind == "record":
            return {TEMPORARY}
        return set()

    def call(self, node, borrowed, exclusive):
        name, arguments = self.ir.call_parts(node)
        function = self.ir.functions.get(name)
        held = set(borrowed)
        writes = set(exclusive)
        actual_origins = []
        for index, argument in enumerate(arguments):
            if name in BUFFER_TYPE_OPERANDS and index == 0:
                actual_origins.append(set())
                continue
            parameter = function.attrs["params"][index] if function else None
            mutable = (parameter is not None and parameter.attrs["mutable"]) or (
                name == "buffer_push" and index == 0
            )
            actual = argument.children[0] if mutable else argument
            roots = self.expression(actual, held, writes)
            actual_origins.append(roots)
            if mutable:
                self.check_write(roots, held, writes, argument)
                writes.update(roots)
            else:
                # Slice arguments and builtin inspection keep storage borrowed for
                # the entire call, including evaluation of later arguments.
                is_view = parameter is not None and parameter.attrs["type"].name == "slice"
                inspected = not function and name in {"view", "print", "assert_eq", "clone", "write_stdout"}
                if is_view or inspected:
                    held.update(roots)
        if function and function.attrs.get("using"):
            self.check_write({CONTEXT}, held, writes, node)
        if name == "view":
            return actual_origins[0]
        if name in self.summaries:
            result = set()
            for index in self.summaries[name]:
                result.update(actual_origins[index] if index >= 0 else {TEMPORARY})
            return result
        return {TEMPORARY} if node.attrs["resolved"].name in {"array", "buffer"} else set()

    def validate_view(self, roots, node, returned=False):
        if not self.enforce:
            return
        if not roots or roots & {TEMPORARY, CONTEXT}:
            self.fail("E171", "A view must refer to stable local storage or a read-only slice parameter, not a temporary or context", node)
        if returned:
            for root in roots:
                info = self.info[root]
                if info["kind"] != "parameter" or info["type"].name != "slice" or info["mutable"]:
                    self.fail("E171", "Returned views may originate only from read-only slice parameters; this path refers to local, owned, or mutable storage", node)

    def block(self, body):
        for node in body:
            self.live = set(node.attrs.get("live_before", ()))
            if node.kind == "bind":
                roots = self.expression(node.children[0])
                if node.attrs["resolved"].name == "slice":
                    self.validate_view(roots, node)
                    identity = node.attrs["binding"]
                    self.views[identity] = roots
                    self.info[identity]["origins"] = set(roots)
            elif node.kind == "assign":
                roots = self.expression(node.children[0])
                self.check_write(roots, set(), set(), node)
                self.expression(node.children[1])
            elif node.kind == "return":
                roots = self.expression(node.children[0]) if node.children else set()
                if self.function.attrs["return"].name == "slice":
                    self.validate_view(roots, node, returned=True)
                    self.returned.update(roots)
            elif node.kind == "if":
                self.expression(node.children[0])
                self.block(node.attrs["body"])
                self.block(node.attrs["else"])
            elif node.kind in {"for", "while"}:
                roots = self.expression(node.children[0])
                previous = set(self.forced_loans)
                if node.kind == "for":
                    if node.attrs["mutable"]:
                        self.check_write(roots, set(), set(), node)
                    elif node.children[0].attrs["resolved"].name in {"slice", "buffer"}:
                        self.forced_loans.update(roots)
                self.block(node.attrs["body"])
                self.forced_loans = previous
            elif node.kind == "with":
                self.expression(node.children[0])
                self.block(node.attrs["body"])
            else:
                for child in node.children:
                    self.expression(child)

    def analyze_function(self, function):
        self.function = function
        self.views = {}
        self.returned = set()
        self.forced_loans = set()
        for parameter in function.attrs["params"]:
            if parameter.attrs["type"].name == "slice":
                identity = parameter.attrs["binding"]
                self.views[identity] = {identity}
                self.info[identity]["origins"] = {identity}
        self.block(function.children)
        result = set()
        for root in self.returned:
            info = self.info.get(root)
            if info and info["kind"] == "parameter" and info["type"].name == "slice" and not info["mutable"]:
                result.add(info["parameter"])
            else:
                result.add(-1)
        return result

    def run(self):
        callers = defaultdict(set)

        def find_calls(node, caller):
            if node.kind == "call" and node.children[0].value in self.summaries:
                callers[node.children[0].value].add(caller)
            for child in expression_children(node):
                find_calls(child, caller)
            for key in ("body", "else"):
                for child in node.attrs.get(key, ()):
                    find_calls(child, caller)

        for name in self.summaries:
            for node in self.ir.functions[name].children:
                find_calls(node, name)
        pending = deque(self.summaries)
        queued = set(pending)
        iterations = 0
        while pending:
            name = pending.popleft()
            queued.remove(name)
            iterations += 1
            found = self.analyze_function(self.ir.functions[name])
            if not found <= self.summaries[name]:
                self.summaries[name].update(found)
                for caller in callers[name] - queued:
                    queued.add(caller)
                    pending.append(caller)
        self.enforce = True
        for name, function in self.ir.functions.items():
            self.analyze_function(function)
            if name in self.summaries:
                function.attrs["return_origins"] = sorted(self.summaries[name])
        self.ir.analysis_stats["origin_summary_iterations"] = iterations
        self.ir.analysis_stats["view_returning_functions"] = len(self.summaries)


def analyze_origins(ir):
    Origins(ir).run()
