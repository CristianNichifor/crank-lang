# Linked saves through client exit

## Binding import after #588

[Hosted run 53241510378](https://github.com/CristianNichifor/crank-lang/actions/runs/53241510378)
compared #587 (`5965c4b33`) with #588 (`76cfff651`) on Linux x64
(Xeon 6975P-C) and ARM64 (Neoverse N2). Both hosts used Python 3.14.0
and Clang 18.1.3. In the [separate probe](#replaying-and-extending-the-measurement),
importing the generated binding accounted for 81.2–81.9% of each
x64 client's elapsed time and 80.3–80.6% on ARM64. Each range covers
six clients per host across both lowerings of the base, candidate and
independent control.

| Host | Startup, ms | Binding import, ms | Export call, µs | Print through exit, ms |
| --- | ---: | ---: | ---: | ---: |
| x64 | 11.91–12.68 | 72.89–74.21 | 7.00–7.51 | 4.26–4.73 |
| ARM64 | 13.68–13.98 | 80.83–81.46 | 7.69–37.99 | 5.70–6.04 |

The ordinary interleaved comparison still ran twelve timed saves per
case and lowering. All paired median candidate/base ratios through exit
fell inside their control ranges. The following candidate medians in
milliseconds use incremental lowering. Launch to exit is measured within
each save. The foreign client executes directly without importing Python.

| Host | Edit | Save to publication | Launch to exit | Save to exit |
| --- | --- | ---: | ---: | ---: |
| x64 | Shared comment | 40.41 | 90.95 | 131.54 |
| x64 | Shared body | 96.54 | 90.87 | 187.43 |
| x64 | Foreign object | 66.59 | 0.37 | 67.19 |
| x64 | Foreign body | 94.94 | 0.37 | 95.51 |
| ARM64 | Shared comment | 46.76 | 100.68 | 147.87 |
| ARM64 | Shared body | 113.48 | 100.44 | 214.04 |
| ARM64 | Foreign object | 77.41 | 0.46 | 78.24 |
| ARM64 | Foreign body | 116.59 | 0.47 | 117.40 |

### Follow-up for generated bindings

The import interval includes Python dependencies, library loading and
wrapper setup. A Python 3.14 import trace with `-I -B` showed that
`pathlib` pulled in `glob`, `re` and `enum` just to find the adjacent
image. The [binding generator](../../crank_lang/frontend/export_surface.py)
now uses `os.path` for that lookup. It still resolves the binding path,
checks the same library names in order and loads the library at import.
[Focused checks](../../tests/test_python_binding.py) cover this lookup
and the existing Python name for an export called `Path`.

The #588 run predates this change. Repeat the linked comparison on
both hosts with the same fresh client process and verified call. Check
the import interval alongside timed launch-to-exit and save-to-exit
ratios for the shared workloads. The foreign workloads remain a control
for changes outside Python import.

## Linked saves after #583

[Hosted run 53228840452](https://github.com/CristianNichifor/crank-lang/actions/runs/53228840452)
compared #582 (`144607043`) with #583 (`7f2d06f09`) on Linux x64
(Xeon Platinum 8573C) and ARM64 (Neoverse N2). Both used Python 3.14.0
and Clang 18.1.3. These small linked saves show no clear end-to-end
improvement from reusing C type declarations. Across both hosts and both
lowerings, every paired median candidate/base time through exit fell
inside its independent control/candidate range.

## Incremental lowering

Each row covers twelve timed edits after an untimed seed. Times are in
milliseconds. Publication and exit are measured from the save. The ratio
is the median of candidate/base ratios for matching edits. The range
compares a second independent run of the candidate with the first.

| Host | Edit | Candidate publication | Base exit | Candidate exit | Ratio | Control range |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| x64 | Shared comment | 44.00 | 145.57 | 146.73 | 1.004 | 0.889–1.016 |
| x64 | Shared body | 102.39 | 203.21 | 204.92 | 1.011 | 0.873–2.641 |
| x64 | Foreign object | 68.45 | 70.24 | 69.03 | 0.994 | 0.832–1.143 |
| x64 | Foreign body | 97.87 | 100.28 | 98.43 | 0.989 | 0.953–1.155 |
| ARM64 | Shared comment | 46.24 | 147.63 | 147.73 | 1.003 | 0.981–1.023 |
| ARM64 | Shared body | 112.28 | 212.64 | 213.35 | 1.003 | 0.980–1.042 |
| ARM64 | Foreign object | 76.22 | 76.27 | 76.99 | 1.004 | 0.994–1.029 |
| ARM64 | Foreign body | 115.33 | 115.31 | 116.09 | 1.001 | 0.981–1.030 |

## Where the time went

The following candidate medians subtract milestones within each save.
Each cell gives fresh / incremental lowering. Both arms use a warm
watch. The last column counts generated objects reused per save in
either arm. Compilation of the replacement foreign object precedes
the clock.

| Host | Edit | C emission to publication, ms | Publication to launch, ms | Launch to exit, ms | Reused |
| --- | --- | ---: | ---: | ---: | ---: |
| x64 | Shared comment | 36.05 / 37.13 | 0.24 / 0.25 | 102.43 / 102.48 | 3 of 3 |
| x64 | Shared body | 93.07 / 95.45 | 0.22 / 0.23 | 102.13 / 102.15 | 2 of 3 |
| x64 | Foreign object | 62.91 / 62.83 | 0.21 / 0.20 | 0.36 / 0.38 | 4 of 4 |
| x64 | Foreign body | 93.34 / 91.28 | 0.20 / 0.20 | 0.36 / 0.36 | 3 of 4 |
| ARM64 | Shared comment | 38.87 / 38.96 | 0.35 / 0.36 | 100.61 / 100.83 | 3 of 3 |
| ARM64 | Shared body | 105.09 / 105.20 | 0.36 / 0.36 | 100.34 / 100.67 | 2 of 3 |
| ARM64 | Foreign object | 70.22 / 70.51 | 0.34 / 0.34 | 0.44 / 0.43 | 4 of 4 |
| ARM64 | Foreign body | 107.94 / 108.06 | 0.33 / 0.34 | 0.44 / 0.43 | 3 of 4 |

The launcher records when the parent regains control after creating
the client. The shared client starts a fresh Python interpreter, imports
the generated binding, loads the library, calls its export and prints
the result. The foreign client runs the executable directly. The shared
client spent roughly 100–103 ms between launch and verified exit. The
archived clocks cannot separate startup, import, call and shutdown.
Likewise, C emission to publication includes object work, linking when
needed and installation. Optimizing the linker alone on these numbers
would require guessing its share.

## Replaying and extending the measurement

Follow the [linked save procedure](build-watch.md#linked-saves-through-client-launch)
and read each host's artifact with
`python tools/bench/watch_pairs.py --read linked-pairs.json`. The reader
checks the matching source edits, provider identity, ordered milestones,
object counts and public artifact digests. The live harness additionally
compares emitted C, diagnostics and the actual client results before
accepting a pair.

Version 2 runs one additional instrumented Python client per worker
and lowering on the final shared body image after all timed saves.
It records process startup through Python path setup, binding import
including library load, the first export call, then printing through
observed exit. Each probe must return the expected value. This separate
execution leaves the original launch and exit clocks intact. It can
identify where to sample next, but one probe cannot establish a speedup.
The archived #583 reports use version 1 and have no such probe.
