"""A second type checker for the small language of applications/type_checker.

It shares no code with the Crank program, but it takes the same decisions in the
same order, since they decide where a mistake is said. It has objects in place of
tables and recursion in place of work lists. tests/test_type_checker_application.py
compares the two.

check(files) takes {module name: text}, the first one being where the check
starts, and gives the problems as sorted lines "name.tiny:line:column: CODE",
with " [name.tiny:line:column]" behind a problem that has a second place.
The limits on nesting are not modelled.
"""
import re
import sys

KEYWORDS = {"fn", "type", "enum", "import", "let", "return", "if", "else", "while", "match", "true", "false"}
BUILTIN = ("Int", "Bool", "Str", "Unit")
OPERATORS = ["->", "=>", "==", "!=", "<=", ">=", "&&", "||", "(", ")", "{", "}", "[", "]", ",", ":", ";", ".", "=", "<", ">",
             "+", "-", "*", "/", "%", "!"]
TOKEN = re.compile(rb"[ \t\r\n]+|//[^\n]*|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|\"|" + b"|".join(re.escape(o.encode()) for o in OPERATORS))
LARGEST = 9223372036854775807
ITEM_START = ("fn", "type", "enum", "import", "end")
BINARY = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 4, "<=": 4, ">": 4, ">=": 4, "+": 5, "-": 5, "*": 6, "/": 6, "%": 6}


class Token:
    def __init__(self, kind, text, at):
        self.kind, self.text, self.at = kind, text, at  # at: (module, offset)


class Module:
    def __init__(self, name, text):
        self.name, self.text, self.missing = name, text, text is None
        self.imports, self.items, self.scope, self.problems = [], [], {}, []

    def place(self, offset):
        before = self.text[:offset]
        return before.count(b"\n") + 1, offset - (before.rfind(b"\n") + 1) + 1


class Item:
    def __init__(self, kind, name, token):
        self.kind, self.name, self.token = kind, name, token
        self.type_params, self.members, self.result, self.body, self.close = [], [], None, [], None
        self.broken = "signature"


class Node:
    def __init__(self, kind, token, **fields):
        self.kind, self.token = kind, token
        self.__dict__.update(fields)


class Stop(Exception):
    pass


def lex(module, problems):
    text, tokens, at = module.text, [], 0

    def problem(code, where):
        problems.append((code, (module, where), None))

    while at < len(text):
        found = TOKEN.match(text, at)
        if not found:
            end = at + 1
            while end < len(text) and not TOKEN.match(text, end): end += 1
            problem("T001", at)
            tokens.append(Token("bad", text[at:end], (module, at)))
            at = end
            continue
        word = found.group()
        if word[:1] in b" \t\r\n" or word.startswith(b"//"):
            at = found.end()
        elif word == b'"':
            end, sound, closed = at + 1, True, False
            while end < len(text) and text[end:end + 1] != b"\n":
                byte = text[end:end + 1]
                if byte == b'"':
                    closed = True
                    end += 1
                    break
                if byte == b"\\" and end + 1 < len(text) and text[end + 1:end + 2] != b"\n":
                    if text[end + 1:end + 2] not in (b"n", b"t", b"\\", b'"'):
                        if sound: problem("T003", end)
                        sound = False
                    end += 1
                end += 1
            if not closed and sound: problem("T002", at)
            tokens.append(Token("text" if closed and sound else "bad", text[at:end], (module, at)))
            at = end
        elif word[:1].isdigit():
            if int(word) > LARGEST:
                problem("T004", at)
                tokens.append(Token("bad", word, (module, at)))
            else:
                tokens.append(Token("number", word, (module, at)))
            at = found.end()
        elif word[:1].isalpha() or word[:1] == b"_":
            name = word.decode()
            if name in KEYWORDS: kind = name
            elif name[0].isupper(): kind = "Type"
            elif name == "_": kind = "_"
            else: kind = "name"
            tokens.append(Token(kind, name, (module, at)))
            at = found.end()
        else:
            tokens.append(Token(word.decode(), word.decode(), (module, at)))
            at = found.end()
    tokens.append(Token("end", "", (module, len(text))))
    return tokens


class Parser:
    def __init__(self, module, tokens, problems):
        self.module, self.tokens, self.problems, self.at = module, tokens, problems, 0

    def kind(self, ahead=0):
        return self.tokens[min(self.at + ahead, len(self.tokens) - 1)].kind

    def take(self):
        self.at += 1
        return self.tokens[self.at - 1]

    def accept(self, kind):
        if self.kind() != kind: return False
        self.at += 1
        return True

    def expect(self, kind):
        if self.kind() != kind: raise Stop()
        return self.take()

    def more(self, close):
        return self.accept(",") and self.kind() != close

    def listed(self, close, element):
        found = []
        while self.kind() != close:
            found.append(element())
            if not self.more(close): break
        self.expect(close)
        return found

    def path(self):
        module = None
        if self.kind() == "name":
            module = self.take()
            self.expect(".")
        return Node("path", self.expect("Type"), module=module)

    def type_ref(self):
        path = self.path()
        args = self.listed("]", self.type_ref) if self.accept("[") else []
        return Node("type", path.token, path=path, args=args)

    def pattern(self):
        kind = self.kind()
        if kind == "_": return Node("wild", self.take())
        if kind in ("number", "text", "true", "false"): return Node(kind, self.take())
        if kind == "name" and self.kind(1) != ".": return Node("bind", self.take())
        if kind not in ("name", "Type"): raise Stop()
        first = self.tokens[self.at]
        path = self.path()
        self.expect(".")
        name = self.expect("Type")
        args = self.listed(")", self.pattern) if self.accept("(") else []
        return Node("variant", first, path=path, name=name, args=args)

    def expression(self, floor=1):
        first = self.tokens[self.at]
        left = self.unary()
        while BINARY.get(self.kind(), 0) >= floor:
            op = self.take().kind
            right = self.expression(BINARY[op] + 1)
            left = Node("binary", first, op=op, left=left, right=right)
        return left

    def unary(self):
        if self.kind() in ("-", "!"):
            first = self.take()
            return Node("unary", first, op=first.kind, operand=self.unary())
        first = self.tokens[self.at]
        base = self.primary()
        while True:
            if self.accept("."):
                base = Node("field", first, base=base, name=self.expect("name"))
            elif self.kind() == "(":
                self.take()
                base = Node("call", first, callee=base, args=self.listed(")", self.expression))
            else:
                return base

    def primary(self):
        kind, first = self.kind(), self.tokens[self.at]
        if kind in ("number", "text", "true", "false"): return Node(kind, self.take())
        if kind == "(":
            self.take()
            inner = self.expression()
            self.expect(")")
            return inner
        if kind == "name" and not (self.kind(1) == "." and self.kind(2) == "Type"): return Node("name", self.take())
        if kind not in ("name", "Type"): raise Stop()
        path = self.path()
        if self.kind() == "{":
            self.take()
            return Node("record", first, path=path, inits=self.listed("}", self.init))
        self.expect(".")
        name = self.expect("Type")
        args = []
        if self.kind() == "(":
            self.take()
            args = self.listed(")", self.expression)
        return Node("variant", first, path=path, name=name, args=args)

    def init(self):
        name = self.expect("name")
        self.expect(":")
        return Node("init", name, value=self.expression())

    def block(self):
        self.expect("{")
        found = []
        while self.kind() != "}": found.append(self.statement())
        self.take()
        return found

    def statement(self):
        kind, first = self.kind(), self.tokens[self.at]
        if kind == "let":
            self.take()
            name = self.expect("name")
            annotation = self.type_ref() if self.accept(":") else None
            self.expect("=")
            value = self.expression()
            self.expect(";")
            return Node("let", name, annotation=annotation, value=value)
        if kind == "return":
            self.take()
            value = None if self.kind() == ";" else self.expression()
            self.expect(";")
            return Node("return", first, value=value)
        if kind == "if": return self.conditional()
        if kind == "while":
            self.take()
            condition = self.expression()
            return Node("while", first, condition=condition, body=self.block())
        if kind == "match":
            self.take()
            value = self.expression()
            self.expect("{")
            arms = []
            while self.kind() != "}":
                pattern = self.pattern()
                self.expect("=>")
                arms.append((pattern, self.block()))
            self.take()
            return Node("match", first, value=value, arms=arms)
        if kind == "name" and self.kind(1) == "=":
            self.at += 2
            value = self.expression()
            self.expect(";")
            return Node("assign", first, value=value)
        if kind not in ("name", "Type", "number", "text", "true", "false", "(", "-", "!"): raise Stop()
        value = self.expression()
        self.expect(";")
        return Node("evaluate", first, value=value)

    def conditional(self):
        first = self.take()
        condition = self.expression()
        then = self.block()
        otherwise, has_else = [], self.accept("else")
        if has_else: otherwise = [self.conditional()] if self.kind() == "if" else self.block()
        return Node("if", first, condition=condition, then=then, otherwise=otherwise, has_else=has_else)

    def type_params(self):
        if not self.accept("["): return []
        return self.listed("]", lambda: Node("member", self.expect("Type")))

    def named_member(self):
        name = self.expect("name")
        self.expect(":")
        return Node("member", name, of=self.type_ref())

    def variant(self):
        name = self.expect("Type")
        return Node("member", name, payload=self.listed(")", self.type_ref) if self.accept("(") else [])

    def item(self):
        keyword = self.take().kind
        item = Item(keyword, None, self.expect("name" if keyword == "fn" else "Type"))
        item.name = item.token.text
        self.module.items.append(item)
        item.type_params = self.type_params()
        if keyword == "fn":
            self.expect("(")
            item.members = self.listed(")", self.named_member)
            if self.accept("->"): item.result = self.type_ref()
            if self.kind() != "{": raise Stop()
            item.broken = "body"
            item.body = self.block()
            item.close = self.tokens[self.at - 1]
        elif keyword == "type":
            self.expect("{")
            item.members = self.listed("}", self.named_member)
        else:
            self.expect("{")
            item.members = self.listed("}", self.variant)
        item.broken = None

    def file(self):
        while self.kind() != "end":
            try:
                if self.kind() == "import":
                    self.take()
                    self.module.imports.append(self.expect("name"))
                elif self.kind() in ("fn", "type", "enum"):
                    self.item()
                else:
                    raise Stop()
            except Stop:
                if self.kind() != "bad": self.problems.append(("P001", self.tokens[self.at].at, None))
                while self.kind() not in ITEM_START: self.at += 1


# Types: "Int", "Bool", "Str", "Unit", "?" (wrong in a way that was said), ("param", item, index),
# Var objects, and ("named", item, [types]).
class Var:
    def __init__(self, number, site):
        self.number, self.site, self.bound = number, site, None


def resolve(of):
    while isinstance(of, Var) and of.bound is not None: of = of.bound
    return of


def occurs(variable, of):
    of = resolve(of)
    if of is variable: return True
    return isinstance(of, tuple) and of[0] == "named" and any(occurs(variable, part) for part in of[2])


def unify(left, right):
    """'same', 'differ' or 'endless'. All arguments are tried; the first failure is the answer."""
    a, b = resolve(left), resolve(right)
    if a is b: return "same"
    if a == "?" or b == "?" and not isinstance(a, Var):
        abandon(b if a == "?" else a)
        return "same"
    if isinstance(a, Var):
        if b == "?":
            a.bound = b
        elif isinstance(b, Var):
            if a.number < b.number: b.bound = a
            else: a.bound = b
        elif occurs(a, b):
            return "endless"
        else:
            a.bound = b
        return "same"
    if isinstance(b, Var):
        if occurs(b, a): return "endless"
        b.bound = a
        return "same"
    if isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] == "named":
        if a[1] is not b[1] or len(a[2]) != len(b[2]): return "differ"
        outcome = "same"
        for one, other in zip(a[2], b[2]):
            inner = unify(one, other)
            if inner != "same" and outcome == "same": outcome = inner
        return outcome
    if isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] == "param":
        return "same" if a[1] is b[1] and a[2] == b[2] else "differ"
    return "same" if a == b else "differ"


def abandon(of):
    """Gives every variable without a type in a type the type that is wrong."""
    of = resolve(of)
    if isinstance(of, Var): of.bound = "?"
    elif isinstance(of, tuple) and of[0] == "named":
        for part in of[2]: abandon(part)


def wrong(of):
    return of == "?" or isinstance(of, tuple) and of[0] == "named" and any(wrong(part) for part in of[2])


def replace(of, args):
    if isinstance(of, tuple) and of[0] == "param": return args[of[2]]
    if isinstance(of, tuple) and of[0] == "named": return ("named", of[1], [replace(part, args) for part in of[2]])
    return of


class Checker:
    def __init__(self, files):
        self.problems, self.modules, self.by_name = [], [], {}
        self.wanted = files
        names = list(files)
        self.load(names[0])
        at = 0
        while at < len(self.modules):
            for name in self.modules[at].imports:
                if name.text not in self.by_name: self.load(name.text)
            at += 1

    def load(self, name):
        module = Module(name, self.wanted.get(name))
        self.by_name[name] = module
        self.modules.append(module)
        if not module.missing: Parser(module, lex(module, self.problems), self.problems).file()

    def problem(self, code, token, note=None):
        self.problems.append((code, token.at, note.at if note is not None else None))

    def run(self):
        for module in self.modules:
            for name in module.imports:
                if self.by_name[name.text].missing: self.problem("M001", name)
        self.circles()
        for module in self.modules: self.names(module)
        for module in self.modules:
            for item in module.items:
                item.module = module
                for member in item.members:
                    if getattr(member, "of", None) is not None: member.type = self.type_of(member.of, item)
                    member.types = [self.type_of(part, item) for part in getattr(member, "payload", [])]
                item.result_type = self.type_of(item.result, item) if item.result is not None else "Unit"
                named = [item.result_type, *(part for member in item.members for part in [getattr(member, "type", "Unit"), *member.types])]
                item.doubtful = any(wrong(of) for of in named)
        for module in self.modules:
            for item in module.items:
                if item.kind == "fn" and item.broken is None: Body(self, item).check()
        return self

    def circles(self):
        state = {module.name: 0 for module in self.modules}
        root = self.modules[0]
        path, state[root.name] = [[root, 0]], 1
        while path:
            module, at = path[-1]
            if at == len(module.imports):
                state[module.name] = 2
                path.pop()
                continue
            path[-1][1] += 1
            target = self.by_name[module.imports[at].text]
            if state[target.name] == 0:
                state[target.name] = 1
                path.append([target, 0])
            elif state[target.name] == 1:
                frame = next(frame for frame in reversed(path) if frame[0] is target)
                self.problem("M002", module.imports[at], frame[0].imports[frame[1] - 1])

    def names(self, module):
        first = {}

        def declare(name, token, meaning):
            if name in module.scope: return self.problem("N001", token, first[name])
            module.scope[name], first[name] = meaning, token

        for name in module.imports: declare(name.text, name, self.by_name[name.text])
        for item in module.items:
            if item.name in BUILTIN: self.problem("N002", item.token)
            else: declare(item.name, item.token, item)
            self.members(item.type_params, True)
            self.members(item.members, False)

    def members(self, members, types_only):
        for index, member in enumerate(members):
            if types_only and member.token.text in BUILTIN:
                self.problem("N002", member.token)
                continue
            for earlier in members[:index]:
                if earlier.token.text == member.token.text:
                    self.problem("N001", member.token, earlier.token)
                    break

    def type_item(self, module, path):
        """The record or enum that a path names, or None after saying why not."""
        if path.module is None:
            found = module.scope.get(path.token.text)
            if isinstance(found, Item): return found
            self.problem("N004", path.token)
            return None
        target = module.scope.get(path.module.text)
        if not isinstance(target, Module):
            self.problem("N003", path.module)
            return None
        if target.missing: return None
        found = target.scope.get(path.token.text)
        if isinstance(found, Item): return found
        self.problem("N007", path.token)
        return None

    def type_of(self, ref, owner):
        args = [self.type_of(part, owner) for part in ref.args]
        name, made, item = ref.path.token.text, None, None
        params = [member.token.text for member in owner.type_params]
        if ref.path.module is None and name in params: made = ("param", owner, params.index(name))
        elif ref.path.module is None and name in BUILTIN: made = name
        else: item = self.type_item(owner.module, ref.path)
        if item is not None and item.broken == "signature": return "?"
        if item is None and made is None: return "?"
        wanted = len(item.type_params) if item is not None else 0
        if len(args) != wanted:
            self.problem("E003", ref.path.token, item.token if item is not None else None)
            return "?"
        return made if item is None else ("named", item, args)


def index_of(members, name):
    for index, member in enumerate(members):
        if member.token.text == name: return index
    return None


class Body:
    """One function: names first, then types, then the matches."""

    def __init__(self, checker, item):
        self.checker, self.item, self.module = checker, item, item.module
        self.visible, self.variables, self.matches = [], [], []
        self.problem = checker.problem

    def check(self):
        item = self.item
        for member in item.members:
            if self.local(member.token.text) is None: self.visible.append((member.token.text, member.token, [member.type]))
        self.names_block(item.body)
        self.result = item.result_type
        self.result_at = item.result.path.token if item.result is not None else item.token
        self.block(item.body)
        if self.result not in ("Unit", "?") and not returns(item.body): self.problem("E009", item.close, self.result_at)
        for match in self.matches: self.coverage(match)
        said = None
        for variable in self.variables:
            if variable.bound is not None: continue
            variable.bound = "?"
            if variable.site is not said: self.problem("E004", variable.site)
            said = variable.site

    # Names. A local is (name, token, [type]); the type comes later.

    def local(self, name):
        for found in reversed(self.visible):
            if found[0] == name: return found
        return None

    def names_block(self, statements):
        mark = len(self.visible)
        for statement in statements: self.names_statement(statement)
        del self.visible[mark:]

    def names_statement(self, s):
        if s.kind == "let":
            self.names_expression(s.value)
            s.annotated = self.checker.type_of(s.annotation, self.item) if s.annotation is not None else None
            s.local = (s.token.text, s.token, ["?"])
            self.visible.append(s.local)
        elif s.kind == "assign":
            self.names_expression(s.value)
            s.local = self.local(s.token.text)
            if s.local is None: self.problem("N003" if s.token.text not in self.module.scope else "E011", s.token)
        elif s.kind == "return":
            if s.value is not None: self.names_expression(s.value)
        elif s.kind == "if":
            self.names_expression(s.condition)
            self.names_block(s.then)
            self.names_block(s.otherwise)
        elif s.kind == "while":
            self.names_expression(s.condition)
            self.names_block(s.body)
        elif s.kind == "match":
            self.names_expression(s.value)
            for pattern, body in s.arms:
                mark = len(self.visible)
                self.names_pattern(pattern, mark)
                self.names_block(body)
                del self.visible[mark:]
        else:
            self.names_expression(s.value)

    def variant(self, node):
        """(enum, index) for Enum.Name, or None after saying why not."""
        of = self.checker.type_item(self.module, node.path)
        if of is None or of.broken == "signature": return None
        index = index_of(of.members, node.name.text) if of.kind == "enum" else None
        if index is None:
            self.problem("N005", node.name, of.token)
            return None
        return of, index

    def names_pattern(self, p, first):
        if p.kind == "bind":
            p.local = (p.token.text, p.token, ["?"])
            for earlier in self.visible[first:]:
                if earlier[0] == p.token.text:
                    self.problem("N001", p.token, earlier[1])
                    break
            else:
                self.visible.append(p.local)
        elif p.kind == "variant":
            p.ref = self.variant(p)
            for part in p.args: self.names_pattern(part, first)

    def names_expression(self, e):
        e.ref = None
        if e.kind == "name":
            name = e.token.text
            found = self.local(name)
            if found is not None: e.ref = ("local", found)
            elif isinstance(self.module.scope.get(name), Item): e.ref = ("function", self.module.scope[name])
            else: self.problem("E008" if name in self.module.scope else "N003", e.token)
        elif e.kind == "field":
            base = e.base
            target = self.module.scope.get(base.token.text) if base.kind == "name" and self.local(base.token.text) is None else None
            if isinstance(target, Module):
                found = None if target.missing else target.scope.get(e.name.text)
                if isinstance(found, Item): e.ref = ("function", found)
                else:
                    e.ref = ("poison",)
                    if not target.missing: self.problem("N007", e.name)
            else:
                self.names_expression(base)
        elif e.kind == "call":
            self.names_expression(e.callee)
            for arg in e.args: self.names_expression(arg)
        elif e.kind == "variant":
            e.ref = self.variant(e)
            for arg in e.args: self.names_expression(arg)
        elif e.kind == "record":
            of = self.checker.type_item(self.module, e.path)
            if of is not None and of.broken != "signature":
                if of.kind == "type": e.ref = of
                else: self.problem("N008", e.path.token, of.token)
            for init in e.inits: self.names_expression(init.value)
        elif e.kind == "unary":
            self.names_expression(e.operand)
        elif e.kind == "binary":
            self.names_expression(e.left)
            self.names_expression(e.right)

    # Types.

    def expect(self, wanted, found, token, note=None):
        outcome = unify(wanted, found)
        if outcome == "same": return True
        self.problem("E001" if outcome == "differ" else "E010", token, note)
        abandon(wanted)
        abandon(found)
        return False

    def fresh(self, item, site):
        made = [Var(len(self.variables) + index, site) for index in range(len(item.type_params))]
        self.variables.extend(made)
        return made

    def give_up(self, variables):
        for variable in variables: unify(variable, "?")

    def unexpected(self, expressions):
        """Expressions that nothing is expected of, because of a problem that was said."""
        for e in expressions: abandon(self.expression(e))

    def block(self, statements):
        for statement in statements: self.statement(statement)

    def statement(self, s):
        if s.kind == "let":
            found = self.expression(s.value)
            if s.annotation is not None:
                self.expect(s.annotated, found, s.value.token, s.annotation.path.token)
                found = s.annotated
            s.local[2][0] = found
        elif s.kind == "assign":
            found = self.expression(s.value)
            if s.local is not None: self.expect(s.local[2][0], found, s.value.token, s.local[1])
        elif s.kind == "return":
            if s.value is None: self.expect(self.result, "Unit", s.token, self.result_at)
            else: self.expect(self.result, self.expression(s.value), s.value.token, self.result_at)
        elif s.kind == "if":
            self.expect("Bool", self.expression(s.condition), s.condition.token)
            self.block(s.then)
            self.block(s.otherwise)
        elif s.kind == "while":
            self.expect("Bool", self.expression(s.condition), s.condition.token)
            self.block(s.body)
        elif s.kind == "match":
            found = self.expression(s.value)
            sound = resolve(found) != "?"
            for pattern, body in s.arms:
                if not self.pattern(pattern, found): sound = False
                self.block(body)
            if sound: self.matches.append(s)
        else:
            self.expression(s.value)

    def pattern(self, p, wanted):
        if p.kind == "wild": return True
        if p.kind == "bind":
            p.local[2][0] = wanted
            return True
        if p.kind == "number": return self.expect(wanted, "Int", p.token)
        if p.kind == "text": return self.expect(wanted, "Str", p.token)
        if p.kind in ("true", "false"): return self.expect(wanted, "Bool", p.token)
        if p.ref is None:
            for part in p.args: self.pattern(part, "?")
            return False
        of, index = p.ref
        member = of.members[index]
        variables = self.fresh(of, p.token)
        sound = self.expect(wanted, ("named", of, list(variables)), p.token)
        if len(p.args) != len(member.types):
            self.problem("E002", p.name, member.token)
            for part in p.args: self.pattern(part, "?")
            self.give_up(variables)
            return False
        for part, declared in zip(p.args, member.types):
            if not self.pattern(part, replace(declared, variables)): sound = False
        if of.doubtful: self.give_up(variables)
        return sound

    def expression(self, e):
        kind = e.kind
        if kind == "number": return "Int"
        if kind == "text": return "Str"
        if kind in ("true", "false"): return "Bool"
        if kind == "name":
            if e.ref is None: return "?"
            if e.ref[0] == "local": return e.ref[1][2][0]
            self.problem("E008", e.token)
            return "?"
        if kind == "field": return self.field(e)
        if kind == "call": return self.call(e)
        if kind == "variant":
            if e.ref is None:
                self.unexpected(e.args)
                return "?"
            of, index = e.ref
            member = of.members[index]
            variables = self.fresh(of, e.name)
            if len(e.args) != len(member.types):
                self.problem("E002", e.name, member.token)
                self.unexpected(e.args)
                self.give_up(variables)
            else:
                for arg, declared in zip(e.args, member.types):
                    self.expect(replace(declared, variables), self.expression(arg), arg.token, member.token)
                if of.doubtful: self.give_up(variables)
            return ("named", of, list(variables))
        if kind == "record": return self.record(e)
        if kind == "unary":
            wanted = "Int" if e.op == "-" else "Bool"
            self.expect(wanted, self.expression(e.operand), e.operand.token)
            return wanted
        first, second = self.expression(e.left), self.expression(e.right)
        if e.op in ("==", "!="):
            self.expect(first, second, e.right.token)
            return "Bool"
        operand = "Bool" if e.op in ("&&", "||") else "Int"
        self.expect(operand, first, e.left.token)
        self.expect(operand, second, e.right.token)
        return "Int" if e.op in "+-*/%" else "Bool"

    def field(self, e):
        if e.ref is not None:
            if e.ref[0] == "function": self.problem("E008", e.name)
            return "?"
        whole = resolve(self.expression(e.base))
        if whole == "?": return "?"
        if isinstance(whole, Var):
            self.problem("E005", e.name)
            whole.bound = "?"
            return "?"
        if isinstance(whole, tuple) and whole[0] == "named":
            declared = whole[1]
            if declared.broken == "signature": return "?"
            index = index_of(declared.members, e.name.text) if declared.kind == "type" else None
            if index is None:
                self.problem("N006", e.name, declared.token)
                return "?"
            return replace(declared.members[index].type, whole[2])
        self.problem("N006", e.name)
        return "?"

    def call(self, e):
        callee, item = e.callee, None
        ref = getattr(callee, "ref", None)
        if callee.kind in ("name", "field") and ref is not None and ref[0] == "function": item = ref[1]
        elif resolve(self.expression(callee)) != "?": self.problem("E007", e.token)
        if item is None or item.broken == "signature":
            self.unexpected(e.args)
            return "?"
        variables = self.fresh(item, e.token)
        if len(e.args) != len(item.members):
            self.problem("E002", e.token, item.token)
            self.unexpected(e.args)
            self.give_up(variables)
        else:
            for arg, member in zip(e.args, item.members):
                found = self.expression(arg)
                self.expect(replace(member.type, variables), found, arg.token, member.token)
            if item.doubtful: self.give_up(variables)
        return replace(item.result_type, variables)

    def record(self, e):
        if e.ref is None:
            self.unexpected([init.value for init in e.inits])
            return "?"
        declared = e.ref
        variables = self.fresh(declared, e.path.token)
        seen = []
        for init in e.inits:
            found = self.expression(init.value)
            index = index_of(declared.members, init.token.text)
            earlier = [other for other in seen if other.token.text == init.token.text]
            seen.append(init)
            if index is None:
                self.problem("N006", init.token, declared.token)
                self.give_up(variables)
                abandon(found)
            elif earlier:
                self.problem("N001", init.token, earlier[0].token)
                abandon(found)
            else:
                self.expect(replace(declared.members[index].type, variables), found, init.value.token, declared.members[index].token)
        for member in declared.members:
            if all(init.token.text != member.token.text for init in e.inits):
                self.problem("E006", e.path.token)
                self.give_up(variables)
                break
        if declared.doubtful: self.give_up(variables)
        return ("named", declared, list(variables))

    # Matches, by taking the first value apart (Maranget 2007).

    def coverage(self, match):
        rows = []
        for pattern, _ in match.arms:
            if not useful(rows, [pattern]): self.problem("X002", pattern.token)
            rows.append([pattern])
        if useful(rows, [None]): self.problem("X001", match.token)


def returns(statements):
    for s in statements:
        if s.kind == "return": return True
        if s.kind == "if" and s.has_else and returns(s.then) and returns(s.otherwise): return True
        if s.kind == "match" and s.arms and all(returns(body) for _, body in s.arms): return True
    return False


def head(pattern):
    """None for a pattern that takes every value, else what the value must be made with."""
    if pattern is None or pattern.kind in ("wild", "bind"): return None
    if pattern.kind == "variant": return ("variant", pattern.ref[0], pattern.ref[1])
    if pattern.kind == "number": return ("number", int(pattern.token.text))
    return (pattern.kind, pattern.token.text)


def same_head(a, b):
    return a[0] == b[0] and all(x is y or (not isinstance(x, Item) and x == y) for x, y in zip(a[1:], b[1:]))


def parts_of(made):
    return len(made[1].members[made[2]].types) if made[0] == "variant" else 0


def specialized(rows, made):
    kept = []
    for row in rows:
        first = head(row[0])
        if first is None: kept.append([None] * parts_of(made) + row[1:])
        elif same_head(first, made): kept.append(list(getattr(row[0], "args", [])) + row[1:])
    return kept


def all_of(heads):
    """Every constructor of the type, when the heads are all of them; else None."""
    if not heads: return None
    if heads[0][0] == "variant":
        enum = heads[0][1]
        every = [("variant", enum, index) for index in range(len(enum.members))]
    elif heads[0][0] in ("true", "false"):
        every = [("false", "false"), ("true", "true")]
    else:
        return None
    return every if all(any(same_head(one, found) for found in heads) for one in every) else None


def useful(rows, asked):
    """Whether the row asked matches a value that none of the rows matches."""
    if not asked: return not rows
    first = head(asked[0])
    if first is not None: return useful(specialized(rows, first), specialized([asked], first)[0])
    every = all_of([found for found in (head(row[0]) for row in rows) if found is not None])
    if every is None: return useful([row[1:] for row in rows if head(row[0]) is None], asked[1:])
    return any(useful(specialized(rows, made), [None] * parts_of(made) + asked[1:]) for made in every)


def check(files):
    """The problems of a program, as sorted lines."""
    before = sys.getrecursionlimit()
    sys.setrecursionlimit(max(before, 20000))
    try: checker = Checker(files).run()
    finally: sys.setrecursionlimit(before)
    lines = []
    for code, (module, offset), note in checker.problems:
        line, column = module.place(offset)
        text = f"{module.name}.tiny:{line}:{column}: {code}"
        if note is not None:
            line, column = note[0].place(note[1])
            text += f" [{note[0].name}.tiny:{line}:{column}]"
        lines.append(text)
    return sorted(lines)


def split(bundle):
    """{name: text} of a text in which each module starts with a line '--- name'."""
    files, name = {}, None
    for line in bundle.splitlines(keepends=True):
        if line.startswith(b"--- "):
            name = line[4:].rstrip(b"\r\n").decode()
            files[name] = b""
        elif name is not None:
            files[name] += line
    return files if files else {"main": bundle}


if __name__ == "__main__":
    print("\n".join(check(split(open(sys.argv[1], "rb").read()))))
