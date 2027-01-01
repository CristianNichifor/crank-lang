# Reusing editor summaries after a restart

**Trial only.** The [offline adapter](../../tools/bench/editor_restart.py)
saves checked interfaces, declaration headers and resolved occurrences
for an unchanged project. Only the [restart replay](../../tools/bench/profile_lsp_restart.py)
installs the adapter. Ordinary `crank lsp` sessions do not read or write it.

## First hosted restart results

[Run #580](https://github.com/CristianNichifor/crank-lang/actions/runs/53216404420)
used Python 3.14.0 on AMD EPYC 9V74 and ARM Neoverse-N2 hosts. Values
are medians in milliseconds over three rounds per project and host in
`editor-restart.json`. Opening includes full diagnostics for both files.
Write is the synchronous adapter cost inside the empty-cache opening.
Read includes record validation and reconstruction inside the restart
opening. Through navigation includes opening, the first edit and both
lookups on that same server. Undo measures diagnostics after undo.

| Host | Project | Ordinary open | Empty open | Write | Restart open | Read | Navigation | Through navigation | Undo |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | Formatter | 1623.6 | 1707.6 | 109.3 | 203.8 | 145.8 | 105.4 | 333.8 | 21.0 |
| x64 | Build tool | 1211.0 | 1341.5 | 95.6 | 208.3 | 124.3 | 168.3 | 438.7 | 57.9 |
| x64 | KV | 707.4 | 793.3 | 71.0 | 160.1 | 95.4 | 114.6 | 312.9 | 29.4 |
| ARM64 | Formatter | 1649.2 | 1753.0 | 120.0 | 212.7 | 153.8 | 111.5 | 348.5 | 23.5 |
| ARM64 | Build tool | 1256.2 | 1389.5 | 104.4 | 217.7 | 130.8 | 180.7 | 465.0 | 62.7 |
| ARM64 | KV | 743.0 | 842.1 | 78.6 | 164.7 | 100.2 | 121.8 | 328.0 | 32.8 |

All 18 restart-arm sessions passed parity with zero opening module
rechecks. Their maxima were 218.4 ms opening, 184.7 ms navigation and
64.8 ms undo. Navigation medians increased by 22–30 ms over ordinary
sessions, leaving the ARM64 build tool closest to the 200 ms goal.
Formatter median peak RSS increased by 6.25 MiB on x64 and 6.52 MiB on
ARM64. Neither other project showed a median RSS increase.

**Control limitation.** The restart arm wrote its statistics over
`restart.json` after closing the server. In the 12 rounds where the
control ran later it fell back to an ordinary check. The six controls
that ran first all hit. Exclude these control medians from repeatability
claims. The next replay writes separate statistics files and checks that
each process leaves the original record unchanged.

The v1 records measured 4.19 MiB for formatter, 2.96 MiB for build tool
and 2.07 MiB for KV. The next trial uses checked file slots for tokens,
navigation targets and closure sites, and releases decoded tables after
each module. Compare the same hosts again before attributing a speedup.
The trial now separates packing and JSON serialization on writes, and
reading plus decoding, module reconstruction, live validation and
navigation attachment on hits. Recheck the first navigation cost and
peak memory alongside opening latency.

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
`python tools/bench/profile_lsp_restart.py --samples 3 --output outputs/editor-restart.json`.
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
