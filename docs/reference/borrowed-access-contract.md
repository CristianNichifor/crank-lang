# Scoped borrowed access

`match borrow place` inspects an enum without consuming it. The compiler evaluates the place once, including index expressions, reads the active tag, and binds the active payload by read-only reference. Exhaustiveness and wildcard rules are the same as for an ordinary match. The source retains its tag and its ownership of the payload. A later consuming match can transfer that same payload. The spelling is contextual. An existing function call in `match borrow()` and an existing variable in `match borrow { ... }` retain their meaning.

`for item in place` over a supported buffer of owning records captures the collection place once and visits its initialized elements in ascending order. Each iteration binds a read-only reference to the current element. Spare capacity has no elements to visit. A borrow place starts at a stable local, parameter, or enclosing scoped alias and can include fields and indices. A temporary result, a move expression, or an ambient context cannot start this kind of borrow.

## What a visitor can observe

A visitor can read numeric or boolean values by copy, inspect lengths, index data, enter another borrowed match or traversal, and borrow a read-only slice of inner copyable array or buffer storage. It can pass the slice to an existing read-only slice parameter. Whole aggregate aliases cannot be extracted, assigned, passed by value, moved, or returned; a plain (copy-kind, non-owning) aggregate projected from one is copied like a scalar (SPEC.md, borrowed references). Mutable access through a read-only alias and slices of owning elements are rejected. Separately, explicit `for mut` iteration and scoped mutable aliases use exclusive loans; they do not upgrade a read-only alias.

The loan covers the complete original binding, including its containing record or array. A nested alias keeps the original roots. While the loan is active, mutation, moving the owner, pushing into a borrowed buffer, and overlapping mutable calls are rejected. This applies even when a pattern ignores the payload. An index used to select the place can subsequently change without redirecting the alias.

## Exits and origins

Defers registered in an arm or iteration can read its borrowed data through cleanup on fallthrough, break, continue, return, or propagation with `try`. Return expressions capture their values before deferred effects. The alias carries no destruction obligation. The owner remains alive until the scope and its defers have finished, then ordinary ownership and last-use rules apply.

A derived view retains the actual backing roots through projections, local view bindings, and calls that forward a slice. A view can be returned only if every possible root is a read-only slice parameter or an explicit read-only `ref` parameter. A caller of a ref-backed return must supply exact-type stable storage; materialized argument copies cannot back the result. For example, a fixed-array payload selected from `input[i]` where `input: []PlainEnum` can supply a returned view. The same payload selected from a local array, by-value enum parameter, or mutable parameter cannot. A helper borrowing a record through `ref` may return a copyable-element slice into its fields; the result retains the caller’s owner and allocation-domain roots. Scalar results have independent values and may be returned.

The compiler's existing scalar export ABI, buffer layouts, allocation policy and typed destruction of owners apply to programs using borrowed access. A visitor over pure data can use the freestanding profile. Reachable buffer owners retain their hosted resource requirements.

## Rebinding a mutable slice descriptor

A mutable slice parameter has a local descriptor. Rebinding it changes the backing that subsequent reads and writes address. A descriptor redirected to a read-only payload view can read that view. Writing an element, passing the view for mutation, or starting mutable iteration requires writable backing on every possible path. Slicing writable backing preserves its write access where ordinary mutable-slice rules already allow it. Forwarding a read-only view through a helper or a local binding preserves its read-only access.

While a redirected descriptor is used again later, its backing stays in place: growing, replacing, moving or writing it through another name is E172, also in a callee or a closure that receives it `mut`. Reading it is allowed, and so are writes through the descriptor and through what was taken from it.

Overlapping access is checked against the backing, including redirects before a loan starts, both outcomes of a branch, and paths that return to a loop head or leave through a break. A mutable iterator points into that same backing. Its current element can be inspected with a scoped borrow. While that borrow is active, replacing the element would invalidate the payload. A different descriptor cannot bypass the loop's exclusive access. Deferred calls retain the binding and capability addresses in scope at registration and read the values at cleanup.
