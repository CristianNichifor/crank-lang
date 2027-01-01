"""Inputs and independent expected CLI output for the wide service-name trial."""
from io import BytesIO
from itertools import islice
import random

from applications.log_summary import oracle
from tools.bench import benchmark_programs as programs


PREFIX = b"2026-12-12T13:37:00Z INFO "
MESSAGE_CASES = ("short", "mixed", "extended")


def message_cases(stream, count):
    """Keep the same records, service names and errors. Vary only message lengths."""
    rng = random.Random(programs.SEED + 4)
    mixed, extended, short = [], [], []
    for raw in islice(BytesIO(stream), count):
        line = raw.removesuffix(b"\n")
        short.append(line)
        if line in programs.LOG_MALFORMED:
            mixed.append(line)
            extended.append(line)
            continue
        route = rng.choice((b"/health", b"/v1/items", b"/v2/account/settings", b"/v1/cart/checkout"))
        detail = b" request_id=%016x route=%s status=%d bytes=%d" % (
            rng.getrandbits(64), route, rng.choice((200, 200, 201, 404, 503)), rng.randrange(100000))
        if rng.randrange(5) == 0:
            detail += b" upstream=inventory.internal retry=1 reason=connection-reset"
        extended.append(line + detail)
        mixed.append(line if rng.randrange(3) == 0 else line + detail)
    return {name: b"\n".join(rows) for name, rows in zip(MESSAGE_CASES, (short, mixed, extended), strict=True)}


def eligibility(wire):
    """Count first-block opportunities at name_end, outside every measured run."""
    calls = full = longest = 0
    for raw in BytesIO(wire):
        # next_line excludes LF, retains CR and skips overlong lines.
        line = raw.removesuffix(b"\n")
        if len(line) >= oracle.CHUNK:
            continue
        fields = oracle.BLANKS.split(line.lstrip(b" \t\r"), maxsplit=2)
        if (len(fields) < 2 or not oracle.TIME.fullmatch(fields[0])
                or fields[1] not in (b"INFO", b"WARN", b"DEBUG", b"ERROR")):
            continue
        # The scan runs even when the subsequent service or duration check fails.
        remaining = len(fields[2]) if len(fields) == 3 else 0
        calls += 1
        full += remaining >= 64
        longest = max(longest, remaining)
    return {"calls": calls, "eligible_64": full, "max_remaining": longest}


def boundaries(smoke):
    """Keep enough message bytes after short names to enter a full 64-byte scan."""
    rng = random.Random(programs.SEED + 3)
    services = [b"a" * n for n in range(1, 66)]
    services.extend(b"b" * n + b"\x80" for n in range(64))
    lines = []
    for _ in range(8 if smoke else 128):
        rng.shuffle(services)
        for service in services:
            separator = rng.choice((b" ", b"\t", b"\r"))
            # Vary the service offset independently of the visible prefix length.
            lines.append(b" " * rng.randrange(64) + PREFIX + service + separator
                         + b"31 " + b"m" * 64)
    return b"\n".join(lines)


def malformed():
    """Keep all five failures observable in the CLI's limited diagnostics."""
    valid = PREFIX + b"gateway 7 served"
    return b"\n".join((
        PREFIX + b"a" * 65 + b" 1 ok",
        PREFIX + b"a" * 63 + b"\x7f 1 ok",
        PREFIX + b"a" * 64,
        PREFIX + b"a" * 32 + b" 7",
        valid.ljust(65535, b"."),
        valid.ljust(65536, b"."),
        valid,
    ))


def cases(smoke=False):
    """Return exact wire bytes and stdout for every executable, outside timing."""
    corpus = {
        "empty": b"",
        "malformed": malformed(),
        "boundaries": boundaries(smoke),
    }
    # Share a prefix and the ordinary workload's distribution of short names.
    # A separate long-name stress case cannot stand in for these application inputs.
    for name, count in (("small", 16), ("cache", 1024), ("streaming", 16384 if smoke else 800000)):
        corpus[name] = programs.log_lines(random.Random(programs.SEED + 2), count)
    corpus.update(message_cases(corpus["streaming"], 1024 if smoke else 65536))
    result = {name: (wire, programs.log_case(name, wire).stdout) for name, wire in corpus.items()}
    if len({result[name][1] for name in MESSAGE_CASES}) != 1:
        raise ValueError("message-only changes altered the application oracle")
    return result
