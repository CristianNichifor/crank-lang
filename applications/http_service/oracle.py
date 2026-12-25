"""A model of applications/http_service that shares nothing with it: from the bytes of a client to the answers."""
import ipaddress
import json
import re

HEAD, BODY, EXTRAS, NAME, ITEMS = 8192, 65536, 4096, 64, 500
REASONS = {200: "OK", 201: "Created", 204: "No Content", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
           408: "Request Timeout", 411: "Length Required", 413: "Content Too Large", 417: "Expectation Failed",
           421: "Misdirected Request", 431: "Request Header Fields Too Large",
           501: "Not Implemented", 503: "Service Unavailable", 505: "HTTP Version Not Supported", 507: "Insufficient Storage"}
TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
START = re.compile(rb"(%s) ([!-~]+) HTTP/([0-9])\.([0-9])" % TOKEN)
FIELD = re.compile(rb"(%s):([\t -~\x80-\xff]*)" % TOKEN)
# reg-name or an address in brackets, then a port (RFC 3986, 3.2; RFC 9110, 4.2.1 wants a host that is not empty).
AUTHORITY = re.compile(rb"((?:[A-Za-z0-9._~!$&'()*+,;=-]|%[0-9A-Fa-f]{2})+|\[([0-9A-Fa-f:.]+)\])(:[0-9]*)?")
SPACE = b" \t\r\n"


class Refused(Exception):
    def __init__(self, status): self.status = status


class Cut(Exception):
    """The bytes end before the request does."""


def said(error): return json.dumps({"error": error}, separators=(",", ":")).encode()


def answer(status, body=b"", *, close=False, head_only=False, allow=None):
    lines = [f"HTTP/1.1 {status} {REASONS[status]}"]
    if status != 204: lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
    if allow: lines.append(f"Allow: {allow}")
    if close: lines.append("Connection: close")
    return "\r\n".join([*lines, "", ""]).encode() + (b"" if head_only else body)


REFUSED = {400: "malformed request", 408: "too slow", 413: "body too large", 417: "unknown expectation", 421: "no secured connection",
           431: "head too large", 501: "not supported", 503: "too busy", 505: "not HTTP/1"}


def refusal(status): return answer(status, said(REFUSED[status]), close=True)


def is_authority(text):
    found = AUTHORITY.fullmatch(text)
    if not found or not found[2]: return bool(found)
    try: ipaddress.IPv6Address(found[2].decode())
    except ValueError: return False
    return True


def path_of(method, target):
    """The path of a target in one of the forms of RFC 9112, 3.2."""
    if target == b"*" and method == b"OPTIONS": return target
    if target.startswith(b"/"): return target.split(b"?")[0]
    whole = re.fullmatch(rb"(?i:http(s?))://([^/?]*)([^?]*)(\?.*)?", target)
    if not whole or not is_authority(whole[2]): raise Refused(400)
    return whole[3] or b"/"


def options(value): return [part.strip(b" \t") for part in value.split(b",")]


def fields_of(head):
    """Method, path and what the fields say. RFC 9112, where it leaves a choice the one that docs/reference/http.md names."""
    if head.startswith(b"\r\n"): head = head[2:]
    first, *lines = head[:-4].split(b"\r\n")
    start = START.fullmatch(first)
    if not start or b"#" in start[2]: raise Refused(400)
    method, target, major, minor = start.groups()
    if major != b"1": raise Refused(505)
    if method == b"CONNECT": raise Refused(501)
    path, old = path_of(method, target), minor == b"0"
    seen, close, length, codings, expects = [], old, None, [], []
    for line in lines:
        field = FIELD.fullmatch(line)
        if not field: raise Refused(400)
        name, value = field[1].lower(), field[2].strip(b" \t")
        seen.append(name)
        if name == b"host" and not is_authority(value): raise Refused(400)
        if name == b"connection":
            named = [option.lower() for option in options(value) if option]
            if not all(re.fullmatch(TOKEN, option) for option in named): raise Refused(400)
            close |= b"close" in named
        # Other servers read a tab here in another way, so it is refused.
        if name in (b"transfer-encoding", b"content-length") and b"\t" in field[2]: raise Refused(400)
        if name == b"transfer-encoding":
            codings = [coding.lower() for coding in options(value)]
            if old or not all(re.fullmatch(TOKEN, coding) for coding in codings): raise Refused(400)
            if codings[-1] != b"chunked" or codings.count(b"chunked") > 1: raise Refused(400)
        if name == b"content-length":
            if not re.fullmatch(rb"[0-9]+", value): raise Refused(400)
            length = int(value)
        if name == b"expect" and not old: expects.append(value.lower())
    if any(seen.count(name) > 1 for name in (b"host", b"content-length", b"transfer-encoding")): raise Refused(400)
    if b"host" not in seen and not old or codings and length is not None: raise Refused(400)
    if len(codings) > 1: raise Refused(501)
    if (length or 0) > BODY: raise Refused(413)
    if set(expects) - {b"100-continue"}: raise Refused(417)
    # RFC 9110, 7.4: the connection is not secured.
    if target[:6].lower() == b"https:": raise Refused(421)
    return method.decode(), path.decode(), close, length, bool(codings)


def line_of(data, allowed):
    """A line and what follows it. Its first wrong byte refuses the request, also before the line is whole."""
    end = re.match(allowed, data).end()
    if data[end:end + 2] == b"\r\n": return data[:end], data[end + 2:]
    if data[end:] in (b"", b"\r"): raise Cut
    raise Refused(400)


def unchunk(data):
    body, extras = b"", EXTRAS

    def dropped(count):
        nonlocal extras
        extras -= count
        if extras < 0: raise Refused(413)
    while True:
        digits = re.match(rb"[0-9A-Fa-f]*", data)[0]
        if int(digits[:16] or b"0", 16) > BODY - len(body): raise Refused(413)
        if len(digits) > 16 or not digits and data: raise Refused(400)
        # Extensions are ignored and trailers dropped (RFC 9112, 7.1.1 and 7.1.2).
        text = re.match(rb"[\t ]*(;[\t -~\x80-\xff]*)?", data[len(digits):])[0]
        dropped(len(text))
        if not data[len(digits):].strip(b" \t"): raise Cut
        _, data = line_of(data, rb"[0-9A-Fa-f]*([\t ]*;[\t -~\x80-\xff]*)?")
        count = int(digits, 16)
        if not count: break
        body += data[:count]
        if len(data) < count: raise Cut
        _, data = line_of(data[count:], b"")
    while True:
        name = re.match(rb"(%s)?" % TOKEN, data)[0]
        if name:
            field = re.match(rb"(%s)(:[\t -~\x80-\xff]*)?" % TOKEN, data)
            dropped(len(field[0]))
            if not field[2]:
                if field[0] == data: raise Cut
                raise Refused(400)
            _, data = line_of(data, rb"%s:[\t -~\x80-\xff]*" % TOKEN)
        else: return body, line_of(data, b"")[1]


class Service:
    def __init__(self): self.items = {}

    def talk(self, data):
        """All answers to a client that writes data and closes its side, and whether the service closed first."""
        out = b""
        while data:
            try:
                end = data.find(b"\r\n\r\n") + 4
                if not 4 <= end <= HEAD:
                    if len(data) > HEAD - (end < 4) : raise Refused(431)
                    raise Cut
                method, path, close, length, chunked = fields_of(data[:end])
                data = data[end:]
                if chunked: body, data = unchunk(data)
                else:
                    if len(data) < (length or 0): raise Cut
                    body, data = data[:length or 0], data[length or 0:]
            except Refused as why: return out + refusal(why.status), True
            except Cut: return out + refusal(400), False
            text, ends = self.ask(method, path, body, close, chunked or length is not None)
            out += text
            if ends: return out, True
        return out, False

    def ask(self, method, target, body=b"", close=False, framed=True):
        """The answer to one request, and whether the connection ends with it."""
        path = target.split("?")[0]
        reads, head_only = method in ("GET", "HEAD"), method == "HEAD"
        name = path[7:] if path.startswith("/items/") else None

        def give(status, body=b"", **more): return answer(status, body, close=close, head_only=head_only, **more), close

        if path in ("/health", "/items"):
            if not reads: return give(405, said("method not allowed"), allow="GET, HEAD")
            return give(200, b'{"status":"ok"}' if path == "/health" else json.dumps(sorted(self.items), separators=(",", ":")).encode())
        if name is None: return give(404, said("no such place"))
        if not re.fullmatch(r"[A-Za-z0-9._~-]{1,%d}" % NAME, name): return give(400, said("bad name"))
        if reads or method == "DELETE":
            if name not in self.items: return give(404, said("no such item"))
            if reads: return give(200, self.items[name])
            del self.items[name]
            return give(204)
        if method != "PUT": return give(405, said("method not allowed"), allow="GET, HEAD, PUT, DELETE")
        if not framed: return answer(411, said("a length is needed"), close=True), True
        if not is_json(body): return give(400, said("the body is not JSON"))
        if name not in self.items and len(self.items) >= ITEMS: return give(507, said("too many items"))
        new = name not in self.items
        self.items[name] = body.strip(SPACE)
        return give(201, b'{"status":"created"}') if new else give(204)


def is_json(body):
    def refuse(_): raise ValueError
    try: json.loads(body.decode("utf-8"), parse_constant=refuse)
    except (ValueError, RecursionError): return False
    # core:json has at most 64 lists and objects in one another.
    return body[:3] != b"\xef\xbb\xbf"
