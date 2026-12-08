# Runtime identity tokens

`identity_token() -> u64` issues a nonzero token that has not previously been
issued by the same runtime instance. Tokens increase monotonically; exhaustion
at `u64` maximum traps before incrementing. They never wrap or recycle, including
when a caller later fails or drops the object associated with a token.

This hosted, single-threaded primitive supports library-level identity checks,
including rejecting a handle created by another collection. It allocates no heap
storage. It does not expose a memory address and is not a cryptographic secret.
A token alone does not prove that an object is still alive: collections must also
validate their slot generation and occupied state before accessing storage.

The namespace is one interpreter instance, one instantiated Wasm module, or one
native program/runtime linkage unit. Native source modules linked by Crank share
one hidden counter. Separate processes, separately linked shared libraries, and
separate Wasm instances may issue the same numbers. Tokens and handles must not
be serialized or transferred between those namespaces as persistent identities.
The counter does not provide synchronization for concurrent native calls.

The intrinsic takes no arguments (`E108` otherwise). Freestanding profiles reject
it until an explicit freestanding state contract is defined. Traps retain the
existing non-unwinding semantics; there is no special cleanup on exhaustion.
