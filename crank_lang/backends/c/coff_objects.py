"""Structural checks for trusted native Windows object inputs before linking."""
from struct import unpack_from


def validate(data, expected, invocation):
    def require(ok, part):
        if not ok:
            raise ValueError(f"Invalid or unsupported COFF {part}: {invocation}")

    require(len(data) >= 20, "header")
    machine, count, _, symbols, entries, optional, flags = unpack_from("<HHIIIHH", data)
    # Ordinary relocatables only. Exclude images, import records and bigobj.
    require(machine == expected and optional == 0 and not flags & 0x2002, "target or object type")
    start = 20 + count * 40
    require(count > 0 and start <= len(data), "section table")
    end = symbols or len(data)
    if symbols:
        strings = symbols + 18 * entries
        require(start <= symbols and strings + 4 <= len(data), "symbol table")
        length, = unpack_from("<I", data, strings)
        require(4 <= length <= len(data) - strings, "string table")
    else:
        require(entries == 0, "missing symbol table")

    def extent(offset, size, part):
        if size:
            require(start <= offset and offset + size <= end, part)

    for section in range(20, start, 40):
        size, raw, reloc, lines, nr, nl, attributes = unpack_from("<IIIIHHI", data, section + 16)
        # Uninitialized storage (.bss) has a size but no bytes in the file.
        if raw or not attributes & 0x80:
            extent(raw, size, "section contents")
        if attributes & 0x01000000:  # IMAGE_SCN_LNK_NRELOC_OVFL
            require(nr == 0xffff, "extended relocation count")
            extent(reloc, 10, "extended relocation header")
            nr, = unpack_from("<I", data, reloc)
            require(nr > 0xffff, "extended relocation count")
        extent(reloc, nr * 10, "relocations")
        extent(lines, nl * 6, "line numbers")
