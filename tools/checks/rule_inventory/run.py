"""Measure source-shape sensitivity with the real checker, interpreter and C emitter."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.tooling.bounds_report import _sites
from tools.checks.conformance import checked

BASELINE = Path(__file__).with_name("baseline.json")


def programs():
    for name, guard in (
        ("direct", "i < data.len"),
        ("reversed", "data.len > i"),
        ("negated", "!(i >= data.len)"),
        ("plus_zero", "i + 0 < data.len"),
        ("saved", "i < n"),
    ):
        save = "    let n = data.len\n" if name == "saved" else ""
        yield f"loop/{name}", f"""fn sum(data: []u8) -> usize {{
{save}    mut total: usize = 0
    mut i: usize = 0
    while {guard} {{
        total += data[i] as usize
        i += 1
    }}
    return total
}}

fn main() {{ print(sum(view("")), sum(view("AB"))) }}
"""

    for name, guard in (
        ("direct", "i + 1 < data.len"),
        ("commuted", "1 + i < data.len"),
        ("reversed", "data.len > i + 1"),
        ("left_nested", "i + 0 + 1 < data.len"),
        ("right_nested", "i + (0 + 1) < data.len"),
        ("too_weak", "i < data.len"),
    ):
        yield f"offset/{name}", f"""fn next(data: []u8, i: usize) -> u8 {{
    if {guard} {{ return data[i + 1] }}
    return 0
}}

fn main() {{ print(next(view("AB"), 0), next(view(""), 0)) }}
"""

    for name, end, start in (
        ("same", "2 * k", "2 * k"),
        ("affine", "2 * k", "k + k"),
        ("nonlinear", "k * k", "k * k"),
        ("overlap", "2 * k + 1", "2 * k"),
    ):
        yield f"split/{name}", f"""fn write(left: mut []u8, right: mut []u8) {{
    left[0] = 4
    right[0] = 2
}}

fn use(data: mut []u8, k: usize) {{
    write(mut data[0..{end}], mut data[{start}..])
}}

fn main() {{
    mut data = [6]u8 {{ repeat 0 }}
    use(mut data, 2)
    print(data[0], data[4])
}}
"""

    for name, ty, literal, field in (
        ("scalar", "i32", "42", ""),
        ("flat", "Amount", "Amount { n: 42 }", ".n"),
        ("nested", "Order", "Order { amount: Amount { n: 42 } }", ".amount.n"),
        ("borrowed", "[]i32", "view(values)", "[0]"),
    ):
        bind = "    let values = [1]i32 { 42 }\n" if name == "borrowed" else ""
        yield f"dispatch/{name}", f"""type Amount {{ n: i32 }}
type Order {{ amount: Amount }}
type Counter {{}}
trait Price {{ fn get(self: ref Self, value: {ty}) -> i32 }}
impl Price for Counter {{
    fn get(self: ref Self, value: {ty}) -> i32 {{ return value{field} }}
}}

fn via(item: ref dyn Price, arg: {ty}) -> i32 {{ return Price.get(item, arg) }}

fn main() {{
    let counter = Counter {{}}
{bind}    let arg: {ty} = {literal}
    print(via(dyn(Price, ref counter), arg))
}}
"""


def measure(path, all_backends=False):
    try:
        ir = checked(path)
    except Fault as fault:
        diagnostic = fault.diagnostic
        return dict(error=diagnostic.code, line=diagnostic.token.line)
    lines = []
    machine = Interpreter(ir, lines.append)
    machine.run()
    if all_backends:
        from tools.checks.fuzz_differential import execute_checked
        results = execute_checked(ir, path.parent, release=False)
        expected = {"status": "exit:0", "output": "".join(line + "\n" for line in lines).encode()}
        if len(results) != 4 or any(result != expected for result in results.values()):
            raise RuntimeError(f"{path.parent.name}: backend mismatch {results}")
    kept, proven, emitted = _sites(CBackend(ir))
    # Compare the same fields when the report adds a reason ID between kind and text.
    return dict(output=lines, interpreter_steps=machine.steps, proven=proven,
                emitted=emitted, kept=[dict(line=line, column=column, kind=detail[0], missing=detail[-1])
                                       for (_, line, column), detail in sorted(kept.items())])


def inventory(all_backends=False):
    rows = {}
    with tempfile.TemporaryDirectory() as directory:
        for name, source in programs():
            path = Path(directory) / name / "main.crk"
            path.parent.mkdir(parents=True)
            path.write_text(source, encoding="utf-8")
            rows[name] = measure(path, all_backends)
    return rows


def compare(before, after):
    """Only compare runs of the same suite. Highlight acceptance changes and costs."""
    if before.keys() != after.keys():
        raise ValueError("case names changed; establish a new baseline")
    return {name: {"baseline": before[name], "measured": after[name]}
            for name in before if before[name] != after[name]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-backends", action="store_true", help="Also compare accepted programs on four engines")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="Report changes from baseline.json")
    mode.add_argument("--check", action="store_true", help="Like --compare, but exit 1 if anything changed")
    mode.add_argument("--source", choices=dict(programs()), help="Print one standalone program instead")
    args = parser.parse_args()
    if args.source:
        print(dict(programs())[args.source], end="")
        return 0
    rows = inventory(args.all_backends)
    if args.check or args.compare:
        rows = compare(json.loads(BASELINE.read_text(encoding="utf-8")), rows)
    print(json.dumps(rows, indent=2, sort_keys=True))
    return int(args.check and bool(rows))


if __name__ == "__main__":
    sys.exit(main())
