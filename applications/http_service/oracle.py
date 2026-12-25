"""A model of applications/http_service that shares nothing with it: from the bytes of a client to the answers."""
import json
import re

HEAD, BODY, NAME, ITEMS = 8192, 65536, 64, 500
REASONS = {200: "OK", 201: "Created", 204: "No Content", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
           408: "Request Timeout", 411: "Length Required", 413: "Content Too Large", 431: "Request Header Fields Too Large",
           507: "Insufficient Storage"}
START = re.compile(rb"([A-Z]+) (/[!\"$-~]*) HTTP/1\.1")
FIELD = re.compile(rb"([A-Za-z0-9-]+):([ -~]*)")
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


REFUSED = {400: "malformed request", 408: "too slow", 413: "body too large", 431: "head too large"}


def refusal(status): return answer(status, said(REFUSED[status]), close=True)


def fields_of(head):
    """Method, target, and what the fields say; RFC 9112 as far as core:http goes."""
    if head.startswith(b"\r\n"): head = head[2:]
    first, *lines = head[:-4].split(b"\r\n")
    start = START.fullmatch(first)
    if not start: raise Refused(400)
    seen, close, length, chunked, over = [], False, None, False, False
    for line in lines:
        field = FIELD.fullmatch(line)
        if not field: raise Refused(400)
        name, value = field[1].lower(), field[2].strip(b" ")
        seen.append(name)
        if name in (b"expect", b"upgrade"): raise Refused(400)
        if name == b"host" and not value: raise Refused(400)
        if name == b"connection":
            if value.lower() not in (b"close", b"keep-alive"): raise Refused(400)
            close |= value.lower() == b"close"
        if name == b"transfer-encoding":
            if value.lower() != b"chunked": raise Refused(400)
            chunked = True
        if name == b"content-length":
            if not re.fullmatch(rb"[0-9]+", value): raise Refused(400)
            length = int(value)
            over |= length > BODY
    if any(seen.count(name) > 1 for name in (b"host", b"content-length", b"transfer-encoding")): raise Refused(400)
    if b"host" not in seen or chunked and (length is not None or b"trailer" in seen): raise Refused(400)
    if over: raise Refused(413)
    return start[1].decode(), start[2].decode(), close, length, chunked


def unchunk(data):
    body = b""
    while True:
        size = re.match(rb"([0-9A-Fa-f]{1,16})\r\n", data)
        if not size:
            digits = re.match(rb"[0-9A-Fa-f]*", data)[0]
            if len(digits) > 16 or int(digits[:16] or b"0", 16) > BODY - len(body) or data[len(digits):] not in (b"", b"\r") or data == b"\r":
                raise Refused(413 if digits and int(digits[:16], 16) > BODY - len(body) else 400)
            raise Cut
        count = int(size[1], 16)
        if count > BODY - len(body): raise Refused(413)
        data = data[size.end():]
        if not count:
            if data[:2] == b"\r\n": return body, data[2:]
            if data in (b"", b"\r"): raise Cut
            raise Refused(400)
        body += data[:count]
        data = data[count:]
        if data[:2] != b"\r\n":
            if data in (b"", b"\r"): raise Cut
            raise Refused(400)
        data = data[2:]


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
                method, target, close, length, chunked = fields_of(data[:end])
                data = data[end:]
                if chunked: body, data = unchunk(data)
                else:
                    if len(data) < (length or 0): raise Cut
                    body, data = data[:length or 0], data[length or 0:]
            except Refused as why: return out + refusal(why.status), True
            except Cut: return out + refusal(400), False
            text, ends = self.ask(method, target, body, close, chunked or length is not None)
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
