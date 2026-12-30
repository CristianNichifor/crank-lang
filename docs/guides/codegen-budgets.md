# Code generation budgets

Use a budget to catch changes in generated code or allocation counts for a
small, reproducible workload. Timing and throughput still need benchmarks.

## Find existing checks

From the repository root, list every directive as JSON without compiling or
running any fixture. Pass paths after `--list` to narrow the inventory.

```sh
python3 -m tools.checks.codegen_budgets --list
```

The [compiler suite](../../scripts/ci_units.py) discovers the
[budget test](../../tests/test_codegen_budgets.py), which checks every
`*.crk` directly in [codegen-budgets](../../tests/fixtures/codegen-budgets/).
Adding a fixture there includes it in CI.

Listing also warns on stderr about targets that look budgeted but are not
measured. The inventory and exit code stay the same.

```text
tests/fixtures/codegen-budgets/scan.crk: line 2: warning: function=skip_digit has no fn declaration in this fixture
tests/fixtures/codegen-budgets/scan.crk: line 9: warning: ignored codegen directive, write it on its own // comment line
```

The first names a function the fixture never declares, usually a typo.
Measurement would reject it later. The second is a directive written after
code or as a `///` doc comment, which measurement skips without an error.

## Choose a metric

Each directive names one function declared in the fixture. The checker must
find exactly one concrete specialization and its emitted body. Write one
directive per backend, function and metric. Use a nonnegative integer with
`==` for an exact count or `<=` for a ceiling.

```text
// codegen: native function=skip_digits bounds==0
// codegen: native function=after_advance bounds==1
// codegen: direct-wasm function=skip_digits body_bytes<=128
// codegen: native function=main allocs==0
```

| Backend | Metric | What it counts |
| --- | --- | --- |
| `native` | `bounds` | Element and range checks retained during C lowering, including inline traps |
| `direct-wasm` | `locals` | Declared locals excluding parameters |
| `direct-wasm` | `body_bytes` | Encoded local declarations and instructions through the final `end`, excluding the size prefix, signature and debug metadata |
| `native` | `allocs`, `arena_allocs`, `system_allocs` | Total or per-domain allocations across `main` and its callees |

Pair optimization checks with a control. In [digit-scan](../../tests/fixtures/codegen-budgets/digit-scan.crk)
the loop guard covers both reads at the current cursor. Advancing the cursor
invalidates that guard, so the control must retain a check. For size budgets,
[whitespace](../../tests/fixtures/codegen-budgets/whitespace.crk) pairs a
ceiling with assertions covering the byte domain.

## Measure a trusted fixture

```sh
python3 -m tools.checks.codegen_budgets tests/fixtures/codegen-budgets/digit-scan.crk
```

Measurement requires explicit paths. Static metrics only generate code.
Allocation directives require `function=main` and trigger a native build with
Clang and one run with empty stdin and a 30-second timeout. Only use them
with trusted code. Arena backing allocations count toward system allocations.
A growth operation counts as one allocation. See the
[allocation fixture](../../tests/fixtures/codegen-budgets/allocations.crk).

The [checker](../../tools/checks/codegen_budgets.py) reports each fixture and
line, backend, target, profile, specialization, limit, actual value and pass
status. Exit code 0 means all checks passed or listing succeeded. A missed
budget returns 1 with the measured rows. Invalid directives, missing metrics
and failed workloads return 2 with a diagnostic. Check the function and
control case before raising a limit.

Exit code 2 reports the whole collection in one run, one line per problem,
each starting with the fixture path and line.

```text
tests/fixtures/codegen-budgets/a.crk: line 3: malformed codegen budget
tests/fixtures/codegen-budgets/a.crk: line 5: duplicate budget for native main allocs
tests/fixtures/codegen-budgets/b.crk: native (hosted, native): line 2: function scan has 0 specializations in b.crk, expected one
```

The checker reads the directives of every listed fixture before it builds or
runs any of them, so a bad directive in the last fixture costs no
measurement. After that, a fixture that fails to measure no longer hides the
ones after it, and each backend lists all its unresolved functions and
missing metrics. No measured rows are printed with exit code 2.
