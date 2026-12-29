# Review a function's possible effects

Run this optional check from the checkout. It asks
[`crank effects`](../reference/function-effects.md#command) for a report
without running the program. It changes no language rule, permission or
compiler decision.

```sh
python3 -m tools.checks.effect_policy examples/comptime.crk --function main --deny io allocate
```

The example prints from `main`, so expect a finding for `io`. Use the
exact name from the report's `functions` table. Lowered names for imported
functions and generic instances can differ from their source names.
Choose one or more of `allocate`, `allocator_mutation`, `diverge`, `foreign`,
`io`, `mutable_state`, `release` and `trap`. Repeat `--deny` to combine lists.
These names select the corresponding `may_` flags, including effects
inherited from callees and cleanup.

| Exit | JSON status | Interpretation |
| --- | --- | --- |
| 0 | `no_match` | None of the selected flags was set. |
| 1 | `denied` | Review the possible effects and their witnesses in `matches`. |
| 2 | `unknown` | Analysis is incomplete. Unknown operations can set every flag, so this takes precedence over a finding. |
| 2 | No report | Check stderr for a compiler failure, bad option, missing name or incompatible report. |

The tool accepts version 3 reports and version 1 function summaries.
A match can describe a path that never runs. A missing match gives no
proof of purity, termination, safe optimization or permission compliance.
