# Semantic-session phase profiles

`tools/profiling/profile_semantic_session.py` records narrow compiler-phase evidence for the
strict, source-only `SemanticSession` bootstrap. It is not a timing benchmark
and does not emit C, Wasm, native objects, or CLI attribution.

Each request follows the same absolute generated source tree and scenario order:

`cold → unchanged → leaf-body → public-interface`

The fresh reference is compiled with ordinary `compile_path` plus `lower`
outside `CompilerProfiler`. That reference warms imports and compiler modules;
`cold` means an empty `SemanticSession` cache, not a cold process. The candidate
request is then run through a fresh profile JSON. Full canonical IR
fingerprints, source inventories, compiler identity, git status, and pins are
checked outside the recorder and must match the fresh reference. A changed
source must produce a miss; an unchanged source is the only permitted hit.
The session is deliberately configured with `max_entries=1`, so the four
scenario transitions exercise one-entry eviction as well as hit reuse.

The approved phase vocabulary is:

- `semantic session runtime identity`
- `semantic session discovery`
- `semantic session dependency manifest`
- `semantic session dependency key`
- `semantic session miss checking/lowering`
- `semantic session snapshot copy`
- `semantic session hit return copy`
- `semantic session publication`
- `semantic session request` (inclusive request boundary)

The profile output contains one compiler profile per scenario, one receipt per
scenario, and a top-level `profile.json`. Existing output is refused so a
partial or prior experiment cannot be silently reused. Source/compiler pin
drift fails closed before the profile is accepted.

Run a bounded profile through the strict bootstrap:

```sh
python -I -S crank_lang/incremental/semantic_session.py tools/profiling/profile_semantic_session.py \
  --output-dir outputs/semantic-session-profile \
  --lines 40 --modules 2
```

The driver records the initial and final dirty-worktree status for diagnostic
purposes; official comparison evidence should be produced from a committed,
frozen checkout. This evidence describes phase attribution and hit/miss correctness only. It
does not establish an uninstrumented speedup, a standalone CLI improvement, or
a causal copy-cost result.
