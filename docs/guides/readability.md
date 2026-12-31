# Readability tasks for people and coding agents

The original [corpus](../../tests/fixtures/readability/) has six pairs. Each
`-edit` task starts with valid code. Each `-repair` task starts with a
compiler error. The two tasks in each row share a behavior contract.

| Pair | What the reader must preserve |
| --- | --- |
| `parsing` | Map overflow to a typed input error before supplying a fallback. |
| `borrowing` | Print the borrowed element before mutating its storage. |
| `output` | Return the specified status when the first write fails. |
| `cleanup` | Consume a file once, including after a short read. |
| `paired` | Use distinct file handles and buffers until the implicit joins. |
| `ownership` | Transfer a C handle across two files and release it once. |

A separate workflow suite exercises three more pairs. Each uses a fresh
starter and keeps its own task names and scoring sheet.

| Pair | What the reader must preserve |
| --- | --- |
| `offset` | Read a two-byte field at offset 2, then the first byte through the unchanged cursor. Reject a short packet before printing. |
| `lookup` | Accumulate repeated names in a map through a mutable entry and propagate insertion errors. |
| `field` | Borrow a bounded input prefix and report the byte length after the first equals sign. Distinguish an empty field from a missing delimiter. |

No trials are recorded here. Human comprehension and agent performance
are both **unknown**. Passing fixture checks says nothing about either.

For a standalone application task, use the [dispatch exercise](../../tests/fixtures/dispatch_exercise/README.md).
It combines generic slice inference, transfer of an owned manifest and a
line-ending bug. Keep its observations separate from both paired suites.

## Prepare a trial

Pin the Git commit, toolchain, task order and allowed context before starting.
Give the participant just the generated directory and the agreed tools.
Keep the [cases and scoring notes](../../tests/fixtures/readability/cases.json)
out of the participant’s workspace. They contain the fault, expected
diagnostic, input cases, output and one possible edit. Other correct
patches count equally.

```sh
python3 tests/fixtures/readability/prepare.py --help
python3 tests/fixtures/readability/prepare.py cleanup-repair ../trial-one
./crank check ../trial-one/main.crk --target native
```

Use a new directory for each task. The initial check is for the evaluator.
The first scored check follows the first submitted patch. For held-out
identifiers, pass `--rename trial_NAME` with a fresh lowercase word in
place of `NAME`. Record the replacement and use the same one for both
variants. Keep prompts, inputs and expected results fixed. Compare the
current idiom with a library-only alternative before proposing syntax.
Keep each alternative at a recorded revision or save its exact patch.

## Collect separate evidence

- **[Human sheet](../../tests/fixtures/readability/human.csv).** Use an anonymous
  participant ID, record experience and alternate which variant comes
  first across participants. Reverse task order for half the group. Record
  explanations before any feedback or reference patch.
- **[Agent sheet](../../tests/fixtures/readability/agent.csv).** Use a fresh
  session per task and variant. Pin the model revision, full prompt, context,
  permitted tools and retry budget. Alternate the order of variants.
  Record invented syntax verbatim. Keep transcripts under the session ID.

Copy one sheet per participant or model run and variant. Ask each reader
who owns the value, who can mutate it, where allocation or blocking can
occur, which error escapes and how long a view remains valid. Score each
answer as correct, incorrect, not applicable or unknown. Record the first
correct patch number starting at one, corrections after the first patch,
unrelated diagnostics and any behavior changes. Leave unobserved values
blank. Report completion and explanation accuracy separately for people
and agents, with denominators.

Count declarations, non-comment tokens and maximum block nesting in the
same affected functions before and after each change. Include new helpers
and count every changed file. A shorter edit that obscures a transfer,
changes a failure or reduces comprehension fails the comparison.

## Run a voluntary human session

Agree on the purpose, what will be kept, who can see it and when to
delete it. Ask for the participant's permission before recording anything.
Allow skipping tasks or stopping at any time. Use a private directory
outside the checkout. Keep names and contact details out of the sheets
and use broad experience bands if the participant agrees. Keep the
participant's random code available for withdrawing their sheets.

The [local evaluator](../../tests/fixtures/readability/evaluate.py) makes a
fresh directory containing a private `human.csv` sheet and a `reader`
folder. It copies the quick reference and, by default, the twelve original numbered starters.
Give the reader **only** the `reader` folder. Preparing it records no
responses and contacts no service.

Run from a clean checkout. The sheet records its full Git revision.
Record the compiler version, agreed resources and retry limit separately
for the whole session. Use the same policy for each variant.

```sh
tool=tests/fixtures/readability/evaluate.py
python3 "$tool" pack ../session-a --slot 1 --rename trial_cedar
```

For the six workflow tasks, prepare a separate session. The default packet
retains its original 01–12 order. Workflow numbering starts at 01 in its own
directory. Use the same suite for both members of a pair and score each suite
in a separate invocation, keeping its denominators independent.

```sh
python3 "$tool" pack ../workflows-a --suite workflows --slot 1 --rename trial_lime
```

Use the blank [human](../../tests/fixtures/readability/workflows-human.csv)
or [agent](../../tests/fixtures/readability/workflows-agent.csv) workflow
sheet for manual recording. Keep the [workflow answer key](../../tests/fixtures/readability/workflows.json)
out of the participant's directory.

For a single baseline use slots 1 and 3 alternately. For comparisons,
repeat the following four assignments in order. The library variant
requires its own prepared checkout with the same task contracts. The
slot labels the checkout and determines task order. It does not rewrite
the code into an alternative implementation.

| First slot | Second slot | Task order in both |
| --- | --- | --- |
| 1 current | 2 library | Forward |
| 2 library | 1 current | Forward |
| 3 current | 4 library | Reverse |
| 4 library | 3 current | Reverse |

For the first assignment, run the second command from the library
checkout, adjusting the paths to the private session directories.
`--paired` reuses the random ID and checks the order and held-out names.

```sh
python3 tests/fixtures/readability/evaluate.py pack ../session-b --slot 2 \
  --rename trial_cedar --paired ../session-a/human.csv
```

Before handing over each reader folder, run `verify` from the checkout
that prepared it. Use the same assignment options as `pack`, including
`--paired` on the second packet.

```sh
python3 tests/fixtures/readability/evaluate.py verify ../session-b --slot 2 \
  --rename trial_cedar --paired ../session-a/human.csv
```

To hand off a single archive, append `--reader-zip ../reader-b.zip` to
the verification command. Choose a new path outside the session. The ZIP
contains only the verified starter files and quick reference under
`reader/`. Keep the evaluator sheet and notes private.

Before sharing the ZIP, rerun the same verification with
`--check-reader-zip ../reader-b.zip` in place of the export option. This
checks the existing archive against the reproducible export without
rewriting it.

The evaluator regenerates the expected packet in a temporary directory.
It compares the blank sheet, revision, order, held-out names, paired ID
when supplied and every file in the reader folder. Extra files such as
grading notes also fail the check. Success is silent. The check never
runs the starter or changes the session. Use it before recording any
observations or allowing edits.

Read this prompt consistently before each task.

> You can stop or skip this task. Read the starter and prompt, then
> explain who owns the value, who can change it, where allocation or
> blocking can occur, which error escapes and how long a view remains
> valid. Say when a question does not apply. Submit your first edit
> before seeing a compiler message or a proposed solution.

### Record an observed task

Use one evaluator per sheet. Get permission before starting the timer.
Use the same clock and timing rules for every session. Start when the
participant sees the task. Record elapsed milliseconds at each submission,
pausing during evaluator checks and agreed breaks. Stop at the first
patch that meets the entire behavior contract, or the last submission if
the retry budget runs out. Exclude the starter's diagnostic.

Use `record` on the generated human sheet for either suite. Substitute
the observed task name, outcome and positive elapsed milliseconds.
Repeat `--check` once per submitted patch in order. Supply `ok` for
a passing compiler check, the first diagnostic code such as `E111`
for a rejection, or `error` for a rejection without a known code.
Do not include diagnostic text. This command shape covers two submissions.

```sh
python3 "$tool" record --consented "$sheet" "$task" --outcome "$outcome" \
  --elapsed-ms "$elapsed_ms" --check "$first_check" --check "$second_check"
```

- Use `complete` only after verifying behavior. The final check must pass.
- Use `incomplete` after an observed unsuccessful series. A patch can
  pass its compiler check and still produce the wrong result.
- Use `skipped` for an explicitly skipped task. Omit timing and check flags.
  Leave unobserved or unverified tasks blank.

The command records `outcome`, `elapsed_ms` and `checks`, and fills
`first_check_ok` and `first_correct_patch` from the series. It preserves
explanation grades and refuses to replace an existing outcome. It never
prompts the participant or runs a patch. Close any spreadsheet editor
before saving. Keep the updated sheet private.

### Score the human sheet

Keep the generated columns and order. The evaluator grades the explanation
against the task contract and checks each patch. For manual grading without
timing data, leave all three recording columns blank. The tool aggregates
these judgments. It does not execute submitted code.

| Column | Entry |
| --- | --- |
| `explanation_before_feedback` | `yes` or `no`. Leave all five grades blank unless this is `yes`. |
| `owner`, `mutation`, `allocation_or_blocking`, `error`, `view_lifetime` | `correct`, `incorrect`, `na` for not applicable, or `unknown`. |
| `first_check_ok` | `yes` or `no` for the first patch's compiler check. |
| `first_correct_patch` | First patch number meeting the whole contract, starting at 1. Enter `none` for an observed unsuccessful attempt series. Leave blank for skipped tasks or unverified behavior. |
| Corrections, unrelated diagnostics, behavior changes, changed files | Nonnegative counts. Record observed zeroes as `0`. |
| Declaration, token and nesting counts | Record both before and after for each measure or leave both blank. |

### Review a returned sheet

From the checkout that prepared the session, use the same assignment
options as `pack`. Include `--paired` for the second variant. Confirm
permission for every sheet supplied. The session directory needs only
`human.csv`. The evaluator never opens submitted programs.

```sh
python3 "$tool" audit --consented ../workflows-a --suite workflows --slot 1 --rename trial_lime
```

The check rejects inconsistent observations and a mismatch in revision,
suite, order, variant, held-out names or paired ID. Its private JSON lists
the total tasks, explicit skips, tasks with timings and fields
missing from each task. A recorded pre-feedback explanation calls for
five grades. Explicit `unknown` and `na` count as recorded. Manual scores
can omit timing. A skip needs no scores.

Review gaps against the original observations. Keep unobserved values
blank, including when someone stopped early. Gaps do not block scoring.
The check cannot verify a person's independence, consent or the behavior
of a patch. An empty gap list alone gives no evidence of comprehension.

### Check a group before scoring

For one suite and variant, list each consented session directory with
its planned slot. Use the same checkout and held-out name as for packing.

```sh
python3 "$tool" cohort --consented --coverage --suite workflows --rename trial_lime \
  --assignment 1 ../workflows-a --assignment 3 ../workflows-b
```

The evaluator audits each sheet and rejects repeated anonymous IDs or
mixed variants, even for blank sheets. The private report gives the number
of sheets in each task order and how many would contribute to `score`.
A recorded skip counts as an observation. It also totals skips and timed
tasks and counts sheets with gaps per task. Use `audit` for individual gaps.
A difference in participation between orders is worth reporting. Never
fill in missing observations to balance the counts. Check reader independence
separately. Different IDs alone cannot establish it.

Add `--coverage` to see how many distinct reader IDs would contribute to
each task and measure in an unpaired ranking before viewing success rates.
The counts include zeroes and groups below the ranking threshold. Keep
them private. Explicit skips appear separately. A first compiler check can
count even when behavior remains unverified. Only correct and incorrect
answers count toward a question. Use these counts to identify where the
planned reader threshold has yet to be met. Respect each reader’s decision
to skip and keep the original threshold.

### Check paired coverage before scoring

Audit each variant from its own checkout first. Supply the consented
sheets for both variants of one suite to count matched readers.

```sh
python3 "$tool" paired-coverage --consented \
  ../current-a/human.csv ../library-a/human.csv \
  ../current-b/human.csv ../library-b/human.csv
```

The private JSON gives one count per task and measure. Compare each count
with the reader threshold chosen for `rank --paired` (three by default).
Only readers with an observation for that measure on both variants count.
For example, someone who completed both tasks but skipped one explanation
can contribute to completion while leaving the question counts unchanged.
Missing pairs and skipped tasks contribute nothing. Mismatched task order
or held-out names within a pair fail validation. Keep counts private even
when they fall below the ranking threshold.

### Aggregate consented sheets

Once permission is confirmed, supply only the sheets covered by that
permission. Remove withdrawn sheets and regenerate any local report.
Never commit completed sheets, submissions or the report.

```sh
python3 tests/fixtures/readability/evaluate.py score --consented \
  ../session-a/human.csv ../session-b/human.csv > ../human-results.json
```

The JSON groups participants and task results by variant and records
the revision. Duplicate sheets for a participant and variant, conflicting
revisions within a variant, and agent sheets are rejected. Only include
both sheets of each pair for a paired comparison. The summaries describe
each variant separately and do not estimate a causal effect.

Each rate includes its numerator and observed denominator. A correct
first patch and eventual completion use observed task outcomes. First
check success uses observed first checks. Question accuracy uses only
correct and incorrect answers. Unknown and not applicable counts are
separate. Measures give totals and observation counts. Zero observations
give a null rate. A run with only blank packets gives this result.

```json
{"status": "unknown", "variants": {}}
```

Where recordings exist, `measures.trial` reports median elapsed
milliseconds and observation counts separately for complete and incomplete
tasks, both overall and per task. The failed-check rate counts rejected
patches across all attempts. The diagnostic histogram counts the first
error per rejected patch. A sheet with only skips counts toward participation
and the skip total. Both scoring and ranking exclude skipped tasks from
all other measures even if the evaluator recorded an explanation before
the reader declined. Earlier human sheets still contribute to their
original measures and never supply inferred timings. A median based on
one observation reveals that duration.

The report omits IDs, experience and notes. A very small group can
still reveal an individual's results. Review group sizes and consent
before sharing any totals.

### Rank tasks across readers

Use `rank` to identify tasks worth reviewing. Choose the reader threshold
before inspecting outcomes. Pass only consented sheets from one suite.
Keep one anonymous ID per reader, using `pack --paired` to reuse it for
the second variant. A copied sheet cannot count twice. The tool cannot
recognize the same person under different IDs.

```sh
python3 tests/fixtures/readability/evaluate.py rank --consented \
  --minimum-readers 3 ../session-a/human.csv ../session-b/human.csv \
  ../session-c/human.csv > ../task-rankings.json
```

The report orders each variant's tasks by lowest observed success rate
first, separately for completion, first correct patch, first compiler
check and each explanation question. Tied rates share a rank and retain
the corpus order. Each rate gives its numerator and denominator. A reader
contributes at most once to each rate, regardless of retries. Skips,
blank observations and ungraded answers never count as failures.

Add `--paired` and supply both variants' sheets to compare the same
readers on each task and measure. A reader with a completion outcome for
both variants but a first compiler check for only one contributes to the
paired completion rates alone for those two measures. Reader groups can
differ across tasks. The figures describe the observed group only.

The default minimum is three distinct readers per rate. The lowest
permitted minimum is two. Rates below the threshold disappear entirely.
If no rate qualifies, the status is `insufficient`. The `contributors`
count covers only readers included in at least one reported rate and
counts a reader across variants once. The ranking omits identifiers,
notes, timings, diagnostic codes and individual grades. Keep it private.
Small groups or comparisons between overlapping reports can still
reveal individual outcomes.

### Compare each reader's paired outcomes

Equal paired rates can hide readers who succeeded on opposite variants.
Use `paired-outcomes` with the same consented sheets and reader threshold
as `rank --paired` to count agreement within each reader.

```sh
python3 "$tool" paired-outcomes --consented --minimum-readers 3 \
  ../current-a/human.csv ../library-a/human.csv \
  ../current-b/human.csv ../library-b/human.csv \
  ../current-c/human.csv ../library-c/human.csv > ../paired-outcomes.json
```

For each task and measure, `observed` is the number of matched readers.
`both`, `current_only`, `library_only` and `neither` count where those
readers succeeded and add up to `observed`. Skips, blanks and ungraded
answers remove a reader from that measure. Measures below the threshold
are omitted, and the status is `insufficient` when none qualifies.

The counts describe these readers only. They include no significance test
and do not separate a variant's effect from practice on the first one.
Unanimous counts reveal every contributing reader's result, and a single
reader in a group may be recognizable. Keep the report private.

## Check the key

`python3 -m unittest tests.test_readability` checks the task inventory,
the first rejection code and the example edits. It exercises the five
portable pairs through the interpreter, including a failed output write
and temporary input files. The workflow suite checks starters, reference
edits and repairs with held-out identifiers against eleven cases. These
include missing files, truncated headers, a delimiter past the read bound,
repeated keys and a multibyte value. This does not measure physical parallelism.

With Clang, the same suite builds private copies of the ownership answer
key using the held-out name `trial_ash`. The edit passes the handle
directly. The repair keeps the intermediate owner. A [C test allocator](../../tests/fixtures/readability/allocator.c)
replaces just the two allocation imports in each copy. Its trace checks
the actual pointer and release count independently of the program's
printed output. The tests cover success, a null first allocation and
an additional early return when a second allocation fails with the first
handle still live. The latter case is a regression test outside the trial.

These native checks run only on repository fixtures. The preparation
tool omits the allocator and the evaluator never builds participant code.
On hosts without Clang the native tests skip and the static checks still run.
