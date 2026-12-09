# Sharing transitive checked dependencies

This design targets memory retained by a function reuse session. Its value depends on how many eligible callers share callees and how long their summaries survive. The current representation is already compact for a program of independent scalar leaves.

## What is allocated today

`checked_function_dependencies()` memoizes one `FunctionDependencyRef` per resolved internal callee name per extraction. Direct and transitive tuples for different callers already point to those same immutable records. Each requested caller still discovers its own reachable set, sorts the names, and builds a tuple of references. The public extractor returns all summaries. `FunctionReuseSession._stage()` uses a private selector to materialize final summaries only for staged body candidates, then retains those that pass the existing fallback and reuse checks. All functions still contribute metadata, checked facts, layouts, direct edges, duplicate-identity checks and fallback propagation before selection.

For a chain of `n` functions, fully expanded transitive tuples contain `n(n-1)/2` reference slots for at most `n-1` distinct callee records. In a diamond, both branches can refer to the same leaf record, and the root includes the leaf once. Building every concrete tuple has a cost proportional to the expanded output even with perfect sharing of the records. Peak extraction memory and the memory remaining after publication answer different questions.

That full-output bound describes the public extractor. Ordinary non-generic
callers are not currently eligible for body replay, so the session selector
avoids their transitive tuple construction. Any further shared-graph design must
justify its cost using callers the session actually retains, such as supported
generic-leaf callers, rather than discarded ordinary-call chains.

## Compatibility contract

* Preserve direct call order, the current deduplication rules, builtin and foreign references, and the exact missing or ambiguous identity fallback reasons.
* For each caller, the public transitive tuple contains one record per reachable resolved internal **name**, ordered by that name, excluding the caller itself. A self-call has an empty transitive tuple. In a recursive group every other reachable member remains present. Equal-valued records from distinct names can occur more than once.
* Equality across extractions compares the resulting sequence of record values and the other summary fields. The names used for sorting, the shapes of the underlying graphs, local numeric IDs, and Python object addresses do not independently determine sequence equality.
* Keep existing eligibility checks. A successful body replay, unchanged key, absence of a name remap, complete dependency evidence, and equality of the checked summary are all required for final-generation reuse. A graph change must never convert fallback into a hit.

## Proposed private representation

First count how many complete reachability tuples are identical. If many callers reach exactly the same ordered names, an extraction-local table can reuse the finished tuple for that sequence. Discard the table before returning. This preserves the public representation and still incurs per-caller discovery, sorting and lookup. It saves little on a chain, where every tuple differs. Include the temporary keys in peak-memory accounting before choosing this smaller change.

Build an immutable graph from the resolved internal edges already used for transitive summaries. Compute strongly connected components iteratively, so a long call chain does not consume Python recursion depth. Store each component's members and immediate outgoing component edges once. A caller's private descriptor identifies its component and which member to exclude. Keep the existing per-function direct references, layout facts, source revisions, checked facts and fallback reasons.

The component graph is a compact description of reachability. Eagerly storing a full descendant set for every component would reintroduce quadratic storage on chains. An exact first comparison can walk component edges with a temporary visited set, collect reachable names, and traverse them in the existing sorted order for each side. Compare every corresponding frozen reference and the sequence lengths. Different graph shapes can encode identical expanded sequences. A matching digest alone cannot authorize reuse. Preserve the current fallback pass over the original edges, including reasons on already-incomplete callers in cycles.

Keep the graph private to one extraction and retain only immutable facts. It must hold no loader, mutable IR, checker, or caller-owned container. A single descriptor can keep a whole graph alive. Before retaining one, account for unrelated or ineligible functions that the current per-caller tuples would release. One bounded option is to publish only components reachable from eligible entries, including their required dependencies. Publish the new descriptors after all existing success checks. Failed compilation, clearing, eviction and session close must preserve the existing cache lifetime.

## Staged adoption

1. Establish whether the representation is worth changing. Count distinct internal reference objects, expanded tuple slots, resolved graph edges, eligible callers and slots surviving publication. Use a chain, a wide diamond, disconnected components and a scalar-leaf workload. Account separately for graphs held during a failed or successful replacement.
2. Prototype a private component graph alongside the current extractor on bounded fixtures. Compare every public summary and every pairwise equality decision against the existing implementation. Include self-recursion, mutual recursion, reversed declaration order, malformed or duplicate identities, layout and effect changes, generic callee remaps, and edits to unrelated functions. Include a case where an edge changes while the ordered transitive sequence stays equal. Repeat after mutating a returned compilation's IR.
3. Keep the public `checked_function_dependencies(ir)` result and `FunctionDependencySummary.transitive_callees` as ordinary tuples. An adapter for public inspection still pays for visiting, sorting and materializing the expanded output. Construct private descriptors directly for session use to avoid paying for both representations on that path. Reuse the same extraction of direct edges and checked facts in both consumers.
4. Compare retained and peak memory, cold and warm work, and existing reuse counters before adopting the private path. Exercise eviction, clear, close, failed replacements and caller-held results. Stop if exact comparisons repeatedly sort large closures, unrelated dependencies become long-lived, or the real workload retains too few overlapping tuples to justify the extra graph.

Component construction can use space proportional to the functions and immediate edges. Total extraction, cross-revision comparison and full public materialization retain their own costs. This proposal makes no whole-pipeline complexity or speed claim.
