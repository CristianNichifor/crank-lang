"""Structural checks for trusted Darwin C objects and regular archive members."""

from struct import unpack_from


def validate(data, expected, invocation):
    """Require one thin little-endian macOS MH_OBJECT of the selected CPU subtype.

    Accept the Clang C object layout, including zero-fill and DWARF sections.
    Leave symbol and relocation semantics to the linker.
    """
    def require(ok, part):
        if not ok:
            raise ValueError(f"Invalid or unsupported Mach-O {part}: {invocation}")

    require(len(data) >= 32 and data[:4] == b"\xcf\xfa\xed\xfe", "64-bit header")
    cpu, subtype, kind, count, size = unpack_from("<5I", data, 4)
    require((cpu, subtype) == expected and kind == 1, "target or object type")
    start, end = 32, 32 + size
    require(end <= len(data) and count <= size // 8, "load command table")

    def extent(offset, length, part):
        if length:
            require(offset >= end and offset + length <= len(data), part)

    seen = set()
    # Clang emits no LC_SYMTAB for an empty x86_64 translation unit.
    empty = cpu == 0x01000007 and len(data) == end
    for _ in range(count):
        require(start + 8 <= end, "load command")
        command, length = unpack_from("<II", data, start)
        require(length >= 8 and length % 8 == 0 and start + length <= end, "load command size")
        require(command not in seen, "duplicate load command")
        seen.add(command)
        if command == 0x19:  # LC_SEGMENT_64
            require(length >= 72, "segment")
            sections, = unpack_from("<I", data, start + 64)
            require(sections and length == 72 + 80 * sections, "section table")
            base, span = unpack_from("<QQ", data, start + 40)
            extent(base, span, "segment contents")
            empty = empty and span == 0
            for section in range(start + 72, start + length, 80):
                size, offset, _, reloc, entries, flags = unpack_from("<Q5I", data, section + 40)
                # S_ZEROFILL and S_THREAD_LOCAL_ZEROFILL have no file contents.
                if size and flags & 0xff not in (1, 0x12):
                    require(base <= offset and offset + size <= base + span, "section contents")
                extent(reloc, entries * 8, "relocations")
                empty = empty and size == entries == 0
        elif command == 0x32:  # LC_BUILD_VERSION
            require(length >= 24, "build version")
            platform, _, _, tools = unpack_from("<4I", data, start + 8)
            require(platform == 1 and length == 24 + 8 * tools, "macOS platform")
        elif command == 0x2e:  # LC_LINKER_OPTIMIZATION_HINT on optimized arm64
            require(length == 16, "linker hint command")
            extent(*unpack_from("<II", data, start + 8), "linker hints")
        elif command == 2:  # LC_SYMTAB
            require(length == 24, "symbol command")
            symbols, entries, strings, span = unpack_from("<4I", data, start + 8)
            extent(symbols, 16 * entries, "symbol table")
            extent(strings, span, "string table")
        elif command == 0xb:  # LC_DYSYMTAB
            require(length == 80, "dynamic symbol command")
            for index, width in enumerate((8, 56, 4, 4, 8, 8)):
                offset, entries = unpack_from("<II", data, start + 32 + 8 * index)
                extent(offset, width * entries, "dynamic symbol table")
        else:
            require(False, f"load command {command:#x}")
        start += length
    require(start == end and {0x19, 0x32} <= seen, "required load commands")
    require(2 in seen or (empty and seen == {0x19, 0x32}), "symbol table")
