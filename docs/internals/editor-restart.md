# Reusing editor summaries after a restart

**Trial only.** The [offline adapter](../../tools/bench/editor_restart.py)
saves checked interfaces, declaration headers and resolved occurrences
for a checked project. Only the [restart replay](../../tools/bench/profile_lsp_restart.py)
installs the adapter. Ordinary `crank lsp` sessions do not read or write it.

## Repeat on the merged #596 revision

[Both Linux hosts](https://github.com/CristianNichifor/crank-lang/actions/runs/53268031687)
ran `b0c288a1a`. All 72 unchanged restart and repeat sessions restored
the saved project. After one private change, all 18 strict attempts missed
and all 18 partial attempts rechecked the provider and importer. Times
are medians in milliseconds. The first three measurements use six rounds
with the same files at startup. The remaining three use three rounds with
a change on disk before startup.

| Host | Project | Ordinary open | Restored open | Undo after restore | Changed ordinary open | Partial open | Partial through navigation |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| ARM64 | Formatter | 1660.7 | 204.6 | 23.6 | 1641.8 | 295.4 | 371.9 |
| ARM64 | Build tool | 1270.9 | 212.6 | 60.9 | 1271.8 | 469.4 | 574.4 |
| ARM64 | KV | 762.3 | 163.1 | 33.2 | 750.8 | 298.1 | 371.6 |
| x64 | Formatter | 2186.4 | 248.1 | 27.2 | 2223.1 | 358.8 | 442.7 |
| x64 | Build tool | 1658.9 | 262.7 | 81.3 | 1645.6 | 574.7 | 694.8 |
| x64 | KV | 967.7 | 194.9 | 40.3 | 963.0 | 367.2 | 448.8 |

Unchanged restarts met the 500 ms opening goal on both hosts. The x64
build tool missed 75 ms for undo and 500 ms for partial opening. Its
ordinary undo also exceeded 75 ms. The two build tool partial medians
through navigation exceeded 500 ms. Keep these stages separate when
deciding whether to expand the trial.

## Hosted partial restart results

[PR #592, run 53252866451](https://github.com/CristianNichifor/crank-lang/actions/runs/53252866451)
tested `770f654a5` with Python 3.14.0 on an Intel Xeon Platinum 8573C
and ARM Neoverse-N2. Across both hosts, all 18 partial sessions matched
the fresh oracle after a private literal changed and the target moved
one line. Each rechecked only the provider and `main.crk`. Formatter and
Build tool reused 44 of 46 modules and KV reused 29 of 31. All 18 strict
cache attempts rejected the stale record and rechecked the full graph.

These are medians in milliseconds over three rotations per project and
host. Each server opened the entry and the changed file, then requested
definition and references before any further edit. Validation includes
the two fresh checks and is part of partial opening. The final column is
the median of opening plus navigation within each process.

| Host | Project | Ordinary open | Strict fallback open | Partial open | Validation | Partial navigation | Partial through navigation |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | Formatter | 1656.3 | 1704.2 | 276.9 | 154.8 | 67.4 | 344.3 |
| x64 | Build tool | 1262.4 | 1359.2 | 440.1 | 309.8 | 92.9 | 532.9 |
| x64 | KV | 739.5 | 800.7 | 286.0 | 194.3 | 66.5 | 352.5 |
| ARM64 | Formatter | 1571.6 | 1613.3 | 290.4 | 156.4 | 73.3 | 363.7 |
| ARM64 | Build tool | 1215.1 | 1317.8 | 445.4 | 304.0 | 95.2 | 539.5 |
| ARM64 | KV | 734.7 | 809.2 | 288.8 | 190.3 | 69.4 | 359.0 |

Partial opening medians improved by 2.54–5.98× over ordinary opening.
The slowest partial opening took 449.0 ms and the slowest navigation
pair took 97.6 ms. Build tool has the least room under the 500 ms opening
target. Its median through navigation exceeded 530 ms on both hosts.
The next trial records exclusive `module_check_ms` per file within
validation, subtracting nested provider checks from the entry interval.
This distinguishes time spent in the importer and provider from discovery
and other validation before considering a narrower recheck.

On unchanged projects in this run, all 72 timed readers hit with zero
opening rechecks. Maxima were 212.6 ms opening, 89.2 ms navigation and
62.0 ms undo. The unchanged-project protocol edits the import after
opening, so its through-navigation total also includes that edit.
Neither protocol establishes performance for a changed public interface,
multiple edits or a shared provider.

## Earlier exact restart results

[PR #586, run 53233254330](https://github.com/CristianNichifor/crank-lang/actions/runs/53233254330)
tested `2047b8a8b` with Python 3.14.0 on AMD EPYC 9V45 and ARM Neoverse-V3.
All 72 timed readers hit, matched fresh answers and rechecked zero modules
on opening. Times below are medians in milliseconds over six sessions per
arm, three in each navigation order. Opening includes full diagnostics for
both files. Write is the cost of synchronous publication within the empty
opening. Through navigation includes opening, the first edit and both
lookups on the same server.

| Host | Project | Ordinary open | Empty open | Write | Restart open | Control open | Restart navigation | Through navigation | Restart undo |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | Formatter | 1615.5 | 1705.2 | 101.6 | 169.7 | 171.8 | 48.9 | 242.8 | 20.5 |
| x64 | Build tool | 1141.5 | 1280.8 | 86.2 | 175.0 | 180.0 | 71.1 | 310.4 | 52.7 |
| x64 | KV | 706.9 | 789.4 | 67.1 | 142.9 | 141.2 | 50.9 | 234.6 | 30.3 |
| ARM64 | Formatter | 1005.3 | 1075.7 | 70.9 | 135.9 | 136.4 | 35.5 | 188.7 | 14.8 |
| ARM64 | Build tool | 778.9 | 860.5 | 61.5 | 137.1 | 137.1 | 49.7 | 228.1 | 37.0 |
| ARM64 | KV | 462.0 | 519.2 | 46.0 | 105.6 | 105.9 | 34.3 | 167.1 | 19.9 |

The slowest timed reader opened in 195.3 ms. Maxima across the same
readers were 75.4 ms for navigation and 57.9 ms for undo. Uncached
openings and the added cost of writing a record remain separate concerns.

### First navigation after an edit

[PR #580, corrected run 53218714490](https://github.com/CristianNichifor/crank-lang/actions/runs/53218714490)
had four reader sessions above 200 ms, all definition-first on the ARM64
Build tool. The hosts changed between runs. Compare arms within #586
to isolate the effect of request order. Cells below give ordinary /
restart / control medians in milliseconds.

| Host | Project | Definition first | References first |
| --- | --- | --- | --- |
| x64 | Formatter | 84.2 / 48.3 / 51.0 | 47.6 / 49.6 / 48.6 |
| x64 | Build tool | 134.5 / 69.2 / 71.9 | 67.4 / 71.2 / 71.9 |
| x64 | KV | 86.7 / 50.8 / 50.1 | 46.5 / 51.1 / 51.1 |
| ARM64 | Formatter | 56.2 / 35.3 / 35.5 | 35.5 / 35.5 / 35.4 |
| ARM64 | Build tool | 92.2 / 49.6 / 49.5 | 46.8 / 49.8 / 49.9 |
| ARM64 | KV | 59.0 / 34.4 / 34.5 | 31.8 / 34.3 / 34.6 |

Separate fresh-process traces showed one entry recheck during each
ordinary definition-first lookup and zero during the restored definition.
The adapter uses the existing index join when the editor has retained
the inputs to relocate a private edit. The references query still caused
nine index rechecks for Build tool and two for KV in both arms. Formatter
had none. The traces are excluded from the timed samples.

## Trial for one file changed while the editor was closed

The private replay tests a single edited `project:` dependency beside the
entry, used directly and exclusively by that importer. The separate
`partial` arm runs live discovery, drops both stored interfaces, checks
the provider and entry from source and uses their new navigation
captures. All retained spans must belong to unchanged sources. The
provider must still offer the same declarations, and the graph, file
slots, remaining digests, permissions and pins must still match. Any
ambiguity or a failed check discards the candidate. The ordinary and
exact-cache arms keep their existing behavior.

The [separate parity check](../../tests/test_lsp_restart_stdio.py) changes
two independent providers with identically named functions at matching
offsets. Each target moves to a different line. It compares definitions,
references and diagnostics with fresh analysis, then undoes the two edits
one at a time. Every changed provider must be a direct sibling imported
only by the entry. They may share unchanged dependencies. Editing a shared
dependency, changing any provider's interface or linking edited providers
to each other forces a fresh opening. Selective reuse requires every
changed provider to qualify. Otherwise the trial rechecks the entry as
well or falls back. The timed replay below still changes only one file.

After the unchanged-project timings and profiles, `--profile-navigation`
changes one private literal on disk and adds a leading newline to move
the definition. A fresh whole-program oracle must agree with and without
the dependency open, and must see the moved target. The `private_edit`
artifact records four rotations of ordinary opening, exact-cache
fallback, partial reuse and selective reuse. Each fresh process opens both files then
requests definition and references before any in-session edit. An exact
hit on stale data fails the replay. The `partial` comparison rechecks both
the provider and `main.crk`. The `selective` comparison can recheck just
the provider when it only supplies plain functions, the importer's saved
declarations and diagnostics do not depend on edited tokens, and the
ordinary module validation accepts the importer. Direct calls must still
resolve to the same signatures. The adapter updates definition spans
using the checked provider. Other changed-file spans invalidate reuse.
Both comparisons require at least one reused module and the same module
count and record size as the final unchanged seed. The report counts
provider-only checks separately from two-module checks.
Every fallback remains in the timings. The replay verifies seed bytes
after each process and restores the copied dependency afterward.

## Why keep the navigation data?

The [#571 x64 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53188983007)
used Python 3.14.0 on an AMD EPYC 9V74. These are candidate medians in
milliseconds from the six rounds in `editor-pairs.json`. The amount to
remove is the opening median minus the 500 ms target.

| Project | Entry | Open import | Combined opening | Amount to remove | First navigation | Undo |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1705.5 | 17.6 | 1723.4 | 1223.4 | 51.9 | 21.0 |
| Build tool | 1361.7 | 37.0 | 1399.6 | 899.6 | 71.8 | 58.8 |
| KV | 795.5 | 19.9 | 815.0 | 315.0 | 49.7 | 31.0 |

The medians need not add. Even removing the second open entirely would
leave every entry above target. The separate `opener.json` replay opens
the same two files, edits a dependency, then requests a definition and
references. It compares ordinary analysis with the initial module store
disabled against the current store with captured occurrences. Each cell
below gives the number of module index rechecks and the time inside those
rechecks in milliseconds for the definition request.

| Project | #568 disabled | #568 enabled | #571 disabled | #571 enabled |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 46 / 537.9 | 1 / 24.4 | 46 / 653.9 | 1 / 32.0 |
| Build tool | 46 / 415.8 | 1 / 67.9 | 46 / 523.5 | 1 / 92.1 |
| KV | 31 / 293.3 | 1 / 38.8 | 31 / 366.4 | 1 / 50.0 |

The [#568 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53178067202)
used an EPYC 9V45. These are single observations per arm and host. Neither
arm read a persistent editor cache. They show the cost at risk if the
server defers indexing until navigation. They cannot predict restart time.

## First implementation boundary

1. Keep the existing initial-entry eligibility and ordinary fallback in
   [Server._update_diagnostics](../../crank_lang/tooling/lsp_server.py).
   For the trial, write only after a successful initial opening with no
   diagnostics, no pending cancellation and every module captured. Require
   all open documents to match their files exactly, including newlines.
   Keep the cache in a private per-user trial directory. Skip unsaved
   overlays, failed checks, whole-program fallbacks and partial captures.
2. Use one atomically replaced, user-sealed JSON record in a private
   trial directory. Cap it at 16 MiB including the seal, 256 modules,
   100,000 entries per module table and 250,000 occurrence and closure
   spans in total. Check size and seal before parsing. Reuse the
   [module cache](../../crank_lang/incremental/module_cache.py) vocabulary
   of fixed data tags, with bounded references. Pin the schema, compiler,
   trial adapter, Python identity, canonical entry, ordered file slots,
   stable names, imports, targets, reach, original bytes and decoded text
   digests, permissions, roots and pins. Store digests of the source texts,
   never an editor buffer snapshot. Skip C inputs and unlocked requests.
   No executable deserialization or dynamic class lookup is involved.
3. Preserve the checked declarations and importer facts alongside the
   [OpeningStore](../../crank_lang/tooling/lsp_index.py) captures. Each
   capture needs its owner slot, ordered adopted slots, generic flag,
   per-form headers, missing error helper names, occurrences with hover
   and target spans, and closure signatures. Retain the identity of
   repeated header lists through local indices. Validate offsets in the
   corresponding decoded text. Reconstruct a fresh sink with empty lookup
   tables and attach current sources only through `take_opening`. Do not
   persist a checker, lowered IR, callback or process-local graph version.
4. Materialize private [CheckedModule](../../crank_lang/incremental/module_unit.py)
   instances for the trial. A direct transplant of `StoredModule` misses
   two editor requirements. Its lazy `_Stored` mapping lacks the
   `forms.values()` used by `IndexStore.entry_definition`, and its
   constructor omits the `_declarations` scratch table used for comparing
   interfaces. Recreate dependency links in slot order and use normal
   copy-on-take semantics for forms. Exercise the first edit as well as a hit.
5. Validate in a disposable store. Run current
   [ModuleStore](../../crank_lang/incremental/module_store.py) discovery,
   import and target selection, implicit reads, pin checks and whole-program
   rules with [BufferStore](../../crank_lang/tooling/lsp_store.py) reads.
   Exact hits require matching graphs and texts and zero rechecks. Interface
   equivalence alone cannot establish that source spans stayed put. Install
   captures against the freshly validated graph versions only after the
   entire request succeeds. On any miss discard the candidate, then run
   the existing opening path. Superseded requests publish nothing.

## Trial and stopping criteria

On a hosted runner, run
`python tools/bench/profile_lsp_restart.py --samples 6 --profile-navigation --output outputs/editor-restart.json`.
Use a positive multiple of three rounds. Six rounds cover both navigation
orders equally and every ordering of the comparison arms. Each round
starts a fresh server with an empty directory to measure the initial
opening including the synchronous write. Three more fresh servers then
open the same project in rotated order. The ordinary arm uses the default
editor. Restart and control both try the same read-only record. Every
round gets a new directory and key, removed at the end of the replay.

Opening starts after initialization and ends with full diagnostics for
the second file. The replay uses the same formatter, build tool and KV
inputs and whole-analysis oracle as [editor pairs](../../tools/bench/editor_pairs.py).
Each server edits the imported file before navigation, undoes the edit
and reopens the import in-session. Keep the edit and both queries in the
total through first navigation. Report per-stage medians, maxima and
target counts, retaining raw rounds with RSS, record bytes, adapter time,
module and recheck counts and miss status. A failed restore still counts
toward latency. Check the hit and write counts before interpreting the
results. An exact restart requires zero diagnostic module rechecks.
The [#574 opener run](https://github.com/CristianNichifor/crank-lang/actions/runs/53202888414)
opened 46 modules for formatter, 46 for build tool and 31 for KV.
These fit the 256-module cap. The artifact includes the attempted encoded size even
when it exceeds 16 MiB. Check the per-project write failure before
interpreting any missing restart data. An empty-cache run always comes
first in the round, so use it to inspect write cost, and use the rotated
ordinary and restart arms to compare read performance.

Compare diagnostics and positions against fresh answers after a private
edit, a moved declaration, a CRLF-only change, an unsaved overlay, a
retargeted import, a changed lock or permission, a compiler change, an
interrupted write and repair. Exercise malformed or mixed generations as
misses. Require exact answers and compare restart medians against 500 ms
for both opens combined, 200 ms for navigation and 75 ms for undo. Keep
the feature opt-in until both cold costs and restart benefit are measured.
