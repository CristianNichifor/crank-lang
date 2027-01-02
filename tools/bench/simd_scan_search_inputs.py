"""Corpus and independent expected output for search needle corpus.txt."""

TIMED = ("short", "dense", "mixed", "sparse", "streaming")
FILTER_TIMED = (*TIMED, "dense_blocks", "collisions", "absent")


def oracle(data: bytes) -> tuple[bytes, dict[str, int]]:
    """Model the default search CLI on UTF-8 text with LF-delimited lines."""
    coverage = dict(calls=0, eligible_32=0, eligible_64=0, bytes_counted=0)
    if b"\0" in data:
        return b"", coverage
    output = bytearray()
    gap = 0
    for number, line in enumerate(data.split(b"\n"), 1):
        offset = line.find(b"needle")
        if offset < 0:
            gap += len(line) + 1
            continue
        # The application counts only complete nonmatching lines between
        # reports. The matching line's prefix contributes to the column.
        coverage["calls"] += 1
        coverage["eligible_32"] += int(gap >= 32)
        coverage["eligible_64"] += int(gap >= 64)
        coverage["bytes_counted"] += gap
        gap = 0
        column = len(line[:offset].decode("utf-8")) + 1
        output.extend(f"corpus.txt:{number}:{column}: ".encode() + line + b"\n")
    return bytes(output), coverage


def _boundaries() -> bytes:
    rows = []
    for gap in (0, 1, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 129):
        if gap:
            rows.append(b"x" * (gap - 1) + b"\n")
        rows.append("π 😀 needle needle\r\n".encode())
    return b"".join(rows) + b"needle"


def _records(rows: int, skip: int) -> bytes:
    # Vary line lengths, LF positions and alignment of successive calls.
    lines = [f"event {i:04d} ".encode() + b"." * (32 + i % 53) + b"\n"
             for i in range(skip + 7)]
    gaps = [b"".join(lines[:skip + extra]) for extra in range(8)]
    return b"".join(gaps[(i * i + i // 7) % 8] + f"event {i} needle\n".encode() for i in range(rows))


def _dense_blocks() -> bytes:
    # Each call counts two LFs. Rotate the first through lanes in both
    # halves, keeping one 64-byte block and the same tail for all counters.
    rows = []
    for i in range(64):
        gap = 64 + i % 32
        rows.append(b"x" * i + b"\n" + b"y" * (gap - i - 2) + b"\nneedle\n")
    return b"".join(rows)


def cases(smoke: bool = False) -> dict[str, tuple[bytes, bytes, dict[str, int]]]:
    inputs = {
        "empty": b"",
        "unmatched": b"need\nle\n",
        "binary": b"needle\nlate\0byte",
        "boundaries": _boundaries(),
        # "neadle" passes both byte filters but fails exact comparison.
        # Rotate the true match through lanes and retain an unmatched suffix.
        "collisions": (b"".join(b"neadle" * 16 + b"." * i + b"needle needle\n"
                                for i in range(32)) * (1 if smoke else 128) + b"neadle" * 16),
        "absent": b"event: read complete\n" * (64 if smoke else 65536),
        "short": b"first\nneedle\nneedle again\nlast",
        "dense": b"x\nneedle\nneedle twice needle\n" * (16 if smoke else 4096),
        "dense_blocks": _dense_blocks() * (1 if smoke else 128),
        "mixed": _records(32 if smoke else 2048, 0),
        "sparse": _records(8 if smoke else 512, 48),
        "streaming": _records(4 if smoke else 128, 1024),
    }
    return {name: (data, *oracle(data)) for name, data in inputs.items()}
