# Buffer construction and element lifetime

> Historical slice contract. The [storage operational contract](operational-contract.md)
> supersedes the earlier element-admission, descriptor and move restrictions below:
> copyable enums are admitted, every Buffer has capacity, complete-local copyable
> moves preserve the source, and explicit call-scoped mutable projections are supported.
> Owning enums and finite nested owning containers are now admitted by section 8
> of that contract; replacement and indexed extraction remain deferred.

## Baseline and approved first slice

This section records the first slice. Since then every constructor names its
allocator, as in `buffer(T, mut heap, n)`; see [SPEC.md](../../SPEC.md#borrowed-allocator-authority).

At baseline `82e824d`, `buffer(T, n)` zero-initializes numeric elements. `clone` borrows the source buffer and creates an independent owner. A buffer's destruction plan releases its backing allocation and clears the descriptor. Records, fixed arrays, enums and error unions containing owners already use typed destruction of their live contents. Baseline buffers contain only numeric elements, so release alone suffices for their backing storage. [Frontend](../../crank_lang/frontend/frontend.py) · [Destruction plans](../../crank_lang/backends/shared/backend_cleanup.py)

The approved first slice adds `buffer_fill(count: usize, value: T) -> mem.Error!Buffer(T)`. It infers the concrete element type from the initializer. This constructor needs a copyable value. It requires no default value or all-zero representation. The existing zero constructor keeps its numeric-only contract.

| Element type | Fill and clone contract |
| --- | --- |
| Numeric scalars and bool | Copy the supplied value to each element. |
| Fixed arrays and ordinary records | Admit only when every element or field recursively qualifies. Each resulting array or record has independent value semantics, including nested fields. Empty records and zero-length arrays follow the same rule. |
| Strings, slices, error unions, enums, contexts, owners and all other types | Outside this slice. Reject these types when nested as well. A zero-length array of an excluded type still has an excluded element type. |

Evaluate and capture the count first. If evaluating it propagates an error, skip the initializer. Otherwise evaluate the initializer exactly once, including for zero and oversized counts. Capture its value before allocation, even when it is a record or array or its evaluation mutates the original count. An initializer error propagates before a size error. These steps preclude repeated side effects and aliasing between the initializer and stored elements.

Use the physical stride of the concrete element, including alignment padding. Empty records occupy one byte and a zero-length fixed array reserves one physical element of its element type. Check `count <= (64 MiB) / stride` before multiplying or narrowing. Zero count succeeds with an empty descriptor and leaves the live-allocation count unchanged. Overflow, an oversized request or unavailable backing storage yields the existing `allocation failed` error. On success, expose exactly the requested number of initialized elements. [Target layouts](../../crank_lang/backends/shared/backend_layouts.py)

Mutating one element, the original initializer, or a clone must leave the others unchanged. A shallow Python list copy or list repetition of a mutable record fails this requirement. Compiled targets can copy storage for the admitted types. Padding bytes have no language-level value. Only the backing buffer is an owner, so release needs no element destructor. Existing rules still govern views, indexing, moves and return origins. A local view pins its backing owner through its last use. Only read-only slice parameters can supply origins for a returned view. [Origin analysis](../../crank_lang/semantics/origins.py) · [Ownership](../../crank_lang/semantics/ownership.py)

## Fixed-capacity owning records

The next implemented slice uses `buffer_reserve(Item, capacity)` and consuming
`buffer_push(mut items, item)`. Reservation publishes a valid empty owner;
successful insertion publishes one complete element by advancing the committed
prefix. Positive reserved capacity is itself an allocation even when length is
zero. Normal cleanup visits that prefix in ascending order before releasing the
backing block. Private capacity metadata is added only to owning-element buffers.
The [owning-buffer contract](owning-buffer-test-contract.md) specifies admission,
full-push disposal, evaluation order and scalar-only projection restrictions.

## Future general owning collections

Repeating an owner would duplicate its release obligation. Arbitrary owning elements need construction by individual transfers or an explicitly fallible element-cloning operation. Admission by the type checker alone would be unsound. A future design must settle borrowing and element replacement before exposing operations that could copy out or overwrite an owner.

During fallible construction, keep a private backing allocation with capacity and an initialized count `k`. Maintain `0 <= k <= capacity`. Exactly slots `[0, k)` contain complete values owned by the builder. The tail may contain arbitrary bytes. Never read or destroy it, publish it as a slice, or treat a cleared tag as proof of initialization.

1. Reserve checked storage and record its allocation domain. Start with `k = 0`.
2. Construct the next element under temporary ownership. On success transfer it into slot `k`, disarm the temporary and advance the prefix once. No fallible operation may separate transfer from recording the initialized slot.
3. On a language-level failure, unwind any in-progress element's own temporaries, destroy each committed element exactly once via its typed plan, then release the backing block through its original domain. Nested buffers may have their own domain. A failed deep clone leaves the entire source valid.
4. Publish the buffer only when construction is complete. Normal destruction must visit all live elements before releasing their storage. Specify traversal order consistently across targets. Existing fixed-array plans traverse ascending indices. A private builder can track the prefix without changing the public buffer descriptor.

Return capture, argument handoff and lexical cleanup must preserve the same ownership boundary on return, break, continue, defer and `try`. A propagated language error runs cleanup. A trap or host abort follows the profile's teardown rules. Acceptance for owning elements requires failures after zero, one and several committed slots, including a partially constructed nested element, source survival on clone failure and correct release after a move across allocator scopes. General deep clone and allocator-domain requirements remain future work. The fixed-capacity slice above covers prefix tracking and transfer without exposing replacement or borrowed elements. [Resource profiles](resource-profiles.md) · [Cleanup scheduler](../../crank_lang/backends/shared/backend_cleanup.py)
