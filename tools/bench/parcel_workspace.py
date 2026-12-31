"""Measure transitive collection checks in copies of the parcel workspace."""
import argparse
from dataclasses import asdict
from io import BytesIO
import json
from pathlib import Path
import platform
import shutil
from statistics import median
import tempfile
from time import perf_counter_ns

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.lockfile import lock_command
from crank_lang.frontend.modules import named_collections
from crank_lang.incremental.compiler_bootstrap import require_runtime
from crank_lang.incremental.semantic_session import SemanticSession
from crank_lang.interpreter.runtime import Interpreter
from tools.bench.edit_support import canonical_ir_sha256, compile_fresh


SAMPLE = Path(__file__).resolve().parents[2] / "applications/parcel_workspace"
SCALES = {"small": (2, 2), "medium": (4, 16), "large": (4, 64)}
ERRORS = {"broken": "E296", "stale": "E802"}


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def check_lock(entry, *, write=False, expected=0):
    messages = []
    code = lock_command(entry, check=not write, out=messages.append)
    require(code == expected, (entry, code, messages))


def region(folder, count, price):
    """Expand rates into a choice of carriers sharing one regional tariff."""
    for name in ("quote", "compare", "shipping"):
        shutil.copytree(SAMPLE / name, folder / name, ignore=shutil.ignore_patterns("crank.lock"))
    tariff = folder / "tariff"
    tariff.mkdir()
    original = (SAMPLE / "rates/postage.crk").read_text()
    require(original.count("= 125") == 1, "unexpected parcel rate")
    (tariff / "postage.crk").write_text(original.replace("= 125", f"= {price}"))
    (tariff / "crank.toml").write_text('[package]\nname = "tariff"\n')
    rates = folder / "rates"
    rates.mkdir()
    imports, mappings, body = [], [], []
    for index in range(count):
        name = f"carrier{index}"
        package = folder / name
        package.mkdir()
        (package / "crank.toml").write_text('[collections]\ntariff = "../tariff"\n')
        # The last carrier charges no handling fee. Every offer is used.
        (package / "offer.crk").write_text(
            'import "tariff:postage"\n\n'
            'pub fn cents(grams: u64) -> u64 {\n'
            f'    return postage.cents(grams) + {count - index - 1}\n'
            '}\n')
        mappings.append(f'{name} = "../{name}"')
        imports.append(f'import "{name}:offer" as {name}')
        if index == 0:
            body.append(f"    mut best = {name}.cents(grams)")
        else:
            body.append(f"    let fee{index} = {name}.cents(grams)")
            body.append(f"    if fee{index} < best {{ best = fee{index} }}")
    (rates / "crank.toml").write_text("[collections]\n" + "\n".join(mappings) + "\n")
    (rates / "postage.crk").write_text("\n".join([
        *imports, "", "pub fn cents(grams: u64) -> u64 {", *body, "    return best", "}", ""]))
    return [folder / name / "main.crk" for name in ("quote", "compare")]


def workspace(root, regions, carriers):
    prices = {f"zone{i}": 125 + i for i in range(regions)}
    entries = [entry for zone, price in prices.items() for entry in region(root / zone, carriers, price)]
    members = [entry.parent.relative_to(root).as_posix() for entry in entries]
    (root / "crank.toml").write_text(f"[workspace]\nmembers = {json.dumps(members)}\n")
    for entry in entries:
        check_lock(entry, write=True)
        check_lock(entry)
    return entries, prices


def stages(root, entries, prices, rounds):
    yield 0, "prime", None
    for step in range(rounds):
        zone = list(prices)[step % len(prices)]
        affected = [e for e in entries if e.parent.parent.name == zone]
        yield step, "warm", zone
        tariff = root / zone / "tariff"
        manifest = tariff / "crank.toml"
        before = manifest.read_bytes()
        manifest.write_bytes(before + b'[collections]\nmissing = "../absent"\n')
        yield step, "broken", zone
        manifest.write_bytes(before)
        yield step, "repair", zone
        source = tariff / "postage.crk"
        old = prices[zone]
        prices[zone] += 25
        source.write_text(source.read_text().replace(f"= {old}", f"= {prices[zone]}"))
        for entry in affected:
            check_lock(entry, expected=1)
        yield step, "stale", zone
        for entry in affected:
            check_lock(entry, write=True)
            check_lock(entry)
        yield step, "accepted", zone


def request(compile_entry, entry, error, expected, clock):
    start = clock()
    try:
        ir = compile_entry(entry)
    except Fault as fault:
        elapsed = clock() - start
        d = fault.diagnostic
        require(error == d.code, (entry, error, d))
        return elapsed, {"code": d.code, "message": d.message, "hint": d.hint,
                         "location": [str(d.token.file), d.token.line, d.token.col]}
    elapsed = clock() - start
    require(error is None, (entry, "expected failure", error))
    digest = canonical_ir_sha256(ir)
    lines = []
    result = Interpreter(ir, lines.append, input_reader=BytesIO(b"250\n500\r\n300").read).run()
    require(result.error is None and result.value == 0 and lines == [expected], (entry, result, lines))
    return elapsed, {"ir_sha256": digest, "output": lines}


def sample(session, entry, carriers, price, phase, affected, reverse, clock):
    error = ERRORS.get(phase) if affected else None
    start = clock()
    try:
        roots = named_collections(entry)
    except ValueError as exc:
        graph_ns = clock() - start
        require(error == "E296" and "missing" in str(exc), (entry, exc))
    else:
        graph_ns = clock() - start
        require(error != "E296" and len(roots) == carriers + 4, (entry, roots))
    total = 500 + price
    expected = str(total) if entry.parent.name == "quote" else (
        f"separate 1500 together {total} saved {1500 - total}")
    calls = [("fresh", compile_fresh), ("session", session.compile)]
    if reverse:
        calls.reverse()
    before = session.hits, session.misses, session.generation
    results = {name: request(fn, entry, error, expected, clock) for name, fn in calls}
    fresh_ns, oracle = results["fresh"]
    session_ns, answer = results["session"]
    require(answer == oracle, (entry, phase, answer, oracle))
    if error:
        require(before == (session.hits, session.misses, session.generation), "published failed request")
        state = "rejected"
    else:
        miss = phase == "prime" or (phase == "accepted" and affected)
        require((session.hits, session.misses) == (before[0] + int(not miss), before[1] + int(miss)),
                (entry, phase, "unexpected cache transition"))
        state = "miss" if miss else "hit"
    return dict(graph_ns=graph_ns, fresh_ns=fresh_ns, session_ns=session_ns,
                first=calls[0][0], state=state, **answer)


def trial(root, regions, carriers, rounds, clock):
    runtime = require_runtime()
    entries, prices = workspace(root, regions, carriers)
    session = SemanticSession(max_entries=len(entries))
    rows = []
    try:
        for index, (step, phase, changed) in enumerate(stages(root, entries, prices, rounds)):
            for position, entry in enumerate(entries):
                zone = entry.parent.parent.name
                affected = changed == zone
                row = sample(session, entry, carriers, prices[zone], phase, affected,
                             (index + position) % 2, clock)
                rows.append(dict(member=entry.parent.relative_to(root).as_posix(), round=step,
                                 phase=phase, affected=affected, **row))
        runtime.validate()
    finally:
        session.close()
    return dict(schema="crank.parcel-workspace.v1", compiler=asdict(runtime.identity),
                host=platform.platform(), members=len(entries), carriers=carriers,
                explicit_roots=carriers + 3, edges=2 * carriers + 2, rounds=rounds, rows=rows)


def summary(report):
    print(f"### Parcel workspace · {report['members']} members · {report['carriers']} carriers per region")
    print("Medians per request. Graph probes run separately. All IR, output and error checks passed.\n")
    print("| Stage | Group | Requests | Graph ms | Fresh ms | Session ms |")
    print("|---|---|---:|---:|---:|---:|")
    groups = {}
    for row in report["rows"]:
        group = "all" if row["phase"] in ("prime", "warm") else "edited" if row["affected"] else "unchanged"
        groups.setdefault((row["phase"], group), []).append(row)
    for (phase, group), rows in groups.items():
        values = [median(r[f"{key}_ns"] for r in rows) / 1e6 for key in ("graph", "fresh", "session")]
        print(f"| {phase} | {group} | {len(rows)} | " + " | ".join(f"{v:.3f}" for v in values) + " |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", choices=SCALES, default="small")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--verify-only", action="store_true", help="one untimed pass over the small fixture")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        if args.verify_only:
            report = trial(root, *SCALES["small"], 1, lambda: 0)
            require(len(report["rows"]) == 24, "missing untimed control observations")
            json.dumps(report)
            return
        if not args.json:
            parser.error("--json is required for measurement")
        report = trial(root, *SCALES[args.scale], 4, perf_counter_ns)
        args.json.write_text(json.dumps(report, indent=2) + "\n")
        summary(report)


if __name__ == "__main__":
    main()
