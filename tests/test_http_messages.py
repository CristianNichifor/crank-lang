"""Request heads, chunked bodies and added fields against a model written from RFC 9110 and RFC 9112."""
import ipaddress
import os
from pathlib import Path
import random
import re
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/http-messages.crk'
ROOMY = (2000, 1000, 64, 1000)

TOKEN = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
TEXT = rb'[\t\x20-\x7e\x80-\xff]*'
HOST = re.compile(rb"(\[([0-9A-Fa-f:.]+)\]|(?:[\w.~!$&'()*+,;=-]|%[0-9A-Fa-f]{2})+)(:[0-9]*)?", re.ASCII)
LINE = re.compile(rb'(' + TOKEN + rb') ([!-"$-~]+) HTTP/([0-9])\.([0-9])')
FIELD = re.compile(rb'(' + TOKEN + rb'):(' + TEXT + rb')')


class Refused(Exception):
    pass


STATUS = {'InvalidHead': 400, 'HeadLimit': 431, 'BodyLimit': 413, 'TargetLimit': 414, 'UnsupportedMethod': 501,
          'UnsupportedVersion': 505, 'UnsupportedCoding': 501, 'UnsupportedExpectation': 417}

# The model has one name for a failure; core:http_chunked and core:http_write have their own.
NAMES = {'B': {'InvalidHead': 'InvalidChunk', 'BodyLimit': 'DecodedBodyLimit', 'Truncated': 'BodyTruncated'},
         'W': {'InvalidHead': 'InvalidField'}}


def need(condition, why='InvalidHead'):
    if not condition:
        raise Refused(why)


def authority(text):
    """RFC 3986, 3.2.2 and 3.2.3, with a host that is not empty; IPvFuture is not known here."""
    found = HOST.fullmatch(text)
    if not found or not found[2]:
        return bool(found)
    try:
        ipaddress.IPv6Address(found[2].decode())
    except ValueError:
        return False
    return True


def request(head, limits=ROOMY):
    """What a server may know from one head: a dict, or Refused with the name of the error."""
    head_limit, target_limit, count_limit, body_limit = limits
    need(len(head) <= head_limit, 'HeadLimit')
    skip = 2 if head[:2] == b'\r\n' else 0
    first, separator, rest = head[skip:].partition(b'\r\n')
    line = LINE.fullmatch(first)
    need(separator and line)
    method, target, major, minor = line.groups()
    need(major == b'1', 'UnsupportedVersion')
    need(method != b'CONNECT', 'UnsupportedMethod')
    need(len(target) <= target_limit, 'TargetLimit')
    absolute = re.fullmatch(rb'(?i:https?)://([^/?]*)([^?]*)(?:\?(.*))?', target, re.DOTALL)
    path, _, query = target.partition(b'?')
    host = None
    if absolute:
        host, path = absolute[1], absolute[2] or b'/'
        need(authority(host))
    else:
        need(target[:1] == b'/' or target == b'*' and method == b'OPTIONS')
    # All lines up to the empty one, and nothing behind it.
    lines, hosts, lengths, codings, close, expects, refused = 0, [], [], [], False, False, False
    while True:
        line, separator, rest = rest.partition(b'\r\n')
        if separator and not line:
            need(not rest)
            break
        # What cannot be a field line is not counted.
        need(line and line[:1] != b'\r')
        need(lines < count_limit, 'HeadLimit')
        lines += 1
        field = FIELD.fullmatch(line)
        need(separator and field)
        name, value = field[1].lower(), field[2].strip(b' \t')
        if name == b'host':
            hosts.append(value)
            need(len(hosts) == 1 and authority(value))
        elif name == b'content-length':
            lengths.append(value)
            need(len(lengths) == 1 and b'\t' not in field[2] and re.fullmatch(rb'[0-9]+', value))
        elif name == b'transfer-encoding':
            need(minor != b'0' and not codings and b'\t' not in field[2])
            codings = [coding.strip(b' ').lower() for coding in value.split(b',')]
            need(all(re.fullmatch(TOKEN, coding) for coding in codings))
            need(codings[-1] == b'chunked' and codings.count(b'chunked') == 1)
        elif name == b'connection':
            options = [option.strip(b' \t').lower() for option in value.split(b',')]
            need(all(re.fullmatch(TOKEN, option) for option in options if option))
            close |= b'close' in options
        elif name == b'expect' and minor != b'0':
            expects |= value.lower() == b'100-continue'
            refused |= value.lower() != b'100-continue'
    need(hosts or minor == b'0')
    need(not (codings and lengths))
    need(len(codings) < 2, 'UnsupportedCoding')
    need(not lengths or int(lengths[0]) <= body_limit, 'BodyLimit')
    need(not refused, 'UnsupportedExpectation')
    length = int(lengths[0]) if lengths else None
    return dict(skip=skip, method=method, target=target, path=path, query=query, host=host if host is not None else (hosts or [b''])[0],
                close=close or minor == b'0', expects=expects and bool(codings or length), old=minor == b'0',
                chunked=bool(codings), length=length)


def plain(head, limits, chunked):
    found = request(head, (limits[0], limits[0], limits[0], 2 ** 64 - 1 if chunked else limits[3]))
    need(not found['skip'] and found['target'][:1] == b'/')
    need(not found['expects'], 'UnsupportedExpectation')
    if chunked:
        need(found['chunked'])
    else:
        need(not found['chunked'], 'UnsupportedCoding')
    return found


def chunked_body(data, chunk_limit, body_limit, extras):
    """(bytes used, payload) of one chunked body, byte by byte; extras is None when none may come."""
    at, payload, dropped = 0, b'', 0

    def take():
        nonlocal at
        need(at < len(data), 'Truncated')
        at += 1
        return data[at - 1:at]

    def drop():
        nonlocal dropped
        need(dropped < extras, 'ExtrasLimit')
        dropped += 1

    def line_feed():
        need(take() == b'\n')

    while True:
        digits = b''
        while (byte := take()) not in (b'\r', b';', b' ', b'\t'):
            need(len(digits) < 16 and byte in b'0123456789abcdefABCDEF')
            digits += byte
            need(int(digits, 16) <= chunk_limit, 'ChunkLimit')
            need(int(digits, 16) <= body_limit - len(payload), 'BodyLimit')
        need(digits)
        if byte != b'\r':
            need(extras is not None)
            drop()
            # White space only before the semicolon (RFC 9112, 7.1.1).
            while byte != b';':
                byte = take()
                need(byte in (b' ', b'\t', b';'))
                drop()
            while (byte := take()) != b'\r':
                need(re.fullmatch(TEXT, byte))
                drop()
        line_feed()
        size = int(digits, 16)
        if not size:
            break
        piece = data[at:at + size]
        at += len(piece)
        need(len(piece) == size, 'Truncated')
        payload += piece
        need(take() == b'\r')
        line_feed()
    while (byte := take()) != b'\r':
        need(extras is not None and re.fullmatch(TOKEN, byte))
        drop()
        while byte != b':':
            byte = take()
            need(byte == b':' or re.fullmatch(TOKEN, byte))
            drop()
        while (byte := take()) != b'\r':
            need(re.fullmatch(TEXT, byte))
            drop()
        line_feed()
    line_feed()
    return at, payload


def digest(data):
    total = 7
    for byte in data:
        total = (total * 31 + byte) % 1000000007
    return total


def yes(value):
    return 'true' if value else 'false'


class Case:
    def __init__(self, kind, data, a=2000, b=1000, c=64, d=1000):
        self.frame = kind.encode() + struct.pack('<5H', a, b, c, d, len(data)) + data
        self.kind, self.data, self.numbers = kind, data, (a, b, c, d)

    def expected(self):
        try:
            return self.answer()
        except Refused as why:
            name = NAMES.get(self.kind, {}).get(str(why), str(why))
            if self.kind == 'A':
                return f'Error.{name} {STATUS[name]}'
            return f'Error.{name} 0 0 0' if self.kind == 'B' else f'Error.{name}'

    def answer(self):
        data, (a, b, c, d) = self.data, self.numbers
        if self.kind == 'A':
            found = request(data, (a, b, c, d))
            start = found['skip'] + len(found['method']) + 1
            end = start + len(found['target'])
            text = [data[found['skip']:start - 1], data[start:end]]
            assert text == [found['method'], found['target']]
            framing = 'chunked' if found['chunked'] else 'none' if found['length'] is None else f"length {found['length']}"
            return found, (found['skip'], start - 1, start, end), framing
        if self.kind in 'PC':
            found = plain(data, (a, b, c, d), self.kind == 'C')
            ends = len(found['method']), len(found['method']) + 1 + len(found['target'])
            if self.kind == 'C':
                return f"{ends[0]} {ends[1]} {yes(found['close'])}"
            return f"{ends[0]} {ends[1]} {found['length'] or 0} {yes(found['length'] is not None)} {yes(found['close'])}"
        if self.kind == 'B':
            used, payload = chunked_body(data, a, d, b if c else None)
            return f'done {used} {len(payload)} {digest(payload)}'
        if self.kind == 'S':
            end = data.find(b'\r\n\r\n') + 4
            return str(end) if 3 < end <= a else '0'
        name, value = data[:b], data[b:]
        need(re.fullmatch(TOKEN, name) and re.fullmatch(TEXT, value) and value == value.strip(b' \t'))
        need(name.lower() not in (b'host', b'connection', b'content-length', b'transfer-encoding'))
        head = b'HTTP/1.1 200 OK\r\nContent-Length: 1\r\n' + name + b': ' + value + b'\r\n\r\n'
        need(len(head) <= a, 'NoRoom')
        return f'{len(head)} {digest(head)}'


START = b'GET / HTTP/1.1\r\n'
H = b'Host: x\r\n'
# (section, head, name of the error or None when it is accepted)
TABLE = [
    ('9112 2.2 an empty line first', b'\r\n' + START + H + b'\r\n', None),
    ('9112 2.2 two empty lines first', b'\r\n\r\n' + START + H + b'\r\n', 'InvalidHead'),
    ('9112 2.2 bare LF', b'GET / HTTP/1.1\nHost: x\n\n', 'InvalidHead'),
    ('9112 2.2 bare LF in a field', START + H + b'A: b\nContent-Length: 3\r\n\r\n', 'InvalidHead'),
    ('9112 2.2 bare CR', START + H + b'A: b\rC: d\r\n\r\n', 'InvalidHead'),
    ('9112 2.2 space before the first field', START + b' ' + H + b'\r\n', 'InvalidHead'),
    ('9110 2.5 HTTP/1.0 without Host', b'GET / HTTP/1.0\r\n\r\n', None),
    ('9110 2.5 a later minor version', b'GET / HTTP/1.2\r\n' + H + b'\r\n', None),
    ('9110 2.5 HTTP/2.0', b'GET / HTTP/2.0\r\n' + H + b'\r\n', 'UnsupportedVersion'),
    ('9113 3.4 the preface of HTTP/2', b'PRI * HTTP/2.0\r\n\r\n', 'UnsupportedVersion'),
    ('9112 2.3 small letters', b'GET / http/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9112 2.3 two digits', b'GET / HTTP/1.10\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9112 3 no version', b'GET /\r\n\r\n', 'InvalidHead'),
    ('9112 3 two spaces', b'GET  / HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9112 3 a space in the target', b'GET /a b HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9110 9.1 any token', b'M-SEARCH / HTTP/1.1\r\n' + H + b'\r\n', None),
    ('9110 9.1 no token', b'G(T / HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9110 9.3.6 CONNECT', b'CONNECT x:443 HTTP/1.1\r\n' + H + b'\r\n', 'UnsupportedMethod'),
    ('9112 3.2.2 absolute', b'GET http://here:80/items?a=b HTTP/1.1\r\n' + H + b'\r\n', None),
    ('9112 3.2.2 no path', b'GET HTTP://here HTTP/1.1\r\n' + H + b'\r\n', None),
    ('9112 3.2.2 no path but a query', b'GET https://here?a HTTP/1.1\r\n' + H + b'\r\n', None),
    ('9112 3.2.2 without Host', b'GET http://here/ HTTP/1.1\r\n\r\n', 'InvalidHead'),
    ('9110 4.2.1 no host', b'GET http:///a HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9110 4.2.4 user information', b'GET http://a@b/ HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9112 3.2.4 asterisk', b'OPTIONS * HTTP/1.1\r\n' + H + b'\r\n', None),
    ('9112 3.2.4 asterisk for GET', b'GET * HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9112 3.2 fragment', b'GET /a#b HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9112 3.2 no Host', START + b'\r\n', 'InvalidHead'),
    ('9112 3.2 two Hosts', START + H + H + b'\r\n', 'InvalidHead'),
    ('9112 3.2 a Host that is none', START + b'Host: a/b\r\n\r\n', 'InvalidHead'),
    ('9112 3.2 an empty Host', START + b'Host:\r\n\r\n', 'InvalidHead'),
    ('9110 7.2 IPv6 and a port', START + b'Host: [::1]:80\r\n\r\n', None),
    *(('3986 3.2.2 ' + text, START + b'Host: [' + text.encode() + b']\r\n\r\n', why) for why, texts in (
        (None, ('::', '1::', '1:2:3:4:5:6:7:8', '1:2:3:4:5:6:7::', 'FE80::a', '::1.2.3.4', '1:2:3:4:5:6:1.2.3.4', '1::ffff:0.0.0.255')),
        ('InvalidHead', ('', ':', '1', '1:2', ':::', '1::2::3', '12345::', '1:2:3:4:5:6:7', '1:2:3:4:5:6:7:8:9', '1:2:3:4:5:6:7:8::', '1:', ':1', '::g',
                     '1.2', '1.2.3.4', '::1.2.3', '::1.2.3.4.5', '::1.2.3.256', '::1.2.3.04', '::1.2.3.4:5', '::.1.2.3', '1:2:3:4:5:6:7:1.2.3.4',
                     'v1.a', 'fe80::1%25eth0', ' ::1', '[::1]', 'here'))) for text in texts),
    ('3986 3.2.2 no end', START + b'Host: [::1\r\n\r\n', 'InvalidHead'),
    ('3986 3.2.2 text behind', START + b'Host: [::1]a\r\n\r\n', 'InvalidHead'),
    ('9112 3.2.2 no address', b'GET http://[1.2]/ HTTP/1.1\r\n' + H + b'\r\n', 'InvalidHead'),
    ('9110 5.1 every token byte in a name', START + H + b"a!#$%&'*+-.^_`|~9: x\r\n\r\n", None),
    ('9110 5.5 tab and high bytes in a value', START + H + b'A: \xe9\tb \t\r\nB:\r\n\r\n', None),
    ('9110 5.5 NUL', START + H + b'A: \0\r\n\r\n', 'InvalidHead'),
    ('9110 5.5 DEL', START + H + b'A: \x7f\r\n\r\n', 'InvalidHead'),
    ('9112 5.1 space before the colon', START + H + b'Content-Length : 3\r\n\r\n', 'InvalidHead'),
    ('9112 5.1 no colon', START + H + b'A\r\n\r\n', 'InvalidHead'),
    ('9112 5.2 folded line', START + H + b'A: b\r\n c\r\n\r\n', 'InvalidHead'),
    ('9112 5.2 folded coding', START + H + b'Transfer-Encoding:\r\n chunked\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 chunked', START + H + b'Transfer-Encoding: Chunked\r\nTrailer: a\r\n\r\n', None),
    ('9112 6.1 unknown coding', START + H + b'Transfer-Encoding: gzip, chunked\r\n\r\n', 'UnsupportedCoding'),
    ('9112 6.1 length and coding', START + H + b'Content-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 length and unknown coding', START + H + b'Transfer-Encoding: x, chunked\r\nContent-Length: 3\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 coding in HTTP/1.0', b'GET / HTTP/1.0\r\nTransfer-Encoding: chunked\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 chunked twice', START + H + b'Transfer-Encoding: chunked, chunked\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 two coding fields', START + H + b'Transfer-Encoding: chunked\r\n' * 2 + b'\r\n', 'InvalidHead'),
    ('9112 6.3 chunked is not last', START + H + b'Transfer-Encoding: chunked, gzip\r\n\r\n', 'InvalidHead'),
    ('9112 6.3 no chunked', START + H + b'Transfer-Encoding: identity\r\n\r\n', 'InvalidHead'),
    ('9112 7 chunked with a parameter', START + H + b'Transfer-Encoding: chunked;a=b\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 a coding behind a tab', START + H + b'Transfer-Encoding:\tchunked\r\n\r\n', 'InvalidHead'),
    ('9112 6.1 an empty coding', START + H + b'Transfer-Encoding: , chunked\r\n\r\n', 'InvalidHead'),
    ('9112 6.3 the same length twice', START + H + b'Content-Length: 3\r\n' * 2 + b'\r\n', 'InvalidHead'),
    ('9112 6.3 a list of lengths', START + H + b'Content-Length: 3, 3\r\n\r\n', 'InvalidHead'),
    ('9110 8.6 a sign', START + H + b'Content-Length: +3\r\n\r\n', 'InvalidHead'),
    ('9110 8.6 no digits', START + H + b'Content-Length:\r\n\r\n', 'InvalidHead'),
    ('9110 8.6 too long', START + H + b'Content-Length: 99999999999999999999999\r\n\r\n', 'BodyLimit'),
    ('9110 8.6 too long and no number', START + H + b'Content-Length: 99999999999999999999999x\r\n\r\n', 'InvalidHead'),
    ('9110 7.6.1 options', START + H + b'Connection: keep-alive, , x\r\nConnection:\tfoo ,CLOSE\r\n\r\n', None),
    ('9110 7.6.1 no token', START + H + b'Connection: "close"\r\n\r\n', 'InvalidHead'),
    ('9110 7.8 an upgrade to ignore', START + H + b'Connection: Upgrade\r\nUpgrade: h2c\r\n\r\n', None),
    ('9110 10.1.1 100-continue', START + H + b'Expect: 100-Continue\r\nContent-Length: 3\r\n\r\n', None),
    ('9110 10.1.1 without a body', START + H + b'Expect: 100-continue\r\n\r\n', None),
    ('9110 10.1.1 another expectation', START + H + b'Expect: more\r\n\r\n', 'UnsupportedExpectation'),
    ('9110 10.1.1 in HTTP/1.0', b'GET / HTTP/1.0\r\nExpect: 100-continue\r\nContent-Length: 3\r\n\r\n', None),
    ('9112 6 bytes behind the head', START + H + b'\r\nG', 'InvalidHead'),
]
BODIES = [b'4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\nGET', b'4;a="b;c"\r\nWiki\r\n0;x\r\nX-Sum: 1\r\nEmpty:\r\n\r\n', b'0\r\n\r\n', b'00;\r\n\r\n',
          b'2\r\nab\r\n0\r\nA: \xff\tb\r\n\r\n', b'a\r\n0123456789\r\n0\r\n\r\n', b'1 \r\na\r\n0\r\n\r\n', b'1 \t;a\r\na\r\n0\t;\r\n\r\n',
          b'1 2\r\na\r\n0\r\n\r\n', b'1\t\r\na\r\n0\r\n\r\n', b' 1;\r\na\r\n0\r\n\r\n', b' ;\r\n\r\n', b'0x1\r\na\r\n0\r\n\r\n']
HEADS = [head for _, head, _ in TABLE]
PIECES = [b'\r\n', b'\r', b'\n', b' ', b'\t', b':', b',', b';', b'\0', b'\x7f', b'\xff', b'0', b'/', b'?', b'#', b'*', b'chunked', b'close', b'HTTP/1.0',
          b'Content-Length: 5\r\n', b'Transfer-Encoding: chunked\r\n', b'Host: y\r\n', b'Expect: 100-continue\r\n', b'http://h', b'1001', b'%41', b'[::1]']


def damaged(rng, data, pieces):
    for _ in range(rng.choice((1, 1, 2, 3))):
        at = rng.randrange(len(data) + 1)
        width = rng.choice((0, 0, 1, 2, 5))
        data = data[:at] + rng.choice((b'', rng.choice(pieces), bytes([rng.randrange(256)]))) + data[at + width:]
    return data[:1500]


def random_request(rng):
    fields = [b'Host: www.example.com:8080\r\n', b'Content-Length: %d\r\n' % rng.randrange(1200), b'Transfer-Encoding: chunked\r\n', b'Transfer-Encoding: br, chunked\r\n',
              b'Connection: keep-alive, x\r\n', b'connection: close\r\n', b'Expect: 100-continue\r\n', b'Expect: x\r\n', b'Accept: */*\r\n', b'X_1:\t\xe9 \r\n']
    line = b'%s %s HTTP/%s\r\n' % (rng.choice((b'GET', b'PUT', b'OPTIONS', b'get', b'CONNECT')),
                                   rng.choice((b'/', b'/a/b?c=d?e', b'*', b'http://h/a?b', b'https://[::1]:1', b'http://h%41?', b'/%zz"<>')),
                                   rng.choice((b'1.1', b'1.1', b'1.1', b'1.0', b'1.7', b'2.0')))
    chosen = [fields[0]] * rng.choice((1, 1, 1, 0)) + rng.sample(fields[1:], rng.randrange(4))
    rng.shuffle(chosen)
    return rng.choice((b'', b'', b'\r\n')) + line + b''.join(chosen) + b'\r\n'


def random_body(rng):
    body = b''
    for _ in range(rng.randrange(4)):
        data = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 20)))
        body += b'%x' % len(data) + rng.choice((b'', b'', b';a', b' \t;a', b';b="c d"')) + b'\r\n' + data + b'\r\n'
    return body + b'0\r\n' + rng.choice((b'', b'A: b\r\n', b'A:\r\nB: c\r\n')) + b'\r\n' + rng.choice((b'', b'GET'))


def random_cases(count, seed):
    rng = random.Random(seed)
    names = [b'Allow', b'X_1', b'Host', b'content-length', b'Connection', b'Transfer-Encoding', b'', b'a b', b'a:']
    values = [b'', b'GET, HEAD', b'a\tb', b' a', b'a ', b'a\r\nB: c', b'a\nb', b'\xe9', b'\0', b'a\r']
    for index in range(count):
        head = rng.choice(HEADS) if index % 3 == 0 else random_request(rng)
        if rng.random() < .6:
            head = damaged(rng, head, PIECES)
        limits = (len(head) + rng.choice((0, 0, 0, 5, -1)) if rng.random() < .2 else 2000, rng.choice((1000, 1000, 5)), rng.choice((64, 64, 3)), 1000)
        limits = (max(limits[0], 0), *limits[1:])
        yield Case('A', head, *limits)
        yield Case('PC'[index % 2], head, *limits)
        if index % 4 == 0:
            body = random_body(rng) if index % 8 else rng.choice(BODIES)
            if rng.random() < .7:
                body = damaged(rng, body, [b'\r\n', b'\r', b'\n', b';', b' ', b'\t', b'0', b'f', b':', b'11111111111111111'])
            yield Case('B', body, rng.choice((40, 40, 6)), rng.choice((99, 99, 4)), rng.choice((0, 1, 1)), rng.choice((60, 60, 12)))
            yield Case('S', head[:200], rng.choice((2000, len(head[:200]), 30)))
            name = rng.choice(names) if rng.random() < .7 else damaged(rng, b'X-Name', PIECES)[:40]
            value = rng.choice(values) if rng.random() < .7 else damaged(rng, b'some value', PIECES)[:80]
            yield Case('W', name + value, rng.choice((512, 60, 50)), len(name))


def random_address(rng):
    """An IPv6 address, or nearly one."""
    group = lambda: '%x' % rng.randrange(16 ** rng.randrange(1, 5))
    parts = [group() for _ in range(rng.choice((8, 8, 7, 9, rng.randrange(9))))]
    if rng.random() < .4:
        parts[-2:] = ['.'.join(str(rng.choice((0, 7, 10, 255, rng.randrange(300)))) for _ in range(rng.choice((4, 4, 4, 3, 5))))]
    if rng.random() < .6:
        at = rng.randrange(len(parts) + 1)
        parts[at:at + rng.randrange(4)] = ['']
        parts = ([''] if parts[0] == '' else []) + parts + ([''] if parts[-1] == '' else [])
    text = ':'.join(parts)
    if rng.random() < .3:
        at = rng.randrange(len(text) + 1)
        text = text[:at] + rng.choice(('', ':', '.', '0', 'F', 'g', '::')) + text[at + rng.randrange(2):]
    return text.encode()


def run(command, cases):
    return subprocess.run(command, input=b''.join(case.frame for case in cases), capture_output=True, timeout=600, cwd=ROOT)


class Messages(unittest.TestCase):
    def compare(self, command, cases):
        """Every answer is that of the model, and no input ends in a trap."""
        done = run(command, cases)
        self.assertEqual(done.returncode, 0, done.stderr.decode(errors='replace')[-2000:])
        lines = iter(done.stdout.decode().replace('\r\n', '\n').split('\n'))  # Windows ends a line with both
        accepted = 0
        for case in cases:
            note = (case.kind, case.data, case.numbers)
            want, line = case.expected(), next(lines)
            if isinstance(want, str):
                self.assertEqual(line, want, note)
                continue
            accepted += 1
            found, spans, framing = want
            numbers = [int(word) for word in line.split()]
            self.assertEqual(tuple(numbers[:4]), spans, note)
            more = next(lines).split()
            path, query, host = (case.data[a:b] for a, b in (numbers[4:6], map(int, more[:2]), map(int, more[2:4])))
            self.assertEqual((path, query, host), (found['path'], found['query'] or b'', found['host']), note)
            self.assertEqual(more[4:], [yes(found['close']), yes(found['expects']), yes(found['old'])], note)
            self.assertEqual(next(lines), framing, note)
        self.assertEqual([*lines], [''])
        return accepted

    def test_the_model_agrees_with_the_table(self):
        for section, head, why in TABLE:
            with self.subTest(section):
                try:
                    request(head)
                    self.assertIsNone(why)
                except Refused as refusal:
                    self.assertEqual(str(refusal), why)

    def test_each_backend(self):
        cases = [Case('A', head) for head in HEADS] + [Case('PC'[i % 2], head) for i, head in enumerate(HEADS)]
        cases += [Case('B', body, 40, 99, extras, 60) for body in BODIES for extras in (0, 1)]
        cases += [Case('S', head, 60) for head in HEADS[:6]] + [*random_cases(60, 1)]
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                self.compare([sys.executable, ROOT / 'crank', 'run', '--backend', backend, '--steps', '20000000', FIXTURE], cases)

    @unittest.skipIf(sys.platform == 'win32', 'needs the sanitizer runtime of a POSIX Clang')
    def test_random_requests_under_sanitizers(self):
        with tempfile.TemporaryDirectory() as folder:
            built = subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE, '-o', folder, '--target', 'native'], capture_output=True, text=True, cwd=ROOT)
            self.assertEqual(built.returncode, 0, built.stderr)
            cache, program = Path(folder) / '.native-cache', Path(folder) / 'checked'
            compiled = subprocess.run(['clang', '-std=c11', '-O1', '-g1', '-w', '-fsanitize=address,undefined', '-fno-sanitize-recover=all', '-I', cache,
                                       *sorted(cache.glob('*.c')), '-o', program, '-lm'], capture_output=True, text=True)
            if compiled.returncode:
                self.skipTest(f'no sanitizers: {compiled.stderr[:200]}')
            cases = [*random_cases(int(os.environ.get('CRANK_HTTP_CASES', 3000)), int(os.environ.get('CRANK_HTTP_SEED', 20261225)))]
            accepted = self.compare([program], cases)
            self.assertGreater(accepted, sum(case.kind == 'A' for case in cases) // 20)

    def test_addresses_in_brackets(self):
        """Against Python's ipaddress, in the Host field and in the target."""
        rng = random.Random(int(os.environ.get('CRANK_HTTP_SEED', 20261225)))
        cases = []
        for index in range(int(os.environ.get('CRANK_HTTP_CASES', 10000))):
            text = b'[' + random_address(rng) + b']' + rng.choice((b'', b':80'))
            cases.append(Case('A', b'GET http://%s/ HTTP/1.1\r\nHost: x\r\n\r\n' % text if index % 2 else START + b'Host: %s\r\n\r\n' % text))
        accepted = self.compare([sys.executable, ROOT / 'crank', 'run', '--backend', 'native', FIXTURE], cases)
        self.assertGreater(min(accepted, len(cases) - accepted), len(cases) // 5)

    def test_every_byte_of_the_grammar(self):
        """Each byte in a method, a target, a host, a name and a value; and every prefix of a request."""
        places = [b'G%sT / HTTP/1.1\r\nHost: x\r\n\r\n', b'GET /%sa HTTP/1.1\r\nHost: x\r\n\r\n', START + b'Host: a%sb\r\n\r\n',
                  START + H + b'A%sB: c\r\n\r\n', START + H + b'A: b%sc\r\n\r\n']
        cases = [Case('A', place.replace(b'%s', bytes([byte]))) for place in places for byte in range(256)]
        whole = b'\r\nPUT http://h:1/a?b HTTP/1.1\r\nHost: h:1\r\nExpect: 100-continue\r\nTransfer-Encoding: chunked\r\nConnection: a, close\r\n\r\n'
        cases += [Case('A', whole[:end]) for end in range(len(whole) + 1)] + [Case('S', whole + b'0\r\n', len(whole))]
        cases += [Case('W', bytes([byte]) + b'v', 512, 1) for byte in range(256)] + [Case('W', b'Na' + bytes([byte]) + b'v', 512, 1) for byte in range(256)]
        self.compare([sys.executable, ROOT / 'crank', 'run', '--backend', 'native', FIXTURE], cases)


if __name__ == '__main__':
    unittest.main()
