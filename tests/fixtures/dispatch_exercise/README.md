# Dispatch exercise for independent developers

This is a standalone maintenance task. Keep results separate from the
[paired studies](../../../docs/guides/readability.md). The reference and
starter are tested automatically. Human completion and comprehension
remain unknown.

## Prepare a private session

Agree on the purpose, tools, retry limit, who can see any records, and a
deletion date before starting. Participation is voluntary. Allow the
reader to skip questions, stop or withdraw using a random session code.
Get consent before recording any observation. Collect no identifying
information. Do not retain source, transcripts or timings without
separate permission. Keep records outside the repository and delete
them on withdrawal or the agreed date.

From the checkout, pin the commit and compiler version. Choose a fresh
destination under a private directory outside the checkout.

```sh
python3 tests/fixtures/dispatch_exercise/prepare.py ../dispatch-reader
```

Give each developer only the generated folder and access to the matching
compiler on PATH. Work independently. Keep this key and the tests below
out of view. Do not coach the reader. A reader who has seen the solution
can practise, but exclude that session from first-use results.

## Score the task

Let the reader run the checks in TASK.md. The initial broken check does
not count as a patch. Record whether the first submitted patch passes,
then the number of the first passing patch within the agreed limit.
Accept equivalent repairs. A pass requires all of the following.

- The checker and all three unchanged interpreter tests pass.
- The program exits successfully and prints exactly one line matching
  each case below. Escapes denote input bytes. Use `printf 'A\rA\nA' | crank run main.crk --backend interpreter` for the fourth case.
- Review confirms the original signatures, one generic implementation,
  preservation of every route in order, one transfer to the reporter,
  no extra route copy and propagation of input and allocation errors.

| Input | Output before newline |
| --- | --- |
| empty | `parcels 0 batches 0` |
| `\r\n\r` | `parcels 0 batches 0` |
| `AA\r\nABBBA` | `parcels 7 batches 3` |
| `A\rA\nA` | `parcels 3 batches 1` |
| `A A` | `parcels 3 batches 3` |

Before giving feedback, score each explanation separately as correct,
incorrect or unobserved. E360 concerns inference of T from a slice.
Passing a view or specifying u8 supplies the missing type. E160 concerns
the explicit transfer of the manifest and its owned buffer from the
caller to the reporter. Allocation failure propagates through `try`
before a report can be printed. Keep missing observations unknown.
Report completion and each explanation with their own denominators.

## Recheck the fixture

Run these commands from the repository root on the supplied key only.
The Python test checks the starter diagnostics, the remaining CR bug after
both compile repairs and seven reference inputs, including raw bytes.

```sh
d=tests/fixtures/dispatch_exercise
./crank fmt --check "$d/reference.crk"
./crank check "$d/reference.crk"
./crank test "$d/reference.crk" --backend interpreter
python3 -m unittest tests.test_dispatch_exercise
```
