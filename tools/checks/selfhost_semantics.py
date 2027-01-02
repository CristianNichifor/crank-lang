"""Compare a prebuilt bounded Crank checker with Python's local binding and type facts."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from crank_lang.frontend.frontend import Checker, Parser, construct_units
from tools.checks.selfhost_inventory import compare as run_driver
from tools.checks.selfhost_trees import ByteSpans


ROOT = Path(__file__).resolve().parents[2]
SCALARS = {"i32", "bool"}


class _Names:
    """Observe the reference checker's actual resolution, including inferred let types."""

    def __init__(self, spans):
        self.spans = spans
        self.uses = []
        self.targets = {}
        self.bindings = {}
        self.array_bindings = {}

    def reference(self, token, name, declaration, ty):
        if declaration is not None and declaration.kind in {"param", "bind"}:
            if ty.name == "array":
                self.array_bindings[token.start] = self.spans(declaration.token)[:2]
                return
            # The checker visits each expanded repeat copy. There is only
            # one source occurrence for a name in the repeated expression.
            if token.start in self.bindings:
                return
            self.bindings[token.start] = self.spans(declaration.token)[:2]
            self.uses.append(dict(use=self.spans(token)[:2], declaration=self.bindings[token.start], type=str(ty)))
        elif declaration is not None and declaration.kind == "fn":
            self.targets[token.start] = declaration.token.start

    def declared(self, program): pass
    def bodies(self): pass
    def definition(self, token, name, ty): pass
    def annotation(self, token, name, declarations): pass
    def return_annotation(self, token, name, declarations): pass


def _source_nodes(node, loop=None):
    """Keep original operand edges even when checking folds ~x or rewrites it to x ^ -1.

    Nodes themselves stay live so the result types come from the reference checker.
    Unlabelled jumps target the innermost enclosing while in the accepted subset.
    """
    # Positive repeats have either one child or multiple copies of the
    # same expression. Zero-length repeats have no checked operand.
    children = node.children[:1] if node.kind == "array" and node.attrs.get("repeat") else node.children
    for child in children:
        yield from _source_nodes(child, loop)
    operand = node.children[0] if node.kind == "prefix" else None
    yield node, operand, loop
    if node.kind in {"if", "while"}:
        if node.kind == "while":
            loop = node.token
        for branch in ("body", "else"):
            for statement in node.attrs.get(branch, ()):
                yield from _source_nodes(statement, loop)


def _array_type(ty):
    return ty.name == "array" and str(ty.elem) in SCALARS and isinstance(ty.size, int) and 0 <= ty.size <= 65536


def _literal_length(tokens, at):
    return (at + 2 < len(tokens) and tokens[at].text == "[" and tokens[at + 1].text.isdecimal()
            and tokens[at + 2].text == "]")


def _projectable(program, declarations, nodes, tokens):
    """Check original declaration starts before generated methods or folded items can hide them."""
    if not declarations or any(token.text != "fn" or kind != "fn" for token, kind, _ in declarations):
        return False
    positions = {t.start: i for i, t in enumerate(tokens)}
    for fn in program.children:
        if fn.kind != "fn" or fn.token.text != "fn":
            return False
        result = fn.attrs["return"]
        if fn.attrs.get("using") or fn.attrs.get("constraints"):
            return False
        for param in fn.attrs["params"]:
            if param.attrs["mutable"] or param.attrs["comptime"] or param.attrs.get("readonly"):
                return False
            ty = param.attrs["type"]
            if str(ty) not in SCALARS:
                if not _array_type(ty) or not _literal_length(tokens, positions[param.token.start] + 2):
                    return False
        if str(result) not in SCALARS:
            if not _array_type(result):
                return False
            # A supported parameter cannot contain an arrow. Inspect the
            # written result before folding can hide a computed length.
            start = positions[fn.token.start]
            arrow = next((i for i in range(start, len(tokens)) if tokens[i].text == "->"), len(tokens))
            if not _literal_length(tokens, arrow + 1):
                return False
    initializers = _array_sites(nodes)
    for node, _, _ in nodes:
        if node.kind == "bind":
            ty = node.attrs["type"]
            if ty is not None and str(ty) not in SCALARS:
                if not _array_type(ty) or not _literal_length(tokens, positions[node.token.start] + 2):
                    return False
        elif node.kind == "array":
            if (id(node) not in initializers or not _array_type(node.attrs["type"])
                    or not _literal_length(tokens, positions[node.token.start])):
                return False
        elif node.kind == "index":
            if node.children[0].kind != "name":
                return False
        elif node.kind == "while":
            if "label" in node.attrs:
                return False
        elif node.kind in {"break", "continue"}:
            if node.value is not None:
                return False
        elif node.kind == "prefix":
            if node.value not in {"!", "-", "~"}:
                return False
        elif node.kind == "assign":
            if node.children[0].kind not in {"name", "index"} or node.value not in {"=", "+=", "-=", "*=", "/=", "%="}:
                return False
        elif node.kind == "literal":
            if node.token.text not in {"true", "false"} and not node.token.text.isdecimal():
                return False
        elif node.kind == "binary":
            if node.value not in {"+", "-", "*", "/", "%", "<", "<=", ">", ">=", "==", "!=", "and", "or"}:
                return False
        elif node.kind not in {"program", "fn", "name", "call", "if", "return"}:
            return False
    return True


def _array_sites(nodes):
    # The containing statement or call supplies the destination token.
    # Record facts when visiting the child, preserving nested argument order.
    sites = {}
    for node, _, _ in nodes:
        if node.kind == "call":
            for arg in node.children[1:]:
                sites[id(arg)] = ("argument", node)
        elif node.kind in {"bind", "return", "assign"} and node.children:
            kind = node.kind
            if kind == "bind":
                kind = "mut" if node.attrs["mutable"] else "let"
            sites[id(node.children[-1])] = (kind, node)
    return sites


def _site_type(ty):
    return "array" if _array_type(ty) else str(ty)


def _facts(program, names, tokens, nodes, repeats):
    expressions, flow, signatures, calls = [], [], [], []
    mutables, assignments, jumps = [], [], []
    arrays, indices = [], []
    spans = names.spans
    # The checked function node points to the fn keyword. Its name is the
    # next non-comment token in the parser's original token stream.
    declarations = {t.start: spans(tokens[i + 1])[:2] for i, t in enumerate(tokens) if t.text == "fn"}
    for fn in program.children:
        if fn.kind == "fn":
            params = [dict(span=spans(p.token)[:2], type=str(p.attrs["type"])) for p in fn.attrs["params"]]
            signatures.append(dict(declaration=declarations[fn.token.start], type=str(fn.attrs["return"]),
                                   parameters=params))
    writes = {n.children[0].token.start: n for n, _, _ in nodes
              if n.kind == "assign" and n.children[0].kind == "index"}
    array_uses = set()
    sites = _array_sites(nodes)
    for node, operand, loop in nodes:
        if id(node) in sites and _array_type(node.attrs["resolved"]):
            kind, parent = sites[id(node)]
            ty = node.attrs["resolved"]
            start = node.token.start
            fact = dict(kind=kind, declaration=spans(parent.token)[:2],
                        expression=spans(node.token)[:2], type=str(ty.elem), length=ty.size)
            if node.kind == "array":
                fact["initializer"] = "repeat" if start in repeats else "list"
            elif node.kind == "name" and start in names.array_bindings:
                array_uses.add(start)
                fact.update(initializer="copy", source=names.array_bindings[start])
            elif node.kind == "call":
                fact["initializer"] = "call"
            else:
                return dict(outside_protocol=True)
            arrays.append(fact)
        if operand is not None:
            expressions.append(dict(operator=spans(node.token)[:2], operand=spans(operand.token)[:2],
                                    type=str(node.attrs["resolved"])))
        elif node.kind in {"break", "continue"}:
            jumps.append(dict(kind=node.kind, keyword=spans(node.token)[:2], loop=spans(loop)[:2]))
        elif node.kind == "index":
            base, index = node.children
            write = writes.get(node.token.start)
            array_uses.add(base.token.start)
            fact = dict(kind="write" if write else "read", operator=spans(node.token)[:2], target=spans(base.token)[:2],
                        declaration=names.array_bindings[base.token.start], expression=spans(index.token)[:2],
                        type=str(node.attrs["resolved"]), length=base.attrs["resolved"].size)
            if write:
                fact.update(assignment=spans(write.token)[:2], value=spans(write.children[1].token)[:2])
            indices.append(fact)
        elif node.kind == "bind" and not _array_type(node.attrs["resolved"]):
            ty = str(node.attrs["resolved"])
            if ty not in SCALARS:
                # Even an unused function value would disappear from the rows.
                return dict(outside_protocol=True)
            if node.attrs["mutable"]:
                mutables.append(dict(declaration=spans(node.token)[:2], expression=spans(node.children[0].token)[:2],
                                     type=ty))
        elif node.kind == "assign":
            target, value = node.children
            if target.kind == "index":
                continue
            if target.token.start in names.array_bindings:
                array_uses.add(target.token.start)
                declaration = names.array_bindings[target.token.start]
            else:
                declaration = names.bindings[target.token.start]
            assignments.append(dict(operator=spans(node.token)[:2], target=spans(target.token)[:2],
                                    declaration=declaration, expression=spans(value.token)[:2],
                                    type=_site_type(target.attrs["resolved"])))
        elif node.kind == "literal":
            expressions.append(dict(literal=spans(node.token)[:2], type=str(node.attrs["resolved"])))
        elif node.kind == "binary":
            left, right = node.children
            expressions.append(dict(operator=spans(node.token)[:2], left=spans(left.token)[:2],
                                    right=spans(right.token)[:2], type=str(node.attrs["resolved"])))
        elif node.kind in {"if", "while", "return"} and node.children:
            value = node.children[0]
            flow.append(dict(kind=node.kind, keyword=spans(node.token)[:2], expression=spans(value.token)[:2],
                             type=_site_type(value.attrs["resolved"])))
        elif node.kind == "call":
            callee = node.children[0].token
            # Only direct calls have a same-module function declaration.
            declaration = declarations.get(names.targets.get(callee.start))
            if declaration is None:
                return dict(outside_protocol=True)
            args = [dict(span=spans(arg.token)[:2], type=_site_type(arg.attrs["resolved"])) for arg in node.children[1:]]
            calls.append(dict(call=spans(node.token)[:2], callee=spans(callee)[:2], declaration=declaration,
                              type=_site_type(node.attrs["resolved"]), arguments=args))
    if array_uses != names.array_bindings.keys():
        # Every array name must be accounted for by a source, target or index.
        return dict(outside_protocol=True)
    return dict(uses=names.uses, expressions=expressions, flow=flow, signatures=signatures, calls=calls,
                mutables=mutables, assignments=assignments, jumps=jumps, arrays=arrays, indices=indices)


def reference(source):
    """Run the standalone frontend for the single-file, import-free comparison corpus."""
    parser = Parser(source)
    items = {"declarations": [], "constants": {}, "aliases": {}}
    program = parser.program(item_docs=items)
    names = _Names(ByteSpans(source))
    diagnostics = parser.diagnostics
    if not diagnostics:
        nodes = list(_source_nodes(program))
        # Checking consumes the repeat flag on the array literal.
        repeats = {n.token.start for n, _, _ in nodes if n.kind == "array" and n.attrs.get("repeat")}
        projectable = _projectable(program, items["declarations"], nodes, parser.tokens)
        construct_units(program)
        checker = Checker(program)
        if projectable:
            checker.index_sink = names
        diagnostics = checker.check()
    if diagnostics:
        first = diagnostics[0]
        return dict(code=first.code, span=names.spans(first.token)[:2])
    if not projectable:
        return dict(outside_protocol=True)
    return _facts(checker.program, names, parser.tokens, nodes, repeats)


def _number(text):
    if not text.isdecimal():
        raise ValueError("expected an unsigned decimal")
    return int(text)


def _scalar(text):
    if text not in SCALARS:
        raise ValueError("invalid scalar type")
    return text


def _shape(ty, length):
    if not length:
        return _scalar(ty)
    size, = length
    return f"[{_number(size)}]{_scalar(ty)}"


def _site(ty):
    return ty if ty == "array" else _scalar(ty)


def _reply(output):
    lines = output.decode("ascii").splitlines()
    if not lines:
        raise ValueError("empty checker reply")
    head = lines[0].split()
    if len(lines) == 1:
        if len(head) == 3 and head[0] == "UNSUPPORTED":
            return dict(unsupported=list(map(_number, head[1:])))
        if len(head) == 4 and head[0] == "ERR" and re.fullmatch(r"E[0-9]{3}", head[1]):
            return dict(code=head[1], span=list(map(_number, head[2:])))
    if len(head) != 11 or head[0] != "OK":
        raise ValueError("invalid checker header")
    (use_count, expression_count, flow_count, signature_count, call_count,
     mutable_count, assignment_count, jump_count, array_count, index_count) = map(_number, head[1:])
    rows = iter(lines[1:])

    def fields():
        line = next(rows, None)
        if line is None:
            raise ValueError("missing checker row")
        return line.split()

    def typed_spans(count, *, parameters=False):
        result = []
        for _ in range(_number(count)):
            if parameters:
                start, end, ty, *length = fields()
                value = _shape(ty, length)
            else:
                start, end, ty = fields()
                value = _site(ty)
            result.append(dict(span=[_number(start), _number(end)], type=value))
        return result

    uses, expressions = [], []
    for _ in range(use_count):
        start, end, target, stop, ty = fields()
        uses.append(dict(use=[_number(start), _number(end)], declaration=[_number(target), _number(stop)],
                         type=_scalar(ty)))
    for _ in range(expression_count):
        row = fields()
        if len(row) == 3:
            start, end, ty = row
            expressions.append(dict(literal=[_number(start), _number(end)], type=_scalar(ty)))
        elif len(row) == 5:
            start, end, a, b, ty = row
            expressions.append(dict(operator=[_number(start), _number(end)], operand=[_number(a), _number(b)],
                                    type=_scalar(ty)))
        else:
            start, end, a, b, c, d, ty = row
            expressions.append(dict(operator=[_number(start), _number(end)], left=[_number(a), _number(b)],
                                    right=[_number(c), _number(d)], type=_scalar(ty)))
    flow = []
    for _ in range(flow_count):
        kind, start, end, a, b, ty = fields()
        if kind not in {"if", "while", "return"}:
            raise ValueError("invalid flow kind")
        flow.append(dict(kind=kind, keyword=[_number(start), _number(end)],
                         expression=[_number(a), _number(b)], type=_site(ty)))
    signatures, calls = [], []
    for _ in range(signature_count):
        start, end, ty, count, *length = fields()
        signatures.append(dict(declaration=[_number(start), _number(end)], type=_shape(ty, length),
                               parameters=typed_spans(count, parameters=True)))
    for _ in range(call_count):
        start, end, a, b, c, d, ty, count = fields()
        calls.append(dict(call=[_number(start), _number(end)], callee=[_number(a), _number(b)],
                          declaration=[_number(c), _number(d)], type=_site(ty), arguments=typed_spans(count)))
    mutables, assignments, jumps = [], [], []
    arrays, indices = [], []
    for _ in range(mutable_count):
        kind, start, end, a, b, ty = fields()
        if kind != "mut":
            raise ValueError("invalid mutable row")
        mutables.append(dict(declaration=[_number(start), _number(end)], expression=[_number(a), _number(b)],
                             type=_scalar(ty)))
    for _ in range(assignment_count):
        kind, start, end, a, b, c, d, e, f, ty = fields()
        if kind != "assignment":
            raise ValueError("invalid assignment row")
        assignments.append(dict(operator=[_number(start), _number(end)], target=[_number(a), _number(b)],
                                declaration=[_number(c), _number(d)], expression=[_number(e), _number(f)],
                                type=_site(ty)))
    for _ in range(jump_count):
        kind, start, end, a, b = fields()
        if kind not in {"break", "continue"}:
            raise ValueError("invalid loop jump")
        jumps.append(dict(kind=kind, keyword=[_number(start), _number(end)], loop=[_number(a), _number(b)]))
    for _ in range(array_count):
        kind, start, end, a, b, ty, length, initializer, *tail = fields()
        if kind not in {"let", "mut", "argument", "assign", "return"}:
            raise ValueError("invalid array binding")
        fact = dict(kind=kind, declaration=[_number(start), _number(end)], expression=[_number(a), _number(b)],
                    type=_scalar(ty), length=_number(length), initializer=initializer)
        if initializer == "copy":
            first, last = map(_number, tail)
            fact["source"] = [first, last]
        elif initializer not in {"list", "repeat", "call"} or tail:
            raise ValueError("invalid array initializer")
        arrays.append(fact)
    for _ in range(index_count):
        kind, start, end, a, b, c, d, e, f, ty, length, *tail = fields()
        fact = dict(kind=kind, operator=[_number(start), _number(end)], target=[_number(a), _number(b)],
                    declaration=[_number(c), _number(d)], expression=[_number(e), _number(f)],
                    type=_scalar(ty), length=_number(length))
        if kind == "write":
            op, stop, value, last = map(_number, tail)
            fact.update(assignment=[op, stop], value=[value, last])
        elif kind != "read" or tail:
            raise ValueError("invalid index access")
        indices.append(fact)
    if next(rows, None) is not None:
        raise ValueError("unexpected checker rows")
    return dict(uses=uses, expressions=expressions, flow=flow, signatures=signatures, calls=calls,
                mutables=mutables, assignments=assignments, jumps=jumps, arrays=arrays, indices=indices)


def compare(source, output):
    expected = reference(source)
    try:
        worker = _reply(output)
    except ValueError as error:
        return dict(status="mismatch", python=expected, reason=str(error))
    status = "mismatch"
    if "unsupported" in worker and "code" not in expected:
        # Only valid programs can pin the unsupported boundary. A refusal
        # must still point to a source token using UTF-8 byte coordinates.
        spans = ByteSpans(source)
        if any(spans(token)[:2] == worker["unsupported"] for token in Parser(source).tokens
               if token.start < token.end):
            status = "unsupported"
    elif worker == expected:
        status = "diagnostic_match" if "code" in expected else "match"
    return dict(status=status, python=expected, worker=worker)


def inventory(checker, cases):
    rows, errors = [], []
    for path, expected in sorted(cases.items()):
        data = (ROOT / path).read_bytes()
        source = data.decode("utf-8")
        result = run_driver(checker, data, lambda output: compare(source, output))
        status = result["status"]
        observed = result["python"]["code"] if status == "diagnostic_match" else status
        if observed != expected:
            errors.append(f"{path}: expected {expected}, got {observed}")
        rows.append(dict(path=path, expected=expected, sha256=hashlib.sha256(data).hexdigest(), **result))
    if not rows:
        raise ValueError("empty semantic corpus")
    return dict(format="crank.selfhost.semantics.v9", counts=Counter(row["status"] for row in rows),
                files=rows, errors=errors)


def main(argv=None):
    from tools.checks.selfhost_semantic_cases import CASES

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--checker", required=True, type=Path, help="prebuilt semantic checker driver")
    args = cli.parse_args(argv)
    try:
        report = inventory(args.checker.resolve(strict=True), CASES)
    except (OSError, ValueError) as error:
        cli.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
