"""A model of applications/kv: the bytes of a store and what a batch answers."""
import io
import re
import struct
import zlib

MAGIC = b"crank-kv 1\n"
MAX_STORE = 64 << 20
MAX_VALUE = 1 << 20
BAD_KEY_BYTE = re.compile(rb"[\x00-\x20\x7f]")


def record(key, value=b"", deleted=False):
    """One record of the format, made without the program."""
    body = key + value
    head = struct.pack("<III", len(key) | (deleted << 31), len(value), zlib.crc32(body))
    return struct.pack("<I", zlib.crc32(head)) + head + body


def store(held):
    """A store with one record for each key, in the order of the dict."""
    return MAGIC + b"".join(record(key, value) for key, value in held.items())


def batch(held, script):
    """(status, stdout) of `kv FILE batch` for well-formed lines; held is changed as the store is."""
    said, missing = [], False
    lines = script.split(b"\n")
    # A line ends with the newline or with the input; after the last newline is none.
    if lines[-1] == b"": lines.pop()
    for line in lines:
        verb, _, rest = line.partition(b" ")
        if verb == b"set":
            key, _, value = rest.partition(b" ")
            held[key] = value
        elif rest not in held: missing = True
        elif verb == b"get": said.append(held[rest] + b"\n")
        else: del held[rest]
    return int(missing), b"".join(said)


def _read_fixture(image):
    """Replay a complete benchmark log. A broken fixture is a harness error."""
    if not image.startswith(MAGIC) or len(image) > MAX_STORE:
        raise ValueError("invalid KV fixture")
    held = {}
    at = len(MAGIC)
    while at < len(image):
        if len(image) - at < 16:
            raise ValueError(f"short KV header at {at}")
        header_crc, first, size, body_crc = struct.unpack_from("<IIII", image, at)
        length = first & 0x7fffffff
        start = at + 16
        end = start + length + size
        if (zlib.crc32(image[at + 4:start]) != header_crc or not 1 <= length <= 255 or
                size > MAX_VALUE or end > len(image) or zlib.crc32(image[start:end]) != body_crc):
            raise ValueError(f"invalid KV record at {at}")
        key = image[start:start + length]
        if first & 0x80000000:
            held.pop(key, None)
        else:
            held[key] = image[start + length:end]
        at = end
    return held


def effects(initial: bytes | None, script: bytes, verb: str) -> tuple[int, bytes, bytes | None]:
    """Expected status, stdout and exact store image for the KV benchmark cases.

    None means the path is absent. Batch creates a log even on empty input.
    Keep each completed mutation in order, including overwritten records and
    tombstones. A malformed command stops after the last completed line.
    """
    if verb not in ("list", "batch") or (verb == "list" and initial is None):
        return 2, b"", initial
    image = MAGIC if initial is None else initial
    held = _read_fixture(image)
    if verb == "list":
        return 0, b"".join(key + b"\n" for key in sorted(held)), image

    log = bytearray(image)
    output = bytearray()
    status = 0
    for line in io.BytesIO(script):
        command, sep, key = line.removesuffix(b"\n").partition(b" ")
        value = b""
        if command == b"set":
            key, sep, value = key.partition(b" ")
        if (command not in (b"set", b"get", b"delete") or not sep or len(value) > MAX_VALUE or
                not 1 <= len(key) <= 255 or BAD_KEY_BYTE.search(key)):
            status = 2
            break
        try:
            key.decode("utf-8")
        except UnicodeDecodeError:
            status = 2
            break
        if command != b"set" and key not in held:
            status = 1
            continue
        if command == b"get":
            output.extend(held[key])
            output.append(10)
            continue
        deleted = command == b"delete"
        addition = record(key, value, deleted)
        if len(log) + len(addition) > MAX_STORE:
            status = 2
            break
        log.extend(addition)
        if deleted:
            del held[key]
        else:
            held[key] = value
    return status, bytes(output), bytes(log)
