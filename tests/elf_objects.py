"""Small ELF relocatables and archives without a compiler, for tests of what a C input may hold."""
import platform
import struct

MACHINES = {'x86_64-linux': 62, 'aarch64-linux': 183}
HOST = f'{platform.machine()}-linux'
HOST = HOST if HOST in MACHINES else 'x86_64-linux'


def elf(names=('low_answer',), sections=(), target=HOST, *, binding=1, symbol_type=2):
    """A relocatable that defines names in .text and has the sections (name, type, flags, bytes)."""
    strings = b'\0' + b''.join(name.encode() + b'\0' for name in names)
    symbols, at = [bytes(24)], 1
    for name in names:
        symbols.append(struct.pack('<IBBHQQ', at, binding << 4 | symbol_type, 0, 1, 0, 0))
        at += len(name.encode()) + 1
    rows = [('', 0, 0, b'', 0, 0), ('.text', 1, 6, b'\xc3' * 16, 0, 0),
            ('.symtab', 2, 0, b''.join(symbols), 3, 1), ('.strtab', 3, 0, strings, 0, 0), *((*item, 0, 0) for item in sections)]
    table = b''.join(row[0].encode() + b'\0' for row in rows) + b'.shstrtab\0'
    rows.append(('.shstrtab', 3, 0, table, 0, 0))
    body, heads, name_at = b'', b'', 0
    for name, kind, flags, data, link, info in rows:
        heads += struct.pack('<IIQQQQIIQQ', name_at, kind, flags, 0, 64 + len(body), len(data), link, info, 1, 24 if kind == 2 else 0)
        body += data
        name_at += len(name.encode()) + 1
    head = b'\x7fELF\x02\x01\x01' + bytes(9) + struct.pack('<HHIQQQIHHHHHH', 1, MACHINES[target], 1, 0, 0, 64 + len(body), 0, 64, 0, 0, 64,
                                                           len(rows), len(rows) - 1)
    return head + body + heads


def archive(*members):
    """An archive of (name, bytes), with the index that crank_lang makes."""
    from crank_lang.backends.c.native_build import checked_archive
    return checked_archive(list(members))
