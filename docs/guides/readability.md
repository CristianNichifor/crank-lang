# Readability tasks for people and coding agents

The [corpus](../../tests/fixtures/readability/) has six pairs. Each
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

No trials are recorded here. Human comprehension and agent performance
are both **unknown**. Passing fixture checks says nothing about either.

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

## Check the key

`python3 -m unittest tests.test_readability` checks the task inventory,
the first rejection code and the example edits. It exercises the five
portable pairs through the interpreter, including a failed output write
and temporary input files. This does not measure physical parallelism.
For the C pair the suite checks types and ownership only. On a native
host with Clang, link the example with `--link-library c` and compare
its output with the success case. Record the null-allocation path as
unknown unless tested with a controlled failing allocator.
