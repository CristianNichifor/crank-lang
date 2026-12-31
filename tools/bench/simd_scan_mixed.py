"""Matched early-stop scans over packed, independently bounded fields."""
import ctypes
import hashlib
from itertools import accumulate
import random
from statistics import median
import time

from tools.bench import simd_scan as scan


MIXED_EXPORTS = ("mixed_word", "mixed_128", "mixed_256", "mixed_4x128")


def datasets(smoke):
    from tools.bench.benchmark_programs import SEED, log_lines

    count = 1024 if smoke else 16384
    # Keep the entire suffix after the level. The visible prefix is the
    # service name, and a vector may continue into the duration and message.
    logs = log_lines(random.Random(SEED), count)
    yield "log-service", [line.split(b" ", 2)[2] for line in logs.splitlines()]

    # Stress longer tokens with independent lookahead, including tail-only
    # stops and fields with no terminator. Vary start alignment within a batch.
    rng = random.Random(SEED)
    fields = []
    for _ in range(count):
        prefix = b"x" * rng.randrange(129)
        suffix = rng.choice((b" ", b"\t", b"\r", b"\x80")) + b"a" * rng.randrange(129)
        fields.append(prefix if rng.randrange(8) == 0 else prefix + suffix)
    yield "synthetic-tail", fields


def edges():
    for at in (0, 1, 7, 8, 15, 16, 31, 32, 63, 64, 65, 127, 128, 129):
        prefix = b"!" * at
        yield prefix
        for byte in range(256):
            yield prefix + bytes([byte]) + b"~" * 64


def prefix_length(field):
    return next((i for i, byte in enumerate(field) if not 33 <= byte <= 126), len(field))


def batch(fields, offset, functions, orders):
    count = len(fields)
    data = b"".join(fields)
    storage = ctypes.create_string_buffer(len(data) + 128)
    address = (ctypes.addressof(storage) + 63) // 64 * 64 + offset
    ctypes.memmove(address, data, len(data))
    vector = ctypes.c_uint32 * count
    ends = vector(*accumulate(map(len, fields)))
    original = bytes(ends)
    lengths = list(map(prefix_length, fields))
    expected = bytes(vector(*lengths))
    out = vector()
    args = (address, len(data), ends, count, out, count)
    samples = {key: [] for key in functions}
    for turn, order in enumerate([list(functions), *orders]):
        for key in order:
            function = functions[key]
            ctypes.memset(out, 255, len(expected))
            if turn:
                start = time.perf_counter_ns()
                result = function(*args)
                elapsed = time.perf_counter_ns() - start
                if elapsed <= 0:
                    raise ValueError(f"{key} invalid duration")
                samples[key].append(elapsed)
            else:
                result = function(*args)
            if result != count or bytes(out) != expected:
                raise ValueError(f"{key} wrong field count or prefix lengths")
            if bytes(ends) != original or ctypes.string_at(address, len(data)) != data:
                raise ValueError(f"{key} modified field boundaries or input")
    return {"address_mod_64": address % 64, "fields": count, "bytes": len(data),
            "eligible_for_grouped_load": sum(len(f) >= 64 for f in fields),
            "stops_before_16": sum(n < 16 and n < len(f) for n, f in zip(lengths, fields)),
            "visible_bytes": sum(lengths), "unterminated": sum(n == len(f) for n, f in zip(lengths, fields)),
            "input_sha256": hashlib.sha256(data).hexdigest(), "ends_sha256": hashlib.sha256(original).hexdigest(),
            "answers_sha256": hashlib.sha256(expected).hexdigest(), "samples_ns": samples}


def compare(case):
    samples = case["samples_ns"]
    rows = {}
    for name in MIXED_EXPORTS:
        base, candidate = [samples[f"{side}/{name}"] for side in ("base", "candidate")]
        ratios = [a / b for a, b in zip(base, candidate, strict=True)]
        row = {"paired_speedup": median(ratios), "candidate_wins": sum(r > 1 for r in ratios)}
        for side, durations in (("base", base), ("candidate", candidate)):
            control = samples[f"{side}/mixed_word"]
            row[side] = {"ns_per_field": median(durations) / case["fields"],
                         "word_over_variant": median(a / b for a, b in zip(control, durations, strict=True)),
                         "wins_over_word": sum(a > b for a, b in zip(control, durations, strict=True))}
        rows[name] = row
    return rows


def measure(libraries, smoke, orders):
    functions = {}
    for side, library in libraries.items():
        for name in MIXED_EXPORTS:
            function = getattr(library, name)
            function.argtypes = [ctypes.c_void_p, ctypes.c_size_t] * 3
            function.restype = ctypes.c_size_t
            functions[f"{side}/{name}"] = function
    preflight = batch(list(edges()), 1, functions, [])
    cases = []
    for kind, fields in datasets(smoke):
        for offset in scan.OFFSETS[:2] if smoke else scan.OFFSETS:
            case = batch(fields, offset, functions, orders)
            case.update(kind=kind, rows=compare(case))
            cases.append(case)
    return {"preflight_fields": preflight["fields"], "orders": orders, "cases": cases}


def summary(report):
    lines = ["", "### Mixed early stops", "",
             "Times include batch traversal and writing each length. Word ratios above one favor the variant.",
             "", "| Dataset | Offset | Export | Base ns/field | Candidate ns/field | Paired speedup | "
             "Base word ratio | Candidate word ratio | Candidate wins over word |",
             "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for case in report["cases"]:
        for name, row in case["rows"].items():
            base, candidate = row["base"], row["candidate"]
            wins = "—" if name == "mixed_word" else f"{candidate['wins_over_word']}/{len(report['orders'])}"
            lines.append(f"| {case['kind']} | {case['address_mod_64']} | `{name}` | {base['ns_per_field']:.2f} | "
                         f"{candidate['ns_per_field']:.2f} | {row['paired_speedup']:.3f}× | "
                         f"{base['word_over_variant']:.3f}× | {candidate['word_over_variant']:.3f}× | {wins} |")
    return lines
