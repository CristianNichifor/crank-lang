"""Random programs in the small language of applications/type_checker, for its tests.

program(random) gives a program without a mistake, as {module name: text} with main first.
program(random, "E001") plants one mistake with that code and gives its place as well.
damaged(files, random) breaks a program at a few tokens; large(lines) is one long program.
"""
import re

MARK = "\x01"
INT, BOOL, STR = "Int", "Bool", "Str"
PLANTS = ("T001", "T002", "T003", "T004", "P001", "M001", "M002", "N001", "N002", "N003", "N004", "N005", "N006", "N007", "N008",
          "E001", "E002", "E003", "E004", "E005", "E006", "E007", "E008", "E009", "E010", "E011", "X001", "X002")
WORDS = re.compile(r"\"(?:[^\"\\\n]|\\.)*\"|[A-Za-z_][A-Za-z0-9_]*|[0-9]+|->|=>|==|!=|<=|>=|&&|\|\||\s+|.", re.S)


class Declared:
    """A record or an enum. members are (name, type) or (name, [types]); a type is INT, BOOL, STR, ("param", index) or
    ("named", Declared, [types])."""

    def __init__(self, module, name, kind, params, members):
        self.module, self.name, self.kind, self.params, self.members = module, name, kind, params, members


class Function:
    def __init__(self, module, name, params, takes, result):
        self.module, self.name, self.params, self.takes, self.result = module, name, params, takes, result


def replace(of, args):
    if isinstance(of, str): return of
    if of[0] == "param": return args[of[1]]
    return ("named", of[1], [replace(part, args) for part in of[2]])


def mentions(of, index=None):
    """Whether a type holds the type parameter index, or any at all."""
    if isinstance(of, str): return False
    if of[0] == "param": return index is None or of[1] == index
    return any(mentions(part, index) for part in of[2])


def head(of):
    return of if isinstance(of, str) else of[1]


class Writer:
    def __init__(self, random, plant):
        self.r, self.plant, self.count = random, plant, 0
        self.types, self.functions, self.text, self.imports = [], [], {}, {}

    def chance(self, share):
        return self.r.random() < share

    def planted(self, code, share=0.15):
        """Whether the mistake goes in here. It goes in once."""
        if self.plant != code or not self.chance(share): return False
        self.plant = None
        return True

    def fresh(self, start="v"):
        self.count += 1
        return f"{start}{self.count}"

    # Types.

    def seen(self, things):
        return [thing for thing in things if thing.module == self.module or thing.module in self.imports[self.module]]

    def some_type(self, params, depth=2):
        choices = [INT, INT, BOOL, STR] + [("param", index) for index in range(params)] * 2
        if depth and self.seen(self.types) and self.chance(0.6):
            of = self.r.choice(self.seen(self.types))
            return ("named", of, [self.some_type(params, depth - 1) for _ in range(of.params)])
        return self.r.choice(choices)

    def path(self, of):
        return of.name if of.module == self.module else f"{of.module}.{of.name}"

    def spell(self, of):
        if isinstance(of, str):
            if self.planted("N004"): return MARK + "Nowhere"
            if self.planted("E003"): return f"{MARK}{of}[Int]"
            return of
        if of[0] == "param": return "ABC"[of[1]]
        path = self.path(of[1])
        if "." in path and self.planted("N007"): return path.split(".")[0] + f".{MARK}Nowhere"
        if of[2] and self.planted("E003"): return path.replace(of[1].name, MARK + of[1].name)
        return path + (f"[{', '.join(map(self.spell, of[2]))}]" if of[2] else "")

    def params(self, count):
        return f"[{', '.join('ABC'[:count])}]" if count else ""

    # Expressions. A closed one says its whole type by itself; another one may leave a
    # part of it to the place that it stands in. checked is a place whose type is known
    # before the value is read, so that a value of another type is a mistake there.

    def expression(self, of, depth, closed=False, checked=False):
        if self.planted("N003", 0.05): return MARK + "nowhere"
        if self.planted("T004", 0.03): return MARK + "9223372036854775808"
        if self.planted("E008", 0.05) and self.here: return MARK + self.r.choice(self.here).name
        if checked and self.planted("E001"):
            other = self.r.choice([kind for kind in (INT, BOOL, STR) if kind != of])
            return MARK + self.expression(other, 0, closed=True)
        if checked and self.locals and self.planted("E007"):
            return f"{MARK}{self.r.choice(self.locals)[0]}({self.expression(INT, 0, True)})"
        found = [name for name, kind in self.locals if kind == of]
        if found and (self.chance(0.4) or depth <= 0): return self.r.choice(found)
        if depth > 0 and self.chance(0.35):
            text = self.call(of, depth) if self.chance(0.6) else self.field(of, depth)
            if text: return text
        if of == INT:
            if depth > 0 and self.chance(0.4):
                left, right = (self.expression(INT, depth - 1, True, True) for _ in range(2))
                return f"({left} {self.r.choice('+-*/%')} {right})"
            return self.r.choice(["-", ""]) * (not checked) + str(self.r.randrange(1000))
        if of == BOOL:
            if depth > 0 and self.chance(0.6): return f"({self.comparison(depth - 1)})"
            return self.r.choice(["true", "false"])
        if of == STR:
            if self.planted("T003", 0.3): return f"\"a{MARK}\\q\""
            if self.planted("T002", 0.3): return f"{MARK}\"open\n"
            return self.r.choice(['"a"', '"a b"', r'"\n\"x\\"', '""'])
        if of[0] == "param": return self.r.choice(found)
        return self.made(of, depth, closed)

    def comparison(self, depth):
        what = self.r.randrange(4)
        if what == 0: return "!" + self.expression(BOOL, depth, True, True)
        kind = [None, INT, BOOL, self.some_type(0, 1)][what]
        operator = [None, ["<", "<=", ">", ">="], ["&&", "||"], ["==", "!="]][what]
        left = self.expression(kind, depth, True, what != 3)
        return f"{left} {self.r.choice(operator)} {self.expression(kind, depth, False, isinstance(kind, str))}"

    def made(self, of, depth, closed):
        """A record or a variant of the type."""
        declared, args = of[1], of[2]
        if declared.kind == "type":
            if self.planted("N005"): return f"{self.path(declared)}.{MARK}Nowhere"
            wanted = [(name, kind) for name, kind in declared.members]
            known = all(any(mentions(kind, index) for _, kind in wanted) for index in range(declared.params))
            if closed and not known: return self.hoisted(of)
            inits = [f"{name}: {self.expression(replace(kind, args), depth - 1, closed, not mentions(kind))}" for name, kind in wanted]
            self.r.shuffle(inits)
            path = self.path(declared)
            marked = path.replace(declared.name, MARK + declared.name)
            if inits and self.planted("E006"): return f"{marked} {{ {', '.join(inits[1:])} }}"
            if self.planted("N006"): inits.append(f"{MARK}nowhere: 1")
            elif inits and self.planted("N001"): inits.append(MARK + inits[0])
            return f"{path} {{ {', '.join(inits)} }}"
        if self.planted("N005"): return f"{self.path(declared)}.{MARK}Nowhere"
        if self.planted("N008"): return self.path(declared).replace(declared.name, MARK + declared.name) + " { a: 1 }"
        choices = declared.members if depth > 0 else declared.members[:1]
        if closed:
            choices = [member for member in choices if all(any(mentions(kind, i) for kind in member[1]) for i in range(declared.params))]
            if not choices: return self.hoisted(of)
        name, payload = self.r.choice(choices)
        parts = [self.expression(replace(kind, args), depth - 1, closed, not mentions(kind)) for kind in payload]
        if self.planted("E002"): return f"{self.path(declared)}.{MARK}{name}({', '.join([*parts, '1'])})"
        return f"{self.path(declared)}.{name}" + (f"({', '.join(parts)})" if parts else "")

    def hoisted(self, of):
        """A local with a written type, for a value that does not say its type."""
        name = self.fresh()
        value = self.made(of, 1, False)
        self.before.append(f"let {name}: {self.spell(of)} = {value};")
        return name

    def call(self, of, depth):
        """A call of a function that gives this type, or None. Its type parameters follow from its arguments."""
        fitting = [f for f in self.seen(self.functions) if (f.result == of and not mentions(of)) or f.result == ("param", 0)]
        if not fitting: return None
        f = self.r.choice(fitting)
        args = [of if f.result == ("param", 0) and index == 0 else self.r.choice([INT, BOOL, STR]) for index in range(f.params)]
        path = self.path(f)
        if "." in path and self.planted("N007"): return f"{f.module}.{MARK}nowhere()"
        parts = [self.expression(replace(kind, args), depth - 1, mentions(kind), not mentions(kind)) for kind in f.takes]
        if self.planted("E002"): return f"{MARK}{path}({', '.join([*parts, '1'])})"
        return f"{path}({', '.join(parts)})"

    def field(self, of, depth):
        """A field of this type from a record at hand, or None."""
        found = []
        for name, kind in self.locals:
            if isinstance(kind, str): continue
            if kind[0] == "named" and kind[1].kind == "type":
                if self.planted("N006"): return f"{name}.{MARK}nowhere"
                found += [f"{name}.{member}" for member, declared in kind[1].members if replace(declared, kind[2]) == of]
        return self.r.choice(found) if found else None

    # Patterns: a way to take a type apart without a rest, as a list of arms that do not overlap.

    def arms(self, of, depth):
        """[(pattern, {name: type})]"""
        if depth <= 0 or isinstance(of, tuple) and (of[0] == "param" or of[1].kind == "type") or self.chance(0.25):
            if self.chance(0.4): return [("_", {})]
            name = self.fresh("p")
            return [(name, {name: of})]
        if of == BOOL: return [("true", {}), ("false", {})]
        if of in (INT, STR):
            every = ["0", "1", "7"] if of == INT else ['"a"', '"b"', '""']
            return [(text, {}) for text in self.r.sample(every, self.r.randrange(1, 3))] + [("_", {})]
        found = []
        for name, payload in of[1].members:
            rows = [([], {})]
            for kind in payload:
                columns = self.arms(replace(kind, of[2]), depth - 1 if len(rows) < 4 else 0)
                rows = [([*texts, text], {**names, **more}) for texts, names in rows for text, more in columns]
            for texts, names in rows: found.append((f"{self.path(of[1])}.{name}" + (f"({', '.join(texts)})" if texts else ""), names))
        return found

    # Statements.

    def block(self, body, indent, returns=None):
        """body() between braces, with the locals it adds forgotten after it."""
        kept, before = list(self.locals), self.before
        self.before = []
        lines = body(indent + 1)
        self.locals, self.before = kept, before
        return "{\n" + "".join(lines) + "    " * indent + "}"

    def line(self, indent, make):
        """A statement behind the lets that its expressions asked for."""
        self.before = []
        text = make()
        lines = [*self.before, text]
        self.before = []
        return ["    " * indent + line + "\n" for line in lines]

    def statements(self, indent, depth):
        lines = []
        for _ in range(self.r.randrange(1, 4)): lines += self.statement(indent, depth)
        return lines

    def statement(self, indent, depth):
        if self.planted("P001"): return ["    " * indent + f"let {MARK}= 3;\n"]
        if self.planted("T001"): return ["    " * indent + f"let {self.fresh()} = {MARK}@ 3;\n"]
        if self.planted("E011"): return ["    " * indent + f"{MARK}{self.name} = 3;\n"]
        if self.planted("N003", 0.05): return ["    " * indent + f"{MARK}nowhere = 3;\n"]
        opened = [of for of in self.seen(self.types) if of.kind == "enum" and of.params and not of.members[0][1]]
        if opened and self.plant in ("E004", "E005", "E010"):
            of, name = self.r.choice(opened), self.fresh()
            value = f"{self.path(of)}.{MARK * (self.plant == 'E004')}{of.members[0][0]}"
            if self.planted("E004"): return ["    " * indent + f"let {name} = {value};\n"]
            inside = [member for member in of.members if ("param", 0) in member[1]]
            if inside and of.params == 1 and self.planted("E005"):
                at = inside[0][1].index(("param", 0))
                parts = ", ".join("p" if index == at else "_" for index in range(len(inside[0][1])))
                return ["    " * indent + f"match {value} {{ {self.path(of)}.{inside[0][0]}({parts}) => {{ p.{MARK}nowhere; }} _ => {{}} }}\n"]
            if inside and of.params == 1 and self.planted("E010"):
                parts = [name if kind == ("param", 0) else None for kind in inside[0][1]]
                if None not in parts:
                    return ["    " * indent + f"let {name} = {value};\n", "    " * indent + f"{name} = {MARK}{self.path(of)}.{inside[0][0]}({', '.join(parts)});\n"]
        what = self.r.randrange(8) if depth > 0 else self.r.randrange(4)
        if what in (0, 1) or not self.locals: return self.line(indent, self.let)
        if what == 2:
            name, of = self.r.choice(self.locals)
            return self.line(indent, lambda: f"{name} = {self.expression(of, 2, False, isinstance(of, str))};")
        if what == 3: return self.line(indent, lambda: f"{self.expression(self.some_type(0), 2, True)};")
        if what == 4:
            lines = self.line(indent, lambda: f"if {self.expression(BOOL, 2, True, True)} ")
            lines[-1] = lines[-1][:-1] + self.block(lambda i: self.statements(i, depth - 1), indent)
            if self.chance(0.5): lines[-1] += " else " + self.block(lambda i: self.statements(i, depth - 1), indent)
            return [*lines, "\n"]
        if what == 5:
            lines = self.line(indent, lambda: f"while {self.expression(BOOL, 1, True, True)} ")
            lines[-1] = lines[-1][:-1] + self.block(lambda i: self.statements(i, depth - 1), indent)
            return [*lines, "\n"]
        return self.match(indent, lambda i: self.statements(i, depth - 1))

    def let(self):
        of = self.some_type(self.own)
        name = self.fresh()
        hidden = [local for local, kind in self.locals if isinstance(kind, str) or kind[0] != "param"]
        if hidden and self.chance(0.1): name = self.r.choice(hidden)
        if mentions(of) and not self.can(of): of = INT
        written = self.chance(0.5)
        kind = f": {self.spell(of)}" if written else ""
        value = self.expression(of, 3, not written, written and isinstance(of, str))
        self.locals = [local for local in self.locals if local[0] != name] + [(name, of)]
        return f"let {name}{kind} = {value};"

    def can(self, of):
        """Whether there are values for the type parameters in a type."""
        return all(any(kind == ("param", index) for _, kind in self.locals) for index in range(self.own) if mentions(of, index))

    def match(self, indent, body):
        fitting = [of for of in self.seen(self.types) if of.kind == "enum"]
        of = self.r.choice([INT, BOOL, STR, *[("named", of, [self.r.choice([INT, BOOL, STR, self.some_type(0)]) for _ in range(of.params)]) for of in fitting * 3]])
        lines = self.line(indent, lambda: self.expression(of, 2, True))
        arms = self.arms(of, 3)
        while len(arms) > 24: arms = self.arms(of, 2)
        start = "match "
        if len(arms) > 1 and self.planted("X001", 0.5):
            # The last arm may be the rest of the others, so it is the one that cannot be missed.
            arms.pop()
            start = MARK + start
        elif self.planted("X002", 0.5):
            arms.append((MARK + arms[self.r.randrange(len(arms))][0], None))
        text = ""
        kept = self.locals
        for pattern, names in arms:
            if names is None: names, pattern = {}, re.sub(r"\bp\d+\b", "_", pattern)
            if names and self.planted("N001", 0.3) and len(names) > 1:
                first, *_, last = names
                pattern = re.sub(rf"\b{last}\b", MARK + first, pattern)
                names = {name: kind for name, kind in names.items() if name not in (first, last)}
            self.locals = [*kept, *names.items()]
            text += "    " * (indent + 1) + f"{pattern} => {self.block(body, indent + 1)}\n"
        self.locals = kept
        lines[-1] = "    " * indent + start + lines[-1].strip() + " {\n" + text + "    " * indent + "}\n"
        return lines

    def ending(self, of, indent, depth):
        """Statements that end in a return of the type on every way."""
        lines = self.statements(indent, depth)
        give = lambda i: self.ending(of, i, 0)
        if depth > 0 and self.chance(0.4): return [*lines, *self.match(indent, give)]
        if depth > 0 and self.chance(0.3):
            lines += self.line(indent, lambda: f"if {self.expression(BOOL, 1, True, True)} ")
            lines[-1] = lines[-1][:-1] + self.block(give, indent) + " else " + self.block(give, indent) + "\n"
            return lines
        return [*lines, *self.line(indent, lambda: f"return {self.expression(of, 3, False, isinstance(of, str))};")]

    # Items.

    def declare(self):
        name, params = self.fresh("T"), self.r.choice([0, 0, 1, 1, 2])
        title = name
        if self.planted("N002", 0.3): title = MARK + "Int"
        if self.r.random() < 0.4:
            members = [(self.fresh("f"), self.some_type(params, 1)) for _ in range(self.r.randrange(1, 4))]
            self.types.append(made := Declared(self.module, name, "type", params, members))
            if title != name: self.types.pop()
            text = ", ".join(f"{member}: {self.spell(of)}" for member, of in made.members)
            return f"type {title}{self.params(params)} {{ {text} }}\n"
        members = [(self.fresh("V"), [])]
        if self.chance(0.3): members[0][1].append(self.some_type(params, 0))
        made = Declared(self.module, name, "enum", params, members)
        for _ in range(self.r.randrange(0, 4)):
            payload = [self.some_type(params, 1) for _ in range(self.r.randrange(0, 3))]
            if self.chance(0.3): payload.append(("named", made, [("param", index) for index in range(params)]))
            members.append((self.fresh("V"), payload))
        if title == name: self.types.append(made)
        # A type that names itself cannot do so under the name of a built-in type.
        text = ", ".join(member + (f"({', '.join(map(self.spell, payload))})" if payload else "")
                         for member, payload in made.members if title == name or not any(isinstance(of, tuple) and of[0] == "named" and of[1] is made for of in payload))
        return f"enum {title}{self.params(params)} {{ {text} }}\n"

    def function(self, name=None):
        self.own = 0 if name else self.r.choice([0, 0, 0, 1, 2])
        self.name = name or self.fresh("g")
        # Each type parameter is the type of a parameter, so that a value of it is at hand.
        takes = [("param", index) for index in range(self.own)] + [self.some_type(self.own, 1) for _ in range(self.r.randrange(0, 3) if not name else 0)]
        self.locals = [(self.fresh("a"), of) for of in takes]
        result = self.r.choice([None, ("param", 0) if self.own else INT, INT, BOOL, self.some_type(self.own, 1)]) if not name else None
        parameters = [f"{local}: {self.spell(of)}" for local, of in self.locals]
        if self.locals and self.planted("N001", 0.3): 
            parameters.append(f"{MARK}{self.locals[0][0]}: Int")
            takes.append(INT)
        spelled = f" -> {self.spell(result)}" if result else ""
        self.here = [f for f in self.functions if f.module == self.module]
        self.before = []
        title = self.name
        if self.here and self.planted("N001", 0.3): title = MARK + self.here[0].name
        missing = result and self.planted("E009", 0.5)
        if result is None or missing: body = self.block(lambda i: self.statements(i, 2), 0)
        else: body = self.block(lambda i: self.ending(result, i, 2), 0)
        if missing: body = body[:-1] + MARK + "}"
        if title == self.name: self.functions.append(Function(self.module, self.name, self.own, takes, result))
        return f"fn {title}{self.params(self.own)}({', '.join(parameters)}){spelled} {body}\n"

    def program(self):
        names = ["main", "one", "two", "three"][:self.r.randrange(1, 5)]
        for index, name in enumerate(names):
            # A value may need any type that its own type is made of, so all modules behind this one are at hand.
            self.imports[name] = self.r.sample(names[index + 1:], len(names) - index - 1)
        for index, self.module in reversed(list(enumerate(names))):
            lines = [f"import {name}\n" for name in self.imports[self.module]]
            if self.planted("M001", 0.5): lines.append(f"import {MARK}nowhere\n")
            # Every way to a module comes from main, so an import of main or of itself closes the circle.
            if index and self.planted("M002", 0.5): lines.append(f"import {MARK}{self.r.choice(['main', self.module])}\n")
            items = [self.declare() for _ in range(self.r.randrange(1, 5))]
            items += [self.function() for _ in range(self.r.randrange(1, 5))]
            if self.module == "main": items.append(self.function("main"))
            self.r.shuffle(items)
            items.sort(key=lambda text: text.startswith("fn " + MARK))
            self.text[self.module] = "".join(lines) + "\n" + "\n".join(items)
        return {name: self.text[name] for name in names}


def program(random, plant=None):
    """The files, and with plant also the line "name.tiny:line:column: CODE" of the mistake."""
    while True:
        writer = Writer(random, plant)
        try:
            files = writer.program()
        except RecursionError:
            continue
        if plant is None: return {name: text.encode() for name, text in files.items()}
        for name, text in files.items():
            if MARK in text:
                before = text[:text.index(MARK)]
                place = f"{name}.tiny:{before.count(chr(10)) + 1}:{len(before) - before.rfind(chr(10))}: {plant}"
                return {name: text.replace(MARK, "").encode() for name, text in files.items()}, place


def damaged(files, random):
    """The program with one to three words taken out, doubled, exchanged or replaced."""
    changed = dict(files)
    for _ in range(random.randrange(1, 4)):
        name = random.choice(list(changed))
        words = WORDS.findall(changed[name].decode())
        at = random.choice([index for index, word in enumerate(words) if word.strip()])
        if random.random() < 0.6: at = random.choice([index for index, word in enumerate(words) if re.match('[avp0-9"]', word)] or [at])
        other = random.choice([word for word in words if word.strip()])
        # Often a value in the place of a value, so that the types are wrong and not the syntax.
        if random.random() < 0.6: other = random.choice(["1", "true", '"a"', *(word for word in words if re.fullmatch("[avp][0-9]+", word))])
        words[at:at + 1] = random.choice([[], [words[at], " ", words[at]], [other], [other, " ", words[at]], ["@"], ["\""]])
        changed[name] = "".join(words).encode()
    return changed


def large(lines):
    """One module of about this many lines without a mistake."""
    out = ["enum Option[T] { None, Some(T) }", "enum List[T] { Nil, Cons(T, List[T]) }", "type Pair[A, B] { first: A, second: B }", ""]
    number = 0
    while len(out) < lines:
        out += f"""type Point{number} {{ x: Int, y: Int, name: Str }}

enum Shape{number} {{ Circle(Point{number}, Int), Box(Pair[Point{number}, Point{number}]), Empty }}

fn first{number}[A, B](pair: Pair[A, B], other: Option[A]) -> A {{
    match other {{
        Option.Some(value) => {{ return value; }}
        Option.None => {{ return pair.first; }}
    }}
}}

fn length{number}[T](list: List[T]) -> Int {{
    let count = 0;
    match list {{
        List.Nil => {{ return count; }}
        List.Cons(_, rest) => {{ return 1 + length{number}(rest); }}
    }}
}}

fn area{number}(shape: Shape{number}, scale: Int) -> Int {{
    match shape {{
        Shape{number}.Circle(_, radius) => {{ return 3 * radius * radius * scale; }}
        Shape{number}.Box(corners) => {{
            let wide = corners.second.x - corners.first.x;
            let high = corners.second.y - corners.first.y;
            if wide < 0 || high < 0 {{ return 0 - wide * high; }}
            return wide * high * scale;
        }}
        Shape{number}.Empty => {{ return 0; }}
    }}
}}

fn use{number}(limit: Int) -> Int {{
    let origin = Point{number} {{ x: 0, y: 0, name: "origin" }};
    let corner = Point{number} {{ x: limit, y: limit * 2, name: "corner" }};
    let total = 0;
    let at = 0;
    while at < limit {{
        total = total + area{number}(Shape{number}.Box(Pair {{ first: origin, second: corner }}), at);
        at = at + 1;
    }}
    let list = List.Cons(origin, List.Cons(corner, List.Nil));
    let chosen = first{number}(Pair {{ first: 1, second: "one" }}, Option.None);
    return total + length{number}(list) + chosen + area{number}(Shape{number}.Circle(corner, 2), {'use' + str(number - 1) + '(limit)' if number else '1'});
}}
""".splitlines()
        number += 1
    return "\n".join(out).encode() + b"\n"
