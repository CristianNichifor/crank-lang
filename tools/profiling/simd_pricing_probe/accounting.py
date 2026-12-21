"""One-pass SIMD pricing review for a hosted main or an exported round loop."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tools.profiling.simd_pricing_probe import dynamic
from tools.profiling.simd_pricing_probe.run import candidate_prices
from tools.profiling import wasm_instruction_profile as profile


def _policy(packed):
    """Derive the closed review set independently of the compiler and TSV."""
    prices = {}

    def add(code, name, category="arithmetic", weight=1):
        if code in prices or profile._simd_class(code) != category:
            raise ValueError(f"Invalid SIMD review class or duplicate opcode {code:#x} {name}")
        prices[code] = (name, category, weight)

    add(0x00, "v128.load", "load")
    for code, width in enumerate((8, 16, 32, 64), 0x07):
        add(code, f"v128.load{width}_splat", "load")
    add(0x0b, "v128.store", "store")
    add(0x0c, "v128.const", "const")
    add(0x0d, "i8x16.shuffle", "other")
    add(0x53, "v128.any_true", "compare")
    lane = 0x15
    for i, (shape, eq) in enumerate(zip(
            ("i8x16", "i16x8", "i32x4", "i64x2", "f32x4", "f64x2"),
            (0x23, 0x2d, 0x37, 0xd6, 0x41, 0x47), strict=True)):
        add(0x0f + i, shape + ".splat", "other")
        for suffix in (("_s", "_u") if i < 2 else ("",)):
            add(lane, shape + ".extract_lane" + suffix, "other")
            lane += 1
        add(lane, shape + ".replace_lane", "other")
        lane += 1
        add(eq, shape + ".eq", "compare")
        add(eq + 1, shape + ".ne", "compare")
        if i < 4:
            add(0x6e + 32 * i, shape + ".add")
            if i >= 2 or (packed and i == 1):
                add(0x75 + 32 * i, shape + ".mul")
            if packed:
                add(0x71 + 32 * i, shape + ".sub")
        else:
            # One scalar price per active lane. Other operations cost one
            # guest instruction regardless of the vector's physical width.
            start, scalar, lanes = (0xe0, 0x91, 4) if i == 4 else (0xec, 0x9f, 2)
            add(start + 7, shape + ".div", weight=lanes * profile.OP_WEIGHTS[scalar + 4])
            if packed:
                add(start, shape + ".abs")
                add(start + 3, shape + ".sqrt", weight=lanes * profile.OP_WEIGHTS[scalar])
                for offset, op in ((4, "add"), (5, "sub"), (6, "mul"), (8, "min"), (9, "max"), (10, "pmin")):
                    add(start + offset, shape + "." + op)
    add(0xa9, "i32x4.extend_low_i16x8_u", "conversion")
    add(0xc9, "i64x2.extend_low_i32x4_u", "conversion")
    if packed:
        add(0x9e, "i16x8.extmul_low_i8x16_u")
        add(0x9f, "i16x8.extmul_high_i8x16_u")
    return prices


def review_prices(*, packed=False):
    """Refuse any additions, omissions, relabeling or policy drift in the original 51."""
    prices = _policy(False)
    if len(prices) != 51 or prices != candidate_prices():
        raise ValueError("SIMD review policy disagrees with candidate-prices.tsv")
    return _policy(True) if packed else prices


def summarize(record, prices):
    """Price the observed path once. Each executed opcode already has a raw unit."""
    from collections import Counter
    from tools.bench.bench_changed import executed_cost

    totals = profile.totals(profile.whole_run(record))
    counts = Counter()
    for item in record["functions"].values():
        counts.update(item.get("simd", {}))
    operations = {}
    for opcode, count in sorted(counts.items()):
        name, category, weight = prices[opcode]
        operations[f"{opcode:#04x} {name}"] = dict(category=category, count=count,
                                                   price=weight, cost=count * weight)
    raw = int(totals["total"])
    extra = int(totals["op_weight"])
    copied, filled = int(totals["copy_bytes"]), int(totals["fill_bytes"])
    vector_raw = sum(counts.values())
    vector_cost = sum(row["cost"] for row in operations.values())
    scalar_extra = extra - (vector_cost - vector_raw)
    if scalar_extra < 0 or vector_raw > raw:
        raise ValueError("SIMD accounting exceeds the executed totals")
    return dict(instructions=raw, op_weight=extra, copy_bytes=copied, fill_bytes=filled,
                executed_cost=executed_cost(raw, extra, copied, filled),
                simd_raw=vector_raw, simd_weighted=vector_cost, scalar_extra=scalar_extra,
                operations=operations)


def account(binary, *, packed=False, symbol=None, rounds=1, data=b""):
    prices = review_prices(packed=packed)
    profiler = dynamic.candidate_profiler(prices)
    if symbol is None:
        record = profiler.run_main(binary, data)
        result = dict(status=record["status"], consumed=record["consumed"],
                      input_sha256=hashlib.sha256(data).hexdigest(),
                      stdout_sha256=hashlib.sha256(record["stdout"]).hexdigest())
    else:
        if data or not 0 <= rounds < 2**63:
            raise ValueError("An exported loop requires nonnegative i64 rounds and no input")
        record, = profiler.run(binary, symbol, [rounds])
        result = dict(symbol=symbol, rounds=rounds, value=record["value"])
    return dict(policy="packed-review" if packed else "candidate-review",
                production=False, module_sha256=hashlib.sha256(binary).hexdigest(),
                **result, **summarize(record, prices))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("module", type=Path, help="Prebuilt Wasm binary")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--input", type=Path, help="Standard input for the hosted main")
    mode.add_argument("--export", help="Exported function taking and returning an i64")
    parser.add_argument("--rounds", type=int, help="Iteration count for --export (default 1)")
    parser.add_argument("--packed", action="store_true", help="Include experimental packed arithmetic")
    args = parser.parse_args()
    if args.rounds is not None and not args.export:
        parser.error("--rounds requires --export")
    report = account(args.module.read_bytes(), packed=args.packed, symbol=args.export,
                     rounds=1 if args.rounds is None else args.rounds,
                     data=args.input.read_bytes() if args.input else b"")
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report.get("status", 0) != 0)


if __name__ == "__main__":
    sys.exit(main())
