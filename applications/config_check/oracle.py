"""Reference model of the config checker, written from README.md and not from the Crank source."""

MAX_DEPTH = 16
MAX_PROBLEMS = 100
KEY_BYTES = 256
RAW_KEY_BYTES = 40
INPUT_LIMIT = 4 * 1024 * 1024
BLANKS = b' \t\r\n'

# kind, low, high, required, nested schema
SCHEMAS = {
    'root': [('name', 'text', 1, 64, True), ('port', 'whole', 1, 65535, True), ('workers', 'whole', 1, 256, False),
             ('debug', 'flag', 0, 0, False), ('tags', 'names', 0, 8, False), ('limits', 'limits', 0, 0, True)],
    'limits': [('memory', 'whole', 1, 1048576, True), ('timeout', 'whole', 0, 3600, False)],
    'any': [],
}
DOCUMENT = ('document', 'root', 0, 0, True)
TAG = ('tag', 'text', 1, 32, True)
KIND_TEXT = {'text': 'a string', 'whole': 'an integer', 'flag': 'true or false', 'names': 'a list of strings',
             'root': 'an object', 'limits': 'an object'}


class Stop(Exception):
    def __init__(self, at, why):
        super().__init__(why)
        self.at, self.why = at, why


class Done(Exception):
    pass


def width_at(data, pos):
    """Length of the UTF-8 sequence at pos, or 0."""
    lead = data[pos]
    if not 0xC2 <= lead <= 0xF4:
        return 0
    width = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    try:
        data[pos:pos + width].decode('utf-8')
    except UnicodeDecodeError:
        return 0
    return width if pos + width <= len(data) else 0


class Checker:
    def __init__(self, data):
        self.data, self.pos, self.found = data, 0, []

    def where(self, at):
        start = self.data.rfind(b'\n', 0, at) + 1
        column = 1 + sum(1 for b in self.data[start:at] if b & 0xC0 != 0x80)
        return self.data.count(b'\n', 0, at) + 1, column

    def report(self, at, message):
        line, column = self.where(at)
        if len(self.found) == MAX_PROBLEMS:
            self.found.append((line, column, b'too many problems, giving up'))
            raise Done
        self.found.append((line, column, message if isinstance(message, bytes) else message.encode()))

    def space(self):
        while self.pos < len(self.data) and self.data[self.pos] in BLANKS:
            self.pos += 1

    def peek(self):
        if self.pos >= len(self.data):
            raise Stop(len(self.data), 'unexpected end of input')
        return self.data[self.pos]

    def string(self):
        """At the quote: (decoded bytes, characters)."""
        data, pos = self.data, self.pos + 1
        out, chars = bytearray(), 0
        while True:
            if pos >= len(data):
                raise Stop(pos, 'unexpected end of input')
            b = data[pos]
            if b == 0x22:
                break
            if b < 0x20:
                raise Stop(pos, 'control character in string')
            if b == 0x5C:
                code, pos = self.escape(pos)
                out += chr(code).encode('utf-8', 'surrogatepass')
                chars += 1
            elif b < 0x80:
                out.append(b)
                chars += 1
                pos += 1
            else:
                width = width_at(data, pos)
                if not width:
                    raise Stop(pos, 'invalid UTF-8')
                out += data[pos:pos + width]
                chars += 1
                pos += width
        self.pos = pos + 1
        return bytes(out), chars

    def hex4(self, at, start):
        code = 0
        for p in range(start, start + 4):
            if p >= len(self.data):
                raise Stop(len(self.data), 'unexpected end of input')
            digit = chr(self.data[p])
            if digit not in '0123456789abcdefABCDEF':
                raise Stop(at, 'invalid \\u escape')
            code = code * 16 + int(digit, 16)
        return code

    def escape(self, at):
        data = self.data
        if at + 1 >= len(data):
            raise Stop(len(data), 'unexpected end of input')
        simple = {0x22: 0x22, 0x5C: 0x5C, 0x2F: 0x2F, 0x62: 8, 0x66: 12, 0x6E: 10, 0x72: 13, 0x74: 9}
        letter = data[at + 1]
        if letter in simple:
            return simple[letter], at + 2
        if letter != 0x75:
            raise Stop(at, 'invalid escape')
        high = self.hex4(at, at + 2)
        if 0xDC00 <= high <= 0xDFFF:
            raise Stop(at, 'unpaired surrogate escape')
        if not 0xD800 <= high <= 0xDBFF:
            return high, at + 6
        nxt = at + 6
        if not (nxt + 1 < len(data) and data[nxt] == 0x5C and data[nxt + 1] == 0x75):
            raise Stop(at, 'unpaired surrogate escape')
        low = self.hex4(nxt, nxt + 2)
        if not 0xDC00 <= low <= 0xDFFF:
            raise Stop(at, 'unpaired surrogate escape')
        return 0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00), nxt + 6

    def digits(self, pos):
        data = self.data
        if pos >= len(data):
            raise Stop(pos, 'unexpected end of input')
        if not 0x30 <= data[pos] <= 0x39:
            raise Stop(pos, 'invalid number')
        while pos < len(data) and 0x30 <= data[pos] <= 0x39:
            pos += 1
        return pos

    def number(self):
        """The integer, or None for a number with a fraction or an exponent."""
        data, pos = self.data, self.pos
        negative = data[pos] == 0x2D
        pos += negative
        if pos >= len(data):
            raise Stop(pos, 'unexpected end of input')
        start = pos
        if data[pos] == 0x30:
            pos += 1
        elif 0x31 <= data[pos] <= 0x39:
            pos = self.digits(pos)
        else:
            raise Stop(pos, 'invalid number')
        digits = data[start:pos]
        whole = int(digits) if len(digits) < 30 else 10 ** 30
        exact = True
        if pos < len(data) and data[pos] == 0x2E:
            exact = False
            pos = self.digits(pos + 1)
        if pos < len(data) and data[pos] in b'eE':
            exact = False
            pos += 1
            if pos < len(data) and data[pos] in b'+-':
                pos += 1
            pos = self.digits(pos)
        self.pos = pos
        return (-whole if negative else whole) if exact else None

    def word(self, word):
        for i, letter in enumerate(word):
            p = self.pos + i
            if p >= len(self.data):
                raise Stop(len(self.data), 'unexpected end of input')
            if self.data[p] != letter:
                raise Stop(p, 'unexpected character')
        self.pos += len(word)

    def wrong(self, at, field):
        self.report(at, f'{field[0]} must be {KIND_TEXT[field[1]]}')

    def value(self, spec, depth):
        self.space()
        at = self.pos
        byte = self.peek()
        if byte == 0x7B:
            shape = 'any'
            if spec and spec[1] in ('root', 'limits'):
                shape = spec[1]
            elif spec:
                self.wrong(at, spec)
            self.object(shape, depth + 1)
        elif byte == 0x5B:
            self.array(spec, depth + 1)
        elif byte == 0x22:
            _, chars = self.string()
            if spec and spec[1] == 'text':
                if not spec[2] <= chars <= spec[3]:
                    self.report(at, f'{spec[0]} must have {spec[2]} to {spec[3]} characters')
            elif spec:
                self.wrong(at, spec)
        elif byte == 0x2D or 0x30 <= byte <= 0x39:
            number = self.number()
            if spec and spec[1] == 'whole' and number is not None:
                if not spec[2] <= number <= spec[3]:
                    self.report(at, f'{spec[0]} must be between {spec[2]} and {spec[3]}')
            elif spec:
                self.wrong(at, spec)
        elif byte in b'tf':
            self.word(b'true' if byte == 0x74 else b'false')
            if spec and spec[1] != 'flag':
                self.wrong(at, spec)
        elif byte == 0x6E:
            self.word(b'null')
            if spec:
                self.wrong(at, spec)
        else:
            raise Stop(at, 'unexpected character')

    def enter(self, at, depth):
        if depth > MAX_DEPTH:
            raise Stop(at, 'nesting is deeper than 16 levels')

    def array(self, spec, depth):
        self.enter(self.pos, depth)
        item, limit = None, 0
        if spec and spec[1] == 'names':
            item, limit = TAG, spec[3]
        elif spec:
            self.wrong(self.pos, spec)
        self.pos += 1
        self.space()
        if self.peek() == 0x5D:
            self.pos += 1
            return
        count = 0
        while True:
            self.space()
            if limit and count == limit:
                self.report(self.pos, f'{spec[0]} may have at most {limit} items')
            self.value(item, depth)
            count += 1
            self.space()
            byte = self.peek()
            self.pos += 1
            if byte == 0x5D:
                return
            if byte != 0x2C:
                raise Stop(self.pos - 1, "expected ',' or ']'")

    def object(self, shape, depth):
        self.enter(self.pos, depth)
        fields = SCHEMAS[shape]
        self.pos += 1
        self.space()
        seen, present = set(), set()
        more = self.peek() != 0x7D
        while more:
            self.space()
            start = self.pos
            if self.peek() != 0x22:
                raise Stop(start, 'expected a string key')
            key, _ = self.string()
            end = self.pos
            spec = None
            if len(key) > KEY_BYTES:
                self.report(start, 'key is longer than 256 bytes')
            else:
                raw = self.data[start:end]
                shown = b' ' + raw if len(raw) <= RAW_KEY_BYTES and raw.isascii() else b''
                if key in seen:
                    self.report(start, b'duplicate field' + shown)
                else:
                    seen.add(key)
                    spec = next((f for f in fields if f[0].encode() == key), None)
                    if spec:
                        present.add(spec[0])
                    else:
                        self.report(start, b'unknown field' + shown)
            self.space()
            if self.peek() != 0x3A:
                raise Stop(self.pos, "expected ':' after the key")
            self.pos += 1
            self.value(spec, depth)
            self.space()
            byte = self.peek()
            if byte == 0x2C:
                self.pos += 1
            elif byte == 0x7D:
                more = False
            else:
                raise Stop(self.pos, "expected ',' or '}'")
        for field in fields:
            if field[4] and field[0] not in present:
                self.report(self.pos, f'missing required field "{field[0]}"')
        self.pos += 1

    def run(self):
        try:
            self.value(DOCUMENT, 0)
            self.space()
            if self.pos < len(self.data):
                raise Stop(self.pos, 'unexpected content after the document')
        except Stop as stop:
            line, column = self.where(stop.at)
            self.found.append((line, column, stop.why.encode()))
        except Done:
            pass


def check(data):
    """(status, stdout): one line per problem, status 1 when there are any."""
    if len(data) > INPUT_LIMIT:
        return 2, b''
    checker = Checker(data)
    checker.run()
    out = b''.join(b'%d:%d: %s\n' % problem for problem in checker.found)
    return (1 if checker.found else 0), out
