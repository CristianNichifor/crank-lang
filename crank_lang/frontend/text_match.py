"""match on a str or a []u8 with strings as arms: "--name", "-n" { ... }.

The parser gives the hidden name of the value and a chain of ==, as for number arms.
Once the type is known, the chain gets its final form here. Every body stays one
block, and nothing reads the value after an arm is chosen, so an arm may change or
move what the text was read from.

- A search. An arm of one word that always leaves stands where its word is found, as in a table that
  returns. The others get a number, and a tree over it runs them:

      mut arm: u32 = 2
      if v.len == 3 { let byte = v[1] if byte < 'o' { if v == "let" { arm = 0 } } else ... } else if v.len == 4 { ... }
      if arm < 1 { ... } else { if arm < 2 { ... } else { ... } }

- A chain, for few words that need a number and hardly share a length: the number would cost more.

      if v.len == 2 and v == "-n" or v.len == 6 and v == "--name" { ... } else { ... }

docs/design/text-match-design.md, section 4, has the instructions for each lookup. From three words of one
length on, one byte is read before the words. That saves most comparisons, which are calls in Direct Wasm;
Clang Wasm pays up to 10 instructions for it with 3 to 7 such words, and gains from about 9.
"""
from collections import Counter

from crank_lang.frontend.error_handlers import diverges
from crank_lang.frontend.frontend import BOOL, STRING, Fault, Node, Ty

BYTES = Ty("slice", Ty("u8"))
# A chain holds at most this many words, and at most this many of one length.
CHAIN_WORDS, CHAIN_SAME_LENGTH = 8, 2
# Up to this many lengths are tested one after the other: Clang makes a switch of that, and of no tree.
LENGTHS = 8


def check_text_match(checker, n):
    info, body = n.attrs["literal_match"], n.attrs["body"]
    checker.expect_type(BOOL, checker.expr(n.children[0]), n.children[0])
    checker.scopes.append({})
    try:
        first = 0
        if "lowered" not in info:  # a body may be checked twice
            name = bytes_name(checker, body[0].children[0])
            if name is None:
                bind_value(checker, n, body[0])
                lower(checker, n, body[0].value, checker.lookup(body[0].value, n).ty)
                first = 1
            else:
                lower(checker, n, name, BYTES)
                del body[0]
            info["lowered"] = True
        for statement in body[first:]:
            try: checker.stmt(statement)
            except Fault as e:
                if not (e.diagnostic.follows and checker.diagnostics): checker.diagnostics.append(e.diagnostic)
    finally: checker.scopes.pop()


def bytes_name(checker, value):
    """The name of a []u8 that the tests can read in place: no arm runs between them, so it needs no copy."""
    # The editor's index takes each read for one in the source, so there the value keeps its own.
    if value.kind != "name" or checker.index_sink is not None: return None
    found = next((scope[value.value] for scope in reversed(checker.scopes) if value.value in scope), None)
    return value.value if found is not None and found.ty == BYTES else None


def bind_value(checker, n, binding):
    """Check the value once and refuse a type that has no text."""
    value = binding.children[0]
    try: checker.stmt(binding)
    except Fault:
        # An owner behind a ref cannot be bound; say what a match takes instead.
        held = value.attrs.get("resolved")
        if held is not None: refuse_value(checker, n, value, held)
        raise
    refuse_value(checker, n, value, checker.lookup(binding.value, n).ty)


def refuse_value(checker, n, value, ty):
    while ty.name == "ref" and ty.elem is not None: ty = ty.elem
    if ty == STRING or ty == BYTES: return
    place = _place(value)
    if ty.name in {"buffer", "array"} and ty.elem == Ty("u8"):
        checker.fail("E704", f"match cannot take a scrutinee of type {checker.type_display(ty)}", n, _call(place, "view({})"))
    declaration = checker.records.get(ty.name)
    if declaration is not None and _is_core_text(declaration):
        from crank_lang.frontend.error_handlers import written_name
        module = written_name(checker, declaration, n.token)[0].rpartition(".")[0] or "text"
        checker.fail("E704", f"match cannot take a scrutinee of type {module}.Text", n, _call(place, module + ".as_bytes({})"))
    checker.fail("E701", f"A text arm matches a str or a []u8, not {checker.type_display(ty)}", n)


def _place(value):
    from crank_lang.frontend.frontend import _place_text
    if value.kind == "prefix" and value.value in {"move", "ref"}: value = value.children[0]
    return _place_text(value) if value.kind in {"name", "member", "index", "deref"} else None


def _call(place, call):
    if place is None: return f"Bind the value with let, then write match {call.format('name')} {{ ... }}."
    return f"Write match {call.format(place)} {{ ... }} to match its bytes."


def _is_core_text(declaration):
    from crank_lang.frontend.error_handlers import _bundled_module
    return declaration.value.rsplit("__", 1)[-1] == "Text" and _bundled_module(declaration.token) == "core.text"


def lower(checker, n, value, ty):
    """Give the chain its final form. value is the name that the tests read."""
    info, body = n.attrs["literal_match"], n.attrs["body"]
    at = body[0].children[0].token
    arms, seen = [], {}
    rest, rest_arm = body[1:], None
    while rest and rest[0].attrs.get("literal_arm"):
        arm = rest[0]
        words = []
        for literal in _literals(arm.children[0]):
            word = literal.value.encode()
            if word in seen: _repeated(literal.token, *seen[word], len(arms))
            seen[word] = (literal.token, len(arms))
            words.append((word, literal.token))
        arms.append((arm.token, words, arm.attrs["body"]))
        rest, rest_arm = arm.attrs["else"], arm.attrs.get("rest_arm")
    if not info["wildcard"]:
        if checker.index_sink is not None: checker.index_sink.missing_rest(n, body[1].token)
        checker.fail("E702", f"Non-exhaustive match on {checker.type_display(ty)}; add a wildcard arm _", n,
                     "No list of texts is complete: end the match with _ { ... }.")
    form = _Form(n, value, at)
    if ty == STRING:
        # Both kinds of text are compared as bytes; the view copies none.
        form.value = form.name("text")
        body[1:] = [form.bind(form.value, Node("call", n.token, None, [Node("name", n.token, "view"), Node("name", n.token, value)]))]
    else: del body[1:]
    lengths = Counter(len(word) for _, words, _ in arms for word, _ in words)
    # An arm of one word that always leaves can stand where its word is found.
    inline = [len(words) == 1 and diverges(arm) for _, words, arm in arms]
    if not all(inline) and len(seen) <= CHAIN_WORDS and max(lengths.values()) <= CHAIN_SAME_LENGTH:
        body += form.chain(arms, rest, rest_arm)
    else: body += form.search(arms, inline, rest, rest_arm)


def _repeated(here, first, first_arm, arm):
    """E701 for a text that an earlier literal matches already: in the same arm it is a repeat, in a later arm it never runs."""
    where = f"line {first.line}" if first.line != here.line else f"line {first.line}, column {first.col}"
    hint = f"It is the text {first.text} on {where}"
    # "\x61" and "a" are one text: say so, or the two look different.
    same = "" if first.text == here.text else " The two spellings are the same bytes."
    if first_arm == arm:
        raise Fault("E701", f"The text {here.text} is listed twice in one arm", here, f"{hint}; remove the repeat.{same}",
                    notes=((f"{first.text} is listed here first", first),))
    raise Fault("E701", f"The text {here.text} already has an arm", here,
                f"{hint}; remove one of them. The first arm is chosen for this text, so this one never runs for it.{same}",
                notes=((f"the arm that {first.text} chooses", first),))


def _literals(condition):
    """The string of each == in a chain of or, in source order."""
    found, pending = [], [condition]
    while pending:
        node = pending.pop()
        if node.value == "or": pending += reversed(node.children)
        else: found.append(node.children[1])
    return found


class _Form:
    def __init__(self, n, value, at): self.token, self.value, self.at = n.token, value, at

    def name(self, part): return f"@match_{part}_{self.token.start}"
    def read(self, name): return Node("name", self.at if name == self.value else self.token, name)
    def number(self, value): return Node("literal", self.token, value)
    def length(self): return Node("member", self.token, "len", [self.read(self.value)])

    def bind(self, name, value, mutable=False, ty=None):
        return Node("bind", self.token, name, [value], {"mutable": mutable, "type": ty})

    def compare(self, left, operator, number): return Node("binary", self.token, operator, [left, self.number(number)])

    def equal(self, word, token):
        return Node("binary", token, "==", [self.read(self.value), Node("literal", token, word.decode())])

    def choice(self, condition, yes, no=()):
        """An if that no source line wrote; coverage leaves it out."""
        return Node("if", self.token, None, [condition], {"body": yes, "else": list(no), "text_search": True})

    def found(self, condition, entry, no=()):
        """The if whose body belongs to one word: its arm, or the number of that."""
        found = self.choice(condition, entry[2], no)
        if entry[3] is not None: found.attrs["first_arm"] = entry[3]
        return found

    def scope(self, body, arm):
        found = Node("if", self.token, None, [Node("literal", self.token, True)], {"body": body, "else": [], "match_scope": True, "text_search": True})
        if arm is not None: found.attrs["first_arm"] = arm
        return found

    def chain(self, arms, rest, rest_arm):
        for token, words, body in reversed(arms):
            condition = None
            for word, at in words:
                test = self.compare(self.length(), "==", len(word))
                if word: test = Node("binary", at, "and", [test, self.equal(word, at)])
                condition = test if condition is None else Node("binary", at, "or", [condition, test])
            arm = Node("if", token, None, [condition], {"body": body, "else": rest, "literal_arm": True})
            if rest_arm is not None: arm.attrs["rest_arm"] = rest_arm; rest_arm = None
            rest = [arm]
        return rest

    def search(self, arms, inline, rest, rest_arm):
        # An arm that is not inline gets a number, in the order of the source; the wildcard comes last.
        numbered = [(body, (token.file, token.line)) for (token, _, body), here in zip(arms, inline) if not here]
        chosen, groups, number = self.name("arm"), {}, 0
        for (token, words, body), here in zip(arms, inline):
            for word, at in words:
                found = (body, (token.file, token.line)) if here else (
                    [Node("assign", self.token, "=", [self.read(chosen), self.number(number)])], None)
                groups.setdefault(len(word), []).append((word, at, *found))
            number += not here
        find = self.split(sorted(groups), self.length, lambda lengths: self.by_length(lengths, groups), LENGTHS)
        if not numbered:
            # Whatever comes after the search is the wildcard.
            return [*find, self.scope(rest, rest_arm)]
        self.chosen = chosen
        bodies = [*numbered, (rest, rest_arm)]
        return [self.bind(chosen, self.number(len(numbered)), True, Ty("u32")), *find, *self.dispatch(bodies, 0, len(bodies))]

    def dispatch(self, bodies, low, high):
        middle = (low + high) // 2
        sides = [bodies[at][0] if end - at == 1 else self.dispatch(bodies, at, end) for at, end in ((low, middle), (middle, high))]
        found = self.choice(self.compare(self.read(self.chosen), "<", middle), *sides)
        # The file and line of an arm whose body is a side of this if, for crank test --coverage.
        if middle - low == 1: found.attrs["first_arm"] = bodies[low][1]
        if high - middle == 1: found.attrs["rest_arm"] = bodies[middle][1]
        return [found]

    def split(self, keys, read, leaf, size=1):
        """A binary search over sorted numbers, down to size of them; leaf(keys) still has to test its keys."""
        if len(keys) <= size: return leaf(keys)
        middle = len(keys) // 2
        return [self.choice(self.compare(read(), "<", keys[middle]),
                            self.split(keys[:middle], read, leaf, size), self.split(keys[middle:], read, leaf, size))]

    def by_length(self, lengths, groups):
        found = ()
        for length in reversed(lengths):
            test = self.compare(self.length(), "==", length)
            found = [self.choice(test, self.words(length, groups[length], ()), found) if length else self.found(test, groups[0][0], found)]
        return found

    def words(self, length, group, tested):
        """Find one of group, words of the length that the value has. tested are the places already read."""
        if length > 1 and len(group) <= CHAIN_SAME_LENGTH:
            found = ()
            for entry in reversed(group): found = [self.found(self.equal(*entry[:2]), entry, found)]
            return found
        # The place where the fewest words agree tells most of them apart.
        place = min((place for place in range(length) if place not in tested),
                    key=lambda place: max(Counter(entry[0][place] for entry in group).values()))
        name = self.name("byte") + f"_{len(tested)}"
        held = {}
        for entry in group: held.setdefault(entry[0][place], []).append(entry)
        def leaf(bytes_):
            byte, = bytes_
            if length == 1: return [self.found(self.compare(self.read(name), "==", byte), held[byte][0])]
            return self.words(length, held[byte], (*tested, place))
        at = Node("index", self.token, None, [self.read(self.value), self.number(place)])
        return [self.bind(name, at), *self.split(sorted(held), lambda: self.read(name), leaf)]
