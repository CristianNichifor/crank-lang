"""A model of applications/kv: the bytes of a store and what a batch answers."""
import struct
import zlib

MAGIC = b"crank-kv 1\n"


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
