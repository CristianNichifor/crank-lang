# Generic functions over concrete data

> Historical slice contract. The [storage operational contract](operational-contract.md)
> supersedes the earlier element-admission, descriptor and move restrictions below:
> copyable enums are admitted, every Buffer has capacity, complete-local copyable
> moves preserve the source, and explicit call-scoped mutable projections are supported.
> Owning enums and finite nested owning containers are now admitted by section 8
> of that contract; replacement and indexed extraction remain deferred.

Functions accept explicit `comptime T: Type` arguments, including admitted nominal and nested generic data types. For example, `fn keep(comptime T: Type, value: Box(T)) -> Box(T) { return value }` supports copyable instances of Box. Type operands resolve in their lexical module; caller-private names cannot fill gaps in a definition.

The checker validates known shapes, fields, variant names, exhaustiveness, arity, module visibility and affine constraints even in unused definitions. Only genuinely type-dependent operations and storage eligibility wait for concrete substitution. Every specialization passes concrete checking and ordinary ownership/origin analysis before emission. Acceptance of an unused symbolic body does not promise that every admitted type argument will satisfy its operations.

Move behavior is unchanged: `move` rejects copyable values, and owners require explicit transfer. A generic copying operation therefore cannot silently become an ownership transfer. There are no new constraints, borrowed return types, implicit moves or argument inference in this slice. Argument inference was added later as an all-or-none rewrite to the explicit form (SPEC.md, "A call passes every comptime argument or none"; E360, E361).

Function specialization and data instantiation have separate identities, and neither has a limit on its number. Same-key recursive calls reuse a specialization. A function that calls itself with a larger type each time is E183: a type argument nests at most 64 levels, and the message names the chain of copies and the function that starts it (SPEC.md, "Copies without end"). Data instances created by specialized functions share the base program's interner. Symbolic placeholders create no data instance. Compile-time operands and symbolic applications are erased before concrete IR reaches ownership analysis and backends.

[core.fixed_buffers](../../core/fixed_buffers.crk) is a library written in Unified. `filled(T, mut allocator, count, seed)` constructs a fixed buffer with independent copies of an eligible copyable seed. `get(T, mut buffer, index)` returns an independent copy or fails with `index out of range`. The mutable parameter uses the existing place ABI to retain the collection; this operation does not mutate it. Owning element types fail concrete eligibility checks. Growth, extraction of owners and mutable element reborrowing remain future foundations.

The [example](../../examples/generic-functions.crk) imports those operations and uses i32 and Sample(u8), checks bounds failure and ends with zero live allocations. Interpreter, native C, Clang Wasm and direct Wasm use the same concrete specialization rules.
