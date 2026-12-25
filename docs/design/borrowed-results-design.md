# Borrowed lookup results: proposed contract

Status: built.

- Built: borrowed results, SPEC.md "Read-only views and origins"; the API and its evidence are in
  [borrowed lookup](../reference/borrowed-lookup.md). `mut` results came with [cleanup values in
  core](drop-values-in-core-design.md).

The text below is the design that preceded the implementation. The first read-only library slice
returned copyable-element slices from shared `ref` parameters. This proposal adds a reference to one
existing value; it does not enable slices of owning elements, stored views or new optional types.
See [read-only library access](../reference/readonly-library-access.md).

## Representation and absence

Proposed `ref T` results denote nonowning, read-only access to stable storage.
They neither copy T nor become an owner of its fields. Generic lookup uses the
existing error-union mechanism, with the proposed return type `E!ref V`:

```text
// Proposed syntax; not currently implemented.
get_ref(..., map: ref Map(...), key: ...) -> map.Error!ref V
```

A missing key fails with `KeyNotFound`. A present empty Text is a
successful borrowed Text whose byte view has length zero; it is not absence.
The new API is additive: existing value-returning `get`, consuming `take`,
update, remove and missing-key behavior remain unchanged. No `?borrow`, Option
or arbitrary borrowed enum is introduced to represent this result.

Returning a reference is explicit: proposed `return ref entry.value` borrows
the actual value field. It does not copy an owning value while suppressing its
destructor. The value need not be contiguous with any other value. The map keeps
its current array-of-entries layout and does not expose its private Entry type.
A zero-or-one `[]V` cannot directly describe strided Entry.value fields without
an additional borrow-one construction; that is not this proposal.

## Origins and access

An inferred origin summary identifies all parameters that can back a returned
reference. Initially, only stable storage reachable through shared `ref`
parameters is eligible. Local storage, consuming/by-value owners, mutable
parameters, ambient contexts and temporary materializations cannot escape.
Field, indexed and scoped iteration aliases must resolve back to eligible
parameter roots, rather than to an ephemeral iterator or copied descriptor.

At a call, the actual backing bindings replace the formal roots. If an actual
parameter can contribute to an escaping result, it must denote stable storage:
copyable literals, constructor temporaries, synthetic properties such as `.len`
and other snapshots cannot become escaping references. Existing nonescaping
shared readers may still snapshot copyable expressions. A temporary result
wrapper holding an already rooted reference is distinct from a temporary owner
or snapshot being used as its backing storage.

The entire `E!ref V` result retains its possible backing roots while live, before
the caller inspects success/failure. `try`, `catch` and forwarding helpers must
preserve those origins. A conservative implementation may retain the map even
on a missing-key path; it must not release a root merely because failure has no
payload at runtime. Branches join all possible origins, and recursive summaries
must converge before enforcing escape rules.

A successful reference supports shared field/index inspection and forwarding
to existing `ref T` parameters. Several such references may coexist. No write,
mutable reborrow, owner move, consuming call or owning return is permitted
through the reference. Any projected slice retains the same underlying roots.
Actual scalar copies can detach from the reference; copying an owning field
cannot manufacture a second owner.

The loan prevents operations that can invalidate its backing, including map
insert/rehash, replace, removal, owner transfer and Arena reset/destruction.
Checking remains conservative at whole-collection root granularity; no
field-disjoint mutation or stable-address guarantee is implied. A reference to
a nested value must retain both the containing slab and any allocation domains
needed by its owned fields, including independently Arena-backed keys/values.

## Cleanup and storage restrictions

`ref T` is a nonowning descriptor even when T owns storage. No owner destructor,
release or last-use owner drop may be registered for the reference or its
success payload. Its backing owner must be kept live until every dependent
reference, projected view and deferred use finishes. Automatic last-use cleanup
must not destroy a root merely because the owner name itself has no later read.

Borrowed results and error unions containing them are local/call/return values.
They cannot be stored in record fields, arrays, owning Buffers/List/Map values,
contexts, arbitrary enum payloads or another long-lived aggregate. This is a
narrow borrowed success payload in the existing error-union protocol, not a
general permission to embed views/references. All exit paths must release the
loan correctly without releasing the borrowed owner: normal return, `try`,
`catch`, branch joins, loop exits and deferred calls.

## Generic libraries and implementation obligations

`core.map.get_ref(V, ...)` and `core.key_map.get_ref(K,V,P, ...)` would return a
borrow of V directly. K and V may own storage; key-policy hashing/equality still
borrow their operands. The result originates in the map, not the query key, so
the query may end after lookup without invalidating the result. A returned key
or value must not escape a local Arena through the container or a helper.
Private-field checks remain in force. UTF-8 map lookups keep their current raw
byte equality and missing-key semantics.

The implementation must define `ref T` classification separately from owning T,
including type substitution, reference projections, parameter compatibility and
the IR verifier. The C backend can represent a borrowed value by a read-only
pointer, and Direct Wasm by an address, but layouts and function signatures must
be specified and checked rather than inferred from a copied aggregate. Existing
error-union tag/error handling can carry the nonowning success representation.
Both emitters and the interpreter must agree on address capture, evaluation
order, aliasing and cleanup. This remains an internal calling convention;
public exports continue to require scalar adapters.

Required checks include owning and copyable V, a present empty Text versus a
missing key, repeated/shared lookup, private value-field access inside the map,
generic forwarding and slice projection, query-key destruction, collision
chains, heap/hosted/fixed-region domains and zero allocation for lookup.
Rejections must cover temporary/local/consuming-origin escape, storing results,
owning-field copy/move, mutation or relocation while live, later-operand
conflicts, reset and premature last-use cleanup. Every path needs interpreter,
native, Clang Wasm and Direct Wasm parity before the API is described as available.
