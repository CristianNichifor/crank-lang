"""Inputs and independent expected CLI output for the wide service-name trial."""
import random

from tools.bench import benchmark_programs as programs


PREFIX = b"2026-12-12T13:37:00Z INFO "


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
    return {name: (wire, programs.log_case(name, wire).stdout) for name, wire in corpus.items()}
