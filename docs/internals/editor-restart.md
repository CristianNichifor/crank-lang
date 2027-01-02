# Reusing editor summaries after a restart

**Trial only.** The [offline adapter](../../tools/bench/editor_restart.py)
saves checked interfaces, declaration headers and resolved occurrences
for an unchanged project. Only the [restart replay](../../tools/bench/profile_lsp_restart.py)
installs the adapter. Ordinary `crank lsp` sessions do not read or write it.

## Corrected hosted restart results

[PR #580, run 53218714490](https://github.com/CristianNichifor/crank-lang/actions/runs/53218714490)
tested `8be668814` with Python 3.14.0 on AMD EPYC 9V74 and ARM Neoverse-N2.
It supersedes [run 53216404420](https://github.com/CristianNichifor/crank-lang/actions/runs/53216404420),
where an arm overwrote the seed with its statistics and caused 12 control
misses. Each process now writes separate statistics and the replay verifies
that the seed bytes remain unchanged.

All 36 readers hit, matched fresh answers and rechecked zero modules on
opening. Each cell below is the median of three sessions in milliseconds.
Opening starts after initialization and includes full diagnostics for both
files. Empty includes synchronous publication. Read is part of restart open.
Through navigation includes opening, the first edit and both lookups.

| Host | Project | Ordinary open | Empty open | Restart open | Control open | Read | Restart through navigation | Restart undo |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | Formatter | 1633.2 | 1730.6 | 198.0 | 199.6 | 138.8 | 331.4 | 21.8 |
| x64 | Build tool | 1220.1 | 1361.4 | 203.3 | 205.6 | 117.7 | 437.0 | 58.4 |
| x64 | KV | 736.2 | 817.5 | 157.2 | 157.6 | 91.3 | 317.0 | 30.4 |
| ARM64 | Formatter | 1882.5 | 1976.8 | 219.0 | 218.2 | 154.4 | 373.0 | 26.3 |
| ARM64 | Build tool | 1415.4 | 1565.1 | 229.9 | 231.5 | 131.5 | 513.2 | 71.2 |
| ARM64 | KV | 838.2 | 929.5 | 175.2 | 173.9 | 101.1 | 363.8 | 36.8 |

The slowest reader opened in 231.8 ms and the slowest undo took 71.9 ms.
Formatter, Build tool and KV records measured 2.98, 1.86 and 1.30 MiB.
Reading and decoding took 31–50 ms, the largest measured read component.
Formatter median peak RSS increased by about 4 MiB on each host after
restart. Build tool and KV both had lower medians than ordinary sessions.

### Why request order matters

Four reader sessions missed 200 ms for the navigation pair. All four
opened Build tool on ARM64 and requested definition first. The table gives
ordinary / restart / control pair times in milliseconds. Definition first
has two observations per arm, references first only one. Compare like
orders and repeat before drawing conclusions about small differences.

| Host | Project | Definition first | References first |
| --- | --- | ---: | ---: |
| x64 | Formatter | 81.9 / 108.4 / 110.0 | 53.4 / 52.1 / 52.1 |
| x64 | Build tool | 141.1 / 172.6 / 172.9 | 70.7 / 75.1 / 76.5 |
| x64 | KV | 93.1 / 120.4 / 117.6 | 50.9 / 52.4 / 52.6 |
| ARM64 | Formatter | 103.7 / 126.3 / 126.3 | 63.1 / 62.1 / 60.9 |
| ARM64 | Build tool | 169.1 / 206.3 / 205.0 | 81.8 / 88.1 / 90.0 |
| ARM64 | KV | 109.2 / 140.3 / 138.3 | 58.2 / 60.7 / 62.3 |

The next hosted replay uses six rounds and reports `by_first_request`.
With `--profile-navigation`, four additional fresh processes per project
trace the ordinary and restart paths in both orders after the timed rounds.
The readers use the final round's immutable seed. In `profiles`, each
`trial.lookups` row records handler duration, store parse-cache hits and
misses, and the module and time of every `IndexStore._recheck` invocation.
Those times are included in handler time. A successful opening can still
require an index recheck after an edit. Instrumented sessions run the same
parity checks and contribute no samples to the timed comparisons.

### What the next replay tests

After a private edit, the direct definition path can recheck the entry
body even when the editor has retained all the inputs needed to relocate
its declarations. The trial routes that case through the normal index
join. The join can reuse the previous answer only after checking every
affected declaration. The ordinary fallback remains available. Check
both the time to the first definition and the combined navigation time,
since the first lookup now constructs an index.

In the corrected run, median publication times ranged from 73 to 126 ms
across applications and hosts. Preparing the record took 52–83 ms and
JSON serialization took 20–40 ms. The trial now compares type references
using their child slots during preparation, avoiding a separate JSON
encoding of each type. It keeps the same on-disk representation. Measure
publication and preparation separately before crediting a speedup.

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
   Require exact graph and text matches and zero rechecks. Interface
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
results. A successful restart requires zero diagnostic module rechecks.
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
