# Read-only slices of owning elements

Implemented and integration-validated.

`[]T` is a nonowning descriptor even when T owns storage. `Buffer(T).view()`,
array ranges and `core.owned_list.as_slice(T,list: ref List(T))` expose the
initialized elements without allocating or transferring ownership. Spare
capacity is never part of the view. A slice descriptor may be copied or ranged;
each dependent descriptor retains the original backing roots.

`for item in view` binds a read-only alias to each existing element. A computed
slice expression is evaluated once and its descriptor captured for the loop;
the elements themselves are not snapshots. Read-only traversal of owning fixed
arrays follows the same alias rule. Existing explicit mutable iteration of
owning Buffers remains a separate operation.

Scalar fields may be read by value. Owning elements and fields cannot be copied,
moved, cloned or passed to consuming calls through the slice. They can be
inspected by shared `ref` helpers, borrowed matching and nested traversal.
Explicit `ref view[index]` can produce a shared reference under the existing
origin rules; it retains the containing collection and allocation domains.

A live descriptor, element reference, derived inner view or deferred use prevents
conflicting writes, relocation, move, removal and Arena reset/destruction.
Mixed-domain child owners retain their own dependencies in addition to the slab
backing the slice. Views into local/by-value-owning storage still cannot escape.
Returning a slice from eligible shared parameters uses inferred origin summaries.

Owning-element slices are read-only: mutable slice parameters, mutable iteration
and writable redirection are excluded. The descriptor owns no elements and runs
no element destructor. The original owner remains responsible for cleanup.
Slices still cannot be stored in fields, owning containers or error payloads.
No pointer/length layout or public export ABI changes, mutable returned views,
thread sharing rules or allocation policies are introduced.

[owning-slices.crk](../../examples/owning-slices.crk) traverses owning enum payloads
through a helper-returned List view and a range, with unchanged live-allocation
count while views are active and zero live owners after cleanup.

## Validation

The full gate passed 1,151/1,151 checks, compiler unit tests, 119 native
ASan/UBSan/LeakSanitizer fixtures and 610 Direct/Clang entry comparisons across
154 supported fixtures, zero unsupported. All 26 frozen files matched after the
run, independently audited. Seventeen focused methods cover aliasing, descriptor
copy/move, computed traversal, nested domains, helper returns and rejected
mutation. The example also passed a separate split-native sanitizer run.

The first gate exposed five obsolete view-rejection expectations and a profiling
anchor that needed the new const pointer spelling. Those were corrected with
positive admission and conflicting-mutation checks, plus strict anchor-drift
coverage; the full gate was rerun successfully. No timings were collected.
