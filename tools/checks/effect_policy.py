"""Opt-in review of one lowered function in the JSON from crank effects."""
import argparse
import json
from pathlib import Path
import subprocess
import sys


CRANK = Path(__file__).resolve().parents[2] / "crank"
EFFECTS = ("allocate", "allocator_mutation", "diverge", "foreign", "io",
           "mutable_state", "release", "trap")
SCOPE = "Conservative may-effects only. No match does not establish purity or optimization safety."


def evaluate(report, function, denied):
    if (not isinstance(report, dict) or report.get("schema") != "uni.function_effects"
            or report.get("version") != 3 or not isinstance(report.get("functions"), dict)):
        raise ValueError("Expected crank effects report version 3")
    if function not in report["functions"]:
        raise ValueError(f"No lowered function named {function!r} in the report")
    row = report["functions"][function]
    if (not isinstance(row, dict) or type(row.get("version")) is not int or row["version"] != 1
            or not isinstance(row.get("origins"), dict) or not isinstance(row.get("uses"), dict)
            or any(type(row.get("may_" + name)) is not bool for name in (*EFFECTS, "unknown"))):
        raise ValueError(f"Incomplete or unsupported effect summary for {function!r}")
    denied = sorted(set(denied))
    if not denied or not all(name in EFFECTS for name in denied):
        raise ValueError("Expected one or more known effect names")
    matches = {name: row["origins"].get("may_" + name)
               for name in denied if row["may_" + name]}
    # Unknown calls can set *all* flags. Keep the witness and distinguish
    # conservative propagation from a positive finding in a known summary.
    unknown = row["may_unknown"] or "unknown" in row["uses"]
    status = "unknown" if unknown else "denied" if matches else "no_match"
    result = {"function": function, "scope": SCOPE, "status": status,
              "deny": denied, "matches": matches}
    if unknown:
        result["unknown_origin"] = row["origins"].get("may_unknown")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=SCOPE, allow_abbrev=False)
    parser.add_argument("file", type=Path)
    parser.add_argument("--function", required=True, help="exact lowered name from crank effects")
    parser.add_argument("--deny", required=True, nargs="+", action="extend",
                        choices=EFFECTS, help="possible effects to flag for review")
    args = parser.parse_args(argv)
    try:
        # Keep the compiler's diagnostics on stderr. Never run the program.
        process = subprocess.run([sys.executable, CRANK, "effects", args.file.absolute()],
                                 stdout=subprocess.PIPE)
        if process.returncode:
            raise ValueError("crank effects failed")
        result = evaluate(json.loads(process.stdout), args.function, args.deny)
    except (OSError, ValueError) as error:
        print(f"effect_policy: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return {"no_match": 0, "denied": 1, "unknown": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
