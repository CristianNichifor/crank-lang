"""Independent output oracle for the CrankBase wide PAX scan."""

COLUMNS = 1500
CHUNK_ROWS = 65536
PAGE_ROWS = 256
MAX_ROWS = 100_000_000
PERIOD = 1024
CUTOFF = 256


def expected(rows: int) -> bytes:
    """Compute seven decimal lines in O(PERIOD + COLUMNS) work."""
    if type(rows) is not int or not 1 <= rows <= MAX_ROWS:
        raise ValueError(f"rows must be an integer from 1 to {MAX_ROWS}")

    # The first column visits every phase once per period because 17 is
    # coprime to 1024. Only the incomplete period depends on visit order.
    cycles, tail = divmod(rows, PERIOD)
    counts = [cycles] * PERIOD
    for row in range(tail):
        counts[(17 * row + 7) % PERIOD] += 1

    selected = sum(counts[:CUTOFF])
    first_sum = sum(phase * count for phase, count in enumerate(counts))
    selected_first = sum(phase * counts[phase] for phase in range(CUTOFF))

    # Turn counts into suffix totals. Shifting every phase by a column's
    # offset wraps exactly the rows at or above PERIOD - offset. A wrap
    # among selected rows must also have started below CUTOFF.
    counts.append(0)
    for phase in reversed(range(PERIOD)):
        counts[phase] += counts[phase + 1]

    total = weighted = 0
    for column in range(COLUMNS):
        offset = (31 * column) % PERIOD
        wraps = counts[PERIOD - offset]
        selected_wraps = max(0, wraps - counts[CUTOFF])
        total += first_sum + rows * offset - PERIOD * wraps
        weighted += (column + 1) * (selected_first + selected * offset - PERIOD * selected_wraps)

    chunks = (rows + CHUNK_ROWS - 1) // CHUNK_ROWS
    pages = (rows + PAGE_ROWS - 1) // PAGE_ROWS
    return f"{rows}\n{COLUMNS}\n{chunks}\n{pages}\n{selected}\n{total}\n{weighted}\n".encode("ascii")
