# Reusing editor summaries after a restart

**Decision for the next trial.** Test an opt-in restart of a previously
checked, unchanged project. Save checked module interfaces together with
the editor's declaration headers and resolved occurrences. Keep first
opens with no prior data as a separate measurement. The current server
does not persist these records.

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
2. Use a separate editor format and directory. Follow the
   [module cache](../../crank_lang/incremental/module_cache.py) pattern of
   a user-sealed JSON index that names immutable files by content digest.
   Pin the schema, compiler and Python identity, canonical entry, editor
   options, ordered file slots, stable names, imports, targets, reach,
   original bytes and decoded text digests, permissions, roots and pins.
   Store digests of the source texts, never an editor buffer snapshot.
   Write the complete index last by atomic replacement. Budget index and
   payload bytes before reading, verify the seal before parsing the index
   and each digest before decoding its file. Reject unknown tags, invalid
   references, incomplete fields and unsupported shapes. Use only explicit
   plain-data readers. Never unpickle a file or load arbitrary classes.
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

Extend [the opener replay](../../tools/bench/profile_lsp_opener.py) with
three fresh-process arms on the same project copy. Measure the current
opening, an empty cache including its write, and a restart after that write.
Repeat in balanced order with an identical control and both navigation orders.
Keep cache discovery, validation, reconstruction and any delayed work in
the measured interval. Report bytes read and written, peak RSS, module
rechecks, fallback reasons, opening, edit, both navigation queries and undo.

Compare diagnostics and positions against fresh answers after a private
edit, a moved declaration, a CRLF-only change, an unsaved overlay, a
retargeted import, a changed lock or permission, a compiler change, an
interrupted write and repair. Exercise malformed or mixed generations as
misses. Require exact answers and compare restart medians against 500 ms
for both opens combined, 200 ms for navigation and 75 ms for undo. Keep
the feature opt-in until both cold costs and restart benefit are measured.
