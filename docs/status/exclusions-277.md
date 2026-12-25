# Release exclusion review for #277

Later result: [#290](qualification-290.md) closed F23 on 2026-12-23.

**F23 remained open here.** This review covers the captured [#277](https://github.com/CristianNichifor/crank-lang/pull/277)
tree `48800e1424b3588283a5b351bec077988c770e98` only. No exclusions were approved.
The [full macOS run](https://github.com/CristianNichifor/crank-lang/actions/runs/51042949351)
lost both shards to cancellation. The [release gate](../design/full-language.md#4-release-evidence)
therefore lacks nine required scoped-team results and ordered-results corpus
coverage on macOS. Obtain both shards on the same candidate and repeat the
review. The missing jobs contribute **no rows** to the counts below.

## What the available receipts show

The [Windows matrix](https://github.com/CristianNichifor/crank-lang/actions/runs/51042944240)
and both Linux architectures supplied 424 unit exclusions across 12 jobs.
Of those, 386 have a passing case with the same module, class and test name
on another host. Such a match helps locate an implementation to compare.
It cannot establish the excluded host's behavior. A skipped required
operation still blocks release.

| Review group | Windows | Linux x64 | Linux ARM64 | Rows without another host pass |
| --- | ---: | ---: | ---: | ---: |
| Other host facilities | 160 | 21 | 21 | 8 |
| Opposite architecture or CPU feature | 0 | 1 | 1 | 0 |
| Wasmtime dependency | 72 | 0 | 0 | 0 |
| Other toolchain dependency | 50 | 22 | 22 | 9 |
| Measurement or harness | 6 | 6 | 6 | 18 |
| Declared Windows gaps with a reason | 27 | 0 | 0 | 2 |
| Untraced Windows failures | 6 | 0 | 0 | 0 |
| Windows directory tests with separate execution | 3 | 0 | 0 | 1 |
| Total | 324 | 50 | 50 | 38 |

## Cases requiring investigation

- Six Windows skips say only that the failure has yet to be traced.
  Reproduce both `MemoryLimitDifferential` cases and the excluded cases in
  `OptimizationHarnessTests`, `ResidentMeasurementTests`, `ReachedRuntimeTests`
  and `BundleReuseTests` without the entries in the
  [candidate skip list](https://github.com/CristianNichifor/crank-lang/blob/583d218e768bda135fb09f946b57a47e3700c005/tests/conftest.py).
  Their Linux passes cannot resolve those failures.
- Of 27 other Windows gaps, three `WasmErrorTests` still call for Windows
  toolchain verification. Test C exports with Node and Wasmtime on Windows.
  Review the remaining 24 against the specific platform operation, including
  ELF publication, linker selection, debug formats, symlinks, sanitizer
  support and POSIX process behavior. A test targeting a different ABI
  may still need a Windows counterpart.
- All 72 Windows Wasmtime dependency skips have another host pass. Check
  the advertised Windows operations against the release scope before
  deciding whether each needs a Windows run. Apply the same check to the
  missing compiler utilities and host facilities. In particular, a POSIX
  socket test alone cannot demonstrate Winsock progress.
- The [Windows directory grant step](https://github.com/CristianNichifor/crank-lang/actions/runs/51042944240/job/157609155500)
  builds the Node addon and runs the
  [six-case suite](https://github.com/CristianNichifor/crank-lang/blob/583d218e768bda135fb09f946b57a47e3700c005/tests/test_worker_grant_parity.py).
  The log at 11:36:02 UTC shows six successes and no skips. This provides
  separate same-host evidence for concurrent writes, directory operations
  and the held-directory identity and cursor test. The generic unit step
  skipped all three. Keep those rows and cite the separate log during review.

## Thirteen identities without a passing peer in the unit reports

These 38 rows overlap the groups above. The dedicated Windows directory
step accounts for the three held-directory identity rows across the hosts.
Two rows cover foreign symbol prefixes in `test_library_trap_reports`.
Three rows each cover the other eleven cases below.

- Check native Darwin execution for the generated bindings client and the
  Mach-O object and archive test. Check the target-dependent foreign symbol
  prefix separately.
- Locate dedicated evidence for the Valgrind fallback, real Wasmtime plan,
  hashed configuration ports, interop instruction cost and two native
  instruction profile cases. Linux denied access to hardware counters.
  Preserve the distinct counter names when reviewing cost reports.
- Exercise the GDB source-line test, LLD symlink invocation and SpiderMonkey
  host parity with their required tools, or document their scope exclusions.

## Reproduce the review

Use the [capture procedure](../design/full-language.md#ci-tree-check) first.
Keep the checker output even when it reports missing jobs. From the repository
root, run the following command against the original ZIPs.

```sh
python3 scripts/review_release_exclusions.py evidence.json reports > triage.json
```

The report preserves the checker's issues. It groups by host, reason and
suggested investigation, retaining each zero-based exclusion index and
case name. Job names link to artifact IDs and SHA-256 digests in `receipts`.
The script checks those digests and the exclusion inventory. It treats
the checker output as trusted input. Unknown reasons remain visible.
Only a unique reported pass on a different host counts as a comparison.
Linux subtest skips disqualify that pass. The report never writes
justifications. Review every row before supplying `--skip-review`.
