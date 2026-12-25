"""A model of applications/doc_site: the HTML of a page, and what is wrong with its links.

It shares nothing with the program. A line is a list of cells, one for each column; blocks are
a tree; whether a list is loose is read from line numbers at the end; marks of emphasis are
paired by the search of CommonMark's appendix without its shortcuts.
"""
import html
import posixpath
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import quote, unquote_to_bytes

PUNCTUATION = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
NAMES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": "\xa0", "copy": "©", "reg": "®", "deg": "°",
         "middot": "·", "times": "×", "ndash": "–", "mdash": "—", "hellip": "…", "trade": "™", "larr": "←", "rarr": "→",
         "le": "≤", "ge": "≥", "ne": "≠"}
ENTITY = r"&(?:#[xX][0-9a-fA-F]{1,6}|#[0-9]{1,7}|" + "|".join(NAMES) + ");"
ESCAPE = r"\\[" + re.escape(PUNCTUATION) + "]"
BACKSLASH = r"\\(?![" + re.escape(PUNCTUATION) + "])"  # one that is only itself
MARKER = re.compile(r"([-+*]|([0-9]{1,9})[.)])(?=[ \t]|$)")
DEEPEST = 100


def clean(raw):
    """The text of a file, and the place of its first broken byte."""
    raw = raw.removeprefix(b"\xef\xbb\xbf")
    # A character that no UTF-8 text decodes to stands for broken bytes until their place is known.
    text = raw.decode("utf-8", "surrogateescape")
    parts = [p.encode("utf-8", "surrogateescape").decode("utf-8", "replace").replace("\ufffd", "\udfff") if re.match("[\udc80-\udcff]", p) else p
             for p in re.split("([\udc80-\udcff]+)", text)]
    text = "".join(parts).replace("\0", "\udfff").replace("\r\n", "\n").replace("\r", "\n")
    at = text.find("\udfff")
    place = (text.count("\n", 0, at) + 1, at - (text.rfind("\n", 0, at) + 1) + 1) if at >= 0 else None
    return text.replace("\udfff", "\ufffd"), place


@dataclass
class Text:
    """Characters, and the (line, column) of each."""
    chars: str = ""
    places: list = field(default_factory=list)

    def add(self, other): return Text(self.chars + other.chars, self.places + other.places)
    def cut(self, start, end=None): return Text(self.chars[start:end], self.places[start:end])

    def strip(self, blanks=" \t"):
        start = len(self.chars) - len(self.chars.lstrip(blanks))
        return self.cut(start, max(start, len(self.chars.rstrip(blanks))))


@dataclass(eq=False)
class Block:
    kind: str
    first: int
    last: int = 0
    children: list = field(default_factory=list)
    text: Text = field(default_factory=Text)
    data: object = None
    width: int = 0


class Line:
    def __init__(self, chars, number):
        self.number, self.cells = number, []
        for at, char in enumerate(chars):
            wide = 4 - len(self.cells) % 4 if char == "\t" else 1
            self.cells += [(char, (number, at + 1), step) for step in range(wide)]

    def text(self, start):
        """The rest from a column on; what is left of a tab becomes blanks."""
        got = [(" " if char == "\t" and self.torn(start, at) else char, place)
               for at, (char, place, step) in enumerate(self.cells[start:], start) if step == 0 or self.torn(start, at)]
        return Text("".join(char for char, _ in got), [place for _, place in got])

    def torn(self, start, at): return self.cells[at][2] - (at - start) > 0

    def next(self, start):
        """The first column that is not blank."""
        while start < len(self.cells) and self.cells[start][0] in " \t": start += 1
        return start


def cells_of(row):
    """The cells of a row of a table."""
    row = row.strip()
    if row.chars.startswith("|"): row = row.cut(1)
    ends = [m.start() for m in re.finditer(ESCAPE + r"|\|", row.chars) if m[0] == "|"]
    starts = [0, *(end + 1 for end in ends)]
    found = [row.cut(start, end).strip() for start, end in zip(starts, [*ends, None])]
    if len(found) > 1 and not found[-1].chars: found.pop()
    for at, cell in enumerate(found):
        for m in reversed([m for m in re.finditer(ESCAPE, cell.chars) if m[0] == "\\|"]):
            cell = cell.cut(0, m.start()).add(cell.cut(m.start() + 1))
        found[at] = cell
    return found


def aligns_of(row):
    found = [re.fullmatch("(:?)-+(:?)", cell.chars) for cell in cells_of(row)]
    if "|" not in row.chars or None in found: return None
    return [{"": "", ":": ' align="left"', "x:": ' align="right"', ":x:": ' align="center"'}[m[1] + "x" * bool(m[2]) + m[2]] for m in found]


def blocks(text):
    page = Block("page", 0)
    path, leaf = [page], None
    lines = text.split("\n")
    if lines[-1] == "": lines.pop()

    def start(block, depth):
        nonlocal leaf
        del path[depth:]
        if path[-1].kind == "list" and block.kind != "item": path.pop()
        path[-1].children.append(block)
        leaf = None

    for number, chars in enumerate(lines, 1):
        line, at, depth = Line(chars, number), 0, 1
        end = len(line.cells)
        while depth < len(path):
            block, dark = path[depth], line.next(at)
            if block.kind == "quote":
                if dark == end or dark - at > 3 or line.cells[dark][0] != ">": break
                at, block.last = dark + 1, number
                if at < end and line.cells[at][0] in " \t": at += 1
            elif block.kind == "item":
                if dark == end:
                    if not block.children: break
                    at = end
                elif dark - at >= block.width: at += block.width
                else: break
            depth += 1
        whole = depth == len(path)
        if whole and leaf and leaf.kind == "fence":
            dark = line.next(at)
            size, mark, indent = leaf.data
            leaf.last = number
            if dark - at < 4 and re.fullmatch(re.escape(mark) + "{%d,}[ \t]*" % size, line.text(dark).chars): leaf = None
            else: leaf.text = leaf.text.add(line.text(min(dark, at + indent))).add(Text("\n", [None]))
            continue
        if whole and leaf and leaf.kind == "code" and (line.next(at) == end or line.next(at) - at > 3):
            leaf.text = leaf.text.add(line.text(min(end, at + 4))).add(Text("\n", [None]))
            if line.next(at) < end: leaf.last, leaf.data = number, len(leaf.text.chars)
            continue
        while True:
            dark = line.next(at)
            rest = line.text(dark)
            words, goes_on = rest.chars, whole and leaf and leaf.kind == "text"
            if dark == end:
                del path[depth:]
                leaf = None
            elif dark - at > 3 and not (leaf and leaf.kind == "text"):
                block = Block("code", number, number)
                start(block, depth)
                leaf = block
                leaf.text = line.text(at + 4).add(Text("\n", [None]))
                leaf.data = len(leaf.text.chars)
            elif dark - at > 3: leaf.text, leaf.last = leaf.text.add(Text("\n", [None])).add(rest), number
            elif words[0] == ">" and depth <= DEEPEST:
                start(Block("quote", number, number), depth)
                path.append(path[-1].children[-1])
                at = dark + 1
                if at < end and line.cells[at][0] in " \t": at += 1
                depth, whole = len(path), True
                continue
            elif m := re.match(r"(#{1,6})(?=[ \t]|$)", words):
                inner = re.sub(r"(^|[ \t])#+[ \t]*$", "", words[m.end():])
                start(Block("heading", number, number, text=rest.cut(m.end(), m.end() + len(inner)).strip(), data=len(m[1])), depth)
            elif m := re.match(r"(`{3,})([^`]*)$|(~{3,})(.*)$", words):
                block = Block("fence", number, number, data=(len(m[1] or m[3]), words[0], dark - at))
                block.width = (m[2] or m[4] or "").strip(" \t")
                start(block, depth)
                leaf = block
            elif goes_on and (m := re.fullmatch(r"(=+|-+)[ \t]*", words)):
                leaf.kind, leaf.data, leaf.last, leaf.text = "heading", 1 if words[0] == "=" else 2, number, leaf.text.strip()
                leaf = None
            elif goes_on and leaf.first == leaf.last and (aligns := aligns_of(rest)) and len(cells_of(leaf.text)) == len(aligns):
                leaf.kind, leaf.data, leaf.last, leaf.children = "table", aligns, number, [cells_of(leaf.text)]
            elif re.fullmatch(r"([-*_])[ \t]*(\1[ \t]*){2,}", words): start(Block("rule", number, number), depth)
            elif depth <= DEEPEST and (m := MARKER.match(words)) and not (goes_on and (not words[m.end():].strip(" \t") or m[2] and int(m[2]) != 1)):
                mark = m[1][-1]
                if not (path[depth - 1].kind == "list" and path[depth - 1].data[0] == mark):
                    start(Block("list", number, number, data=(mark, m[2])), depth)
                    path.append(path[-1].children[-1])
                    depth = len(path)
                item = Block("item", number, number)
                start(item, depth)
                path.append(item)
                after = dark + m.end()
                blanks = line.next(after) - after
                if line.next(after) == end or blanks > 4: blanks = 1
                item.width, at = dark - at + m.end() + blanks, min(end, after + blanks)
                depth, whole = len(path), True
                continue
            elif leaf and leaf.kind == "text": leaf.text, leaf.last = leaf.text.add(Text("\n", [None])).add(rest), number
            elif whole and leaf and leaf.kind == "table":
                leaf.children.append(cells_of(rest))
                leaf.last = number
            else:
                block = Block("text", number, number, text=rest)
                start(block, depth)
                leaf = block
            break
    return page


def last_line(block):
    inner = [last_line(child) for child in block.children] if block.kind in ("quote", "list", "item") else []
    return max([block.last, *inner])


def parted(block):
    """Whether blank lines stand between two children."""
    return any(after.first - last_line(before) > 1 for before, after in zip(block.children, block.children[1:]))


def plain(raw):
    """raw without backslashes and character references."""
    def one(m):
        if m[0][0] == "\\": return m[0][1]
        name = m[0][1:-1]
        if name[0] != "#": return NAMES[name]
        value = int(name[2:], 16) if name[1] in "xX" else int(name[1:])
        return "\ufffd" if value == 0 or value > 0x10ffff or 0xd800 <= value < 0xe000 else chr(value)
    return re.sub(ESCAPE + "|" + ENTITY, one, raw)


@dataclass(eq=False)
class Node:
    kind: str
    text: str = ""
    size: int = 0
    opens: bool = False
    closes: bool = False
    length: int = 0
    tried: bool = False
    link: tuple = ()
    place: tuple = ()


def side(char):
    if char == "" or char in "\t\n\f\r" or unicodedata.category(char) == "Zs": return "blank"
    return "symbol" if unicodedata.category(char)[0] in "PS" else "letter"


def bracketed(chars, at):
    """(destination, title or None, end) of what stands in "(...)" at a place."""
    m = re.compile(r"\([ \t\n]*").match(chars, at)
    if not m or m.end() == len(chars): return None
    at = m.end()
    if chars[at] == "<":
        m = re.compile(r"<((?:" + ESCAPE + "|" + BACKSLASH + r"|[^<>\n\\])*)>").match(chars, at)
        if not m: return None
        where, at = m[1], m.end()
    else:
        start, depth = at, 0
        while at < len(chars) and chars[at] > " " and chars[at] != "\x7f":
            if re.compile(ESCAPE).match(chars, at): at += 1
            elif chars[at] == "(": depth += 1
            elif chars[at] == ")":
                if not depth: break
                depth -= 1
            if depth > 32: return None
            at += 1
        if depth: return None
        where = chars[start:at]
    quoted = "|".join([rf'"((?:{ESCAPE}|{BACKSLASH}|[^"\\])*)"', rf"'((?:{ESCAPE}|{BACKSLASH}|[^'\\])*)'",
                       rf"\(((?:{ESCAPE}|{BACKSLASH}|[^()\\])*)\)"])
    m = re.compile(rf"(?:[ \t\n]+(?:{quoted}))?[ \t\n]*\)").match(chars, at)
    if not m: return None
    return where, next((title for title in m.groups() if title is not None), None), m.end()


def pair(nodes, start):
    """Turns runs of marks into emphasis, from nodes[start] on."""
    at = start
    while at < len(nodes):
        closer = nodes[at]
        if closer.kind != "run" or not closer.closes or closer.tried or not closer.size:
            at += 1
            continue
        for before in range(at - 1, start - 1, -1):
            opener = nodes[before]
            if opener.kind != "run" or not opener.opens or not opener.size or opener.text != closer.text: continue
            if (opener.closes or closer.opens) and (opener.length + closer.length) % 3 == 0 and (opener.length % 3 or closer.length % 3): continue
            break
        else:
            closer.tried = True
            continue
        for node in nodes[before + 1:at]:
            if node.kind == "run": node.opens = node.closes = False
        size = 2 if min(opener.size, closer.size) > 1 else 1
        opener.size -= size
        closer.size -= size
        tag = "strong" if size == 2 else "em"
        nodes.insert(at, Node("tag", f"</{tag}>"))
        nodes.insert(before + 1, Node("tag", f"<{tag}>"))
        at += 2
    for node in nodes[start:]:
        if node.kind == "run": node.opens = node.closes = False


def inlines(text):
    chars, nodes, brackets, at = text.chars, [], [], 0
    while at < len(chars):
        rest, char, place = chars[at:], chars[at], text.places[at]
        if m := re.match(r" *\n", rest):
            nodes.append(Node("line", "<br />" if m.end() > 2 else ""))
        elif rest.startswith("\\\n"):
            nodes.append(Node("line", "<br />"))
            m = re.match(r"\\\n", rest)
        elif m := re.match(ESCAPE + "|" + ENTITY, rest): nodes.append(Node("text", plain(m[0])))
        elif m := re.match(r"(`+)(?!`)(.*?[^`])\1(?!`)", rest, re.S):
            code = m[2].replace("\n", " ")
            if code[0] == code[-1] == " " and code.strip(" "): code = code[1:-1]
            nodes.append(Node("code", code))
        elif m := re.match(r"`+", rest): nodes.append(Node("text", m[0]))
        elif m := re.match(r"\*+|_+", rest):
            before, after = side(chars[at - 1:at] if at else ""), side(chars[at + m.end():at + m.end() + 1])
            left = after != "blank" and (after == "letter" or before != "letter")
            right = before != "blank" and (before == "letter" or after != "letter")
            opens, closes = left, right
            if char == "_": opens, closes = left and (not right or before == "symbol"), right and (not left or after == "symbol")
            nodes.append(Node("run", char, m.end(), opens, closes, m.end()))
        elif m := re.match(r"!?\[", rest):
            node = Node("text", m[0], place=place)
            nodes.append(node)
            brackets.append([node, True])
        elif char == "]" and brackets:
            m = re.match("]", rest)
            node, active = brackets.pop()
            link = active and bracketed(chars, at + 1)
            if not link: nodes.append(Node("text", "]"))
            else:
                pair(nodes, nodes.index(node))
                node.kind = "image" if node.text == "![" else "link"
                node.link = plain(link[0]), link[1] if link[1] is None else plain(link[1])
                nodes.append(Node("end " + node.kind))
                if node.kind == "link":
                    for other in brackets: other[1] = other[1] and other[0].text == "!["
                at = link[2]
                continue
        elif m := re.match(r"<([a-zA-Z][a-zA-Z0-9+.-]{1,31}:[^\x00-\x20\x7f<>]*)>", rest): nodes.append(Node("address", m[1], link=(m[1], None), place=place))
        elif m := re.match(r"<([a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)>", rest):
            nodes.append(Node("address", m[1], link=("mailto:" + m[1], None), place=place))
        else:
            m = re.match(r"(?s).", rest)
            nodes.append(Node("text", char))
        at += m.end()
    pair(nodes, 0)
    return nodes


def words_of(text):
    """The text of a heading without its marks."""
    out = ""
    for node in inlines(text):
        if node.kind in ("text", "code", "address"): out += node.text
        elif node.kind == "run": out += node.text * node.size
        elif node.kind == "line": out += " "
    return out


def names_of(headings):
    """The names of headings in links."""
    count, names = {}, []
    for words in headings:
        base = "".join("-" if c == " " else c for c in words.lower() if c in " -_" or side(c) == "letter") or "section"
        name = base
        while name in count:
            count[base] += 1
            name = f"{base}-{count[base]}"
        count[name] = 0
        names.append(name)
    return names


def headings_in(block):
    if block.kind == "heading": return [block]
    return [heading for child in block.children for heading in headings_in(child)] if block.kind in ("page", "quote", "list", "item") else []


def escape(text): return html.escape(text, quote=False).replace('"', "&quot;")


def as_url(address): return quote(address, safe="-_.+!*'(),%#@?=;:/&$~").replace("&", "&amp;")


class Site:
    """Pages are {name: bytes}; the other files are names."""

    def __init__(self, pages, others=(), outside="", folder="in"):
        self.others, self.outside, self.folder, self.faults = set(others), outside, folder, []
        self.trees, self.damage, self.names = {}, {}, {}
        for name, raw in pages.items():
            text, self.damage[name] = clean(raw)
            self.trees[name] = blocks(text)
            self.names[name] = names_of(words_of(heading.text) for heading in headings_in(self.trees[name]))

    def fault(self, name, place, message, detail=""):
        detail = re.sub("[\x00-\x1f\x7f]", "?", detail)
        self.faults.append(f"{self.folder}/{name}:{place[0]}:{place[1]}: {message}" + (f": {detail}" if detail else ""))

    def target(self, name, where, place):
        """What becomes of a destination; None when the link must not be there."""
        scheme = re.match(r"([a-zA-Z][a-zA-Z0-9+.-]*):", where)
        if scheme and scheme[1].lower() not in ("http", "https", "mailto"):
            self.fault(name, place, "link left out, its scheme is not allowed", where)
            return None
        if scheme or where.startswith("/"): return where
        way, rest = re.match(r"([^?#]*)(.*)", where, re.S).groups()
        anchor = unquote_to_bytes(where.partition("#")[2]).decode("utf-8", "surrogateescape")
        way = unquote_to_bytes(way).decode("utf-8", "surrogateescape")
        page, new = name, where
        if way:
            # The site is at /outer/around/site, so that ways out of it can be told apart.
            inner = posixpath.relpath(posixpath.join("/outer/around/site", posixpath.dirname(name), "./" + way), "/outer/around/site")
            quoted = lambda path: re.sub("[%#?:]", lambda m: f"%{ord(m[0]):02X}", path)
            if (inner + "/").startswith("../"):
                if inner.startswith("../..") and inner[5:6] in ("", "/"): self.fault(name, place, "no such file", where)
                elif self.outside: return self.outside + quoted("" if inner == ".." else inner[3:]) + rest
                return where
            if inner == ".": inner = ""
            if inner in self.trees: page, new = inner, quoted(way[:-3]) + ".html" + rest
            elif inner in self.others: return where
            else:
                fronts = [front for front in ("index.md", "README.md") if posixpath.join(inner, front) in self.trees]
                up = "../" * name.count("/")
                if not fronts:
                    if not inner: return up + "index.html"
                    self.fault(name, place, "no such file", where)
                    return where
                page = posixpath.join(inner, fronts[0])
                new = up + quoted(page[:-3]) + ".html" + rest
        if anchor and anchor not in self.names[page]: self.fault(name, place, "no such heading", where)
        return new

    def spans(self, name, text):
        out, deep, link, image = "", 0, False, None
        for node in inlines(text):
            if node.kind == "image":
                if not deep:
                    where, title = node.link
                    image = self.target(name, where, node.place)
                    after = "" if title is None else f' title="{escape(title)}"'
                    if image is not None: out += f'<img src="{as_url(image)}" alt="'
                deep += 1
            elif node.kind == "end image":
                deep -= 1
                if not deep and image is not None: out += f'"{after} />'
            elif node.kind == "line": out += ("" if deep else node.text) + "\n"
            elif node.kind == "run": out += node.text * node.size
            elif node.kind == "text" or deep and node.kind in ("code", "address"): out += escape(node.text)
            elif deep: pass
            elif node.kind == "tag": out += node.text
            elif node.kind == "code": out += f"<code>{escape(node.text)}</code>"
            elif node.kind == "link":
                where = self.target(name, node.link[0], node.place)
                link = where is not None
                if link: out += f'<a href="{as_url(where)}"' + ("" if node.link[1] is None else f' title="{escape(node.link[1])}"') + ">"
            elif node.kind == "end link":
                if link: out += "</a>"
                link = False
            else:
                where = None if link else self.target(name, node.link[0], node.place)
                out += escape(node.text) if where is None else f'<a href="{as_url(where)}">{escape(node.text)}</a>'
        return out

    def content(self, name):
        """The HTML of a page, whose faults are added to self.faults."""
        names = iter(self.names[name])
        return "".join(self.block(name, block, names) for block in self.trees[name].children)

    def block(self, name, block, names, tight=False):
        match block.kind:
            case "text": return self.spans(name, block.text.strip()) if tight else f"<p>{self.spans(name, block.text.strip())}</p>\n"
            case "heading": return f'<h{block.data} id="{escape(next(names))}">{self.spans(name, block.text)}</h{block.data}>\n'
            case "rule": return "<hr />\n"
            case "code": return f"<pre><code>{escape(block.text.chars[:block.data])}</code></pre>\n"
            case "fence":
                language = re.split("[ \t]", block.width)[0]
                kind = f' class="language-{escape(plain(language))}"' if language else ""
                return f"<pre><code{kind}>{escape(block.text.chars)}</code></pre>\n"
            case "quote": return "<blockquote>\n" + "".join(self.block(name, child, names) for child in block.children) + "</blockquote>\n"
            case "table": return self.table(name, block)
        loose = parted(block) or any(map(parted, block.children))
        out = "<ul>\n"
        if block.data[1]: out = "<ol>\n" if int(block.data[1]) == 1 else f'<ol start="{int(block.data[1])}">\n'
        for item in block.children:
            out += "<li>"
            for child in item.children:
                if out[-1] != "\n" and (child.kind != "text" or loose): out += "\n"
                out += self.block(name, child, names, tight=not loose)
            out += "</li>\n"
        return out + ("</ol>\n" if block.data[1] else "</ul>\n")

    def table(self, name, block):
        out = "<table>\n<thead>\n"
        for number, row in enumerate(block.children):
            if number == 1: out += "<tbody>\n"
            tag = "td" if number else "th"
            out += "<tr>\n" + "".join(f"<{tag}{align}>{self.spans(name, cell)}</{tag}>\n" for cell, align in zip(row, block.data))
            if len(row) < len(block.data): out += f'<td colspan="{len(block.data) - len(row)}"></td>\n'
            out += "</tr>\n" + ("" if number else "</thead>\n")
        return out + ("</tbody>\n" if len(block.children) > 1 else "") + "</table>\n"
