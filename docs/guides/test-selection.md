# Measure test selection across edits

`crank test` can predict which interpreter tests an edit affects. Every
test still runs. This experiment measures missed failures and the number
of tests that could potentially be omitted. It adds analysis work to the
ordinary test run.

Choose a new report filename and reuse it for the same entry on each run.

```sh
./crank test tests/pass/shift-width.crk --selection-shadow shift-report.json
./crank test tests/pass/shift-width.crk --selection-shadow shift-report.json
```

On an unchanged checkout the first run predicts the one test, the second
predicts none, and both print its passing result. Editing a number in an
assertion changes the prediction again. Reverting an edit compares against
the immediately preceding report.

The option requires an unfiltered interpreter run on a source file. Leave
out `--docs`, `--filter` and coverage options. You can use `--json` for the
usual test results. The separate report is written after execution, including
when a test fails. A compilation failure produces no new prediction.

## Reading the JSON report

| Field | Meaning |
| --- | --- |
| `format`, `backend`, `entry` | `crank.test-selection-shadow.v1`, `interpreter` and the resolved source path |
| `mode`, `reason` | `all` for a conservative full selection, or `affected` with `compare` for a comparison against the preceding run |
| `selected`, `executed` | Predicted names and actual names in declaration order. An empty prediction still executes every test. |
| `failed`, `missed_failures` | Actual interpreter failure lines and those the prediction missed. Investigate every miss, even if the previous run passed. |
| `context` | Fingerprint of the Python compiler, driver, runtime, platform, execution limits, lock, module names, closure environment mappings, record and context definitions |
| `tests` | One row per test with its zero-based `index`, `name`, lowered function `dependencies`, transitive `digest`, position-independent `shape`, `always` reasons and selection `reason`. A `changed` row can also carry `change`. |
| `report_digest` | Checksum of the other report fields |

A cold run, a previous failure, a changed context or a changed test inventory
selects everything. The corresponding reasons are `cold`, `previous-failure`,
`context` and `inventory`. Foreign providers give `foreign`. Imported summaries,
incomplete closure environment tables, missing closure constructors or bodies,
task owners missing from the function table and unrepresentable IR give `unsupported`.
If the interpreter rejects a program before execution there is no report.
When analysis is unavailable the context and row digests are null.

For comparable runs the analysis follows calls, function references and
implicit cleanup through the lowered program. It fingerprints each test and
every function it reaches. Tests with shared dependencies can reuse the
encoded fingerprints within one invocation. A new run recomputes them
from the current program. A changed body or dependency gives `changed`.
Source locations count, so moving a declaration can also select a test.
A test with host effects, unknown operations, indirect calls or an unreadable
constant table in either snapshot gets `external` and stays selected. Only
`unchanged` predicts omission. A clean comparison is evidence about that
particular run. It cannot prove that skipping tests would be safe.

## Moved declarations

Editing one test often shifts the tests declared below it. A test with task
or closure dependencies tends to be edited often, and each edit used to make
its pure neighbours look the same as tests with a real change. A `changed`
row now has a `change` field that separates the two cases.

| `change` | Meaning |
| --- | --- |
| `moved` | Only lines, columns or offsets differ in the test and the functions it reaches |
| `edited` | Content, a constant table value or a file name differs |

Both values keep the test selected, and every test still runs. Traps and
failure lines report positions, so a moved test is not predicted as
omittable. The label is missing when the preceding report was written
without `shape`, and on rows with any other reason. The
[regression test](../../tests/test_selection_shadow_positions.py) checks a pure test beside
a task caller and a closure caller.

## Constant tables

A test that reads a constant array, record or enum is compared by the
contents of that constant. The function fingerprint includes its name, type
and every folded integer, boolean, string and nested value. Editing one value
gives `changed` for the tests that reach a read of the table. Other tests can
receive `unchanged` if their source locations stay the same.

If a table read has no matching table, or a table holds a value of another
kind, its caller gets `static-table` in its `always` list and stays selected.
The [regression test](../../tests/test_selection_static_tables.py) checks both cases and
confirms that every test executes after each table edit.

## Escaping closures and tasks

A test that reaches a generated closure constructor, lifted body, entry
adapter or dispatcher gets `closure` in its `always` list. This includes
dispatchers narrowed to one target. The analysis keeps the caller selected
while unrelated tests can receive `unchanged`. A change to a capture layout
or to the mapping between signatures and environments resets the context
for every test.

The [CLI regression](../../tests/test_selection_shadow_cli.py) checks this
distinction with both [copied captures](../../examples/closures-escaping.crk)
and [moved buffers](../../examples/closures-escaping-move.crk). On a second
unchanged run, only the caller is predicted and both tests execute.

The analysis follows lowered worker calls. A test that can reach a function
with a spawn gets `task` in its `always` list and stays selected. A separate
test can still receive `unchanged`. After removing the last reachable spawn,
the old snapshot keeps the caller selected for one more comparison.

## Changes in imported modules

The [interpreter CLI regression](../../tests/test_selection_shadow_cli.py)
uses two tests. One calls a function in a module that imports a second
module. The other has no dependency on either module. It checks the
following sequence while both tests run on every row.

| Change to the second module | Expected selection | Observed outcome required by the test |
| --- | --- | --- |
| First run | Both | Both pass |
| No change | Neither | Both pass |
| Change a return value | Caller only | Both pass |
| Restore the original value | Caller only | Both pass |
| Change the value to break the assertion | Caller only | Caller fails, independent test passes |
| Repair the assertion input | Both after the previous failure | Both pass |
| No further changes | Neither | Both pass |

Every step checks for an empty `missed_failures` list, including the
intentional failure.

## Compare saved reports

Each run replaces the active report, so copy it to a new name after every
edit. Pass the copies to the summary tool in any order:

```sh
python3 tools/bench/selection_shadow_summary.py edit-1.json edit-2.json
```

The tool only reads the files. It does not run, select or skip tests. The
table has one row per report. Add `--json` for the same counts with per-report
details.

| Count | Meaning |
| --- | --- |
| `executed` | Tests that ran |
| `retained`, `omittable` | Tests the prediction kept, and those marked `unchanged` |
| `failed`, `missed` | Failures, and those the prediction did not cover |
| `retained_failures`, `retained_passes` | Kept tests that failed or passed |
| `retained_by_reason`, `external_causes` | Why tests were kept. One test can have several external causes. `previous-snapshot` means only the older report had one. |

In JSON, `all` totals every report and `compared` totals only those with the
reason `compare`. Use `compared` to judge the prediction. Cold runs and other
full selections keep every test, so they would hide its cost and its misses.
If no test failed in a compared run, the summary says that the reports give
no evidence about misses.

The exit status is 0 without a miss, 1 if any report has one and 2 for a
damaged or inconsistent report or a file given twice. Identical copies under
different names count as separate runs.

## Keeping evidence

Use an existing directory with hard-link support and one writer per report.
The command refuses symbolic links, unrelated files, damaged reports and
reports for another entry. It stages the new JSON before replacing a valid
report. Before replacement it checks the original bytes again, so even a
formatting-only edit during comparison can stop publication. Keep copies
outside the active path to compare a series of edits.
The report includes local paths, test names and failure messages.
