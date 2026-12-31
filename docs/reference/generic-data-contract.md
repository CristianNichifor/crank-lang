# Concrete generic records and enums

A record or enum declares its type parameters in order. For example,
`type Box(comptime T: Type) { value: T }` and
`enum Choice(comptime T: Type) { Empty, Value(T) }` declare templates.
Write all type arguments in a type such as `Choice(i32)`. A constructor
can name them explicitly, as in `Box(i32) { value: 7 }`,
`Choice(i32).Value(7)` or `Choice(i32).Empty`.

When the expected type already fixes the arguments, leave them out of the
constructor. For example, `let answer: Choice(i32) = Choice.Value(7)`
gets `i32` from the annotation. The payload is checked against that type.
Without an expected type, `let answer = Choice.Value(7)` gives
[E130](../../tests/reject/open-constructor-alone.crk), even though the
payload is a number. See the [complete list of contexts](../../SPEC.md#concrete-generic-data).

A callback's return type works the same way. In the
[chunk reader example](../../tests/pass/io-chunks.crk), the first argument
of `io_chunks.read` fixes the error type `Fault` for both callbacks.
The reader can return `io_chunks.ReadStep.Bytes(1)` and the consumer can
return `io_chunks.ConsumeStep.More` without repeating `Fault`.

Each match arm names the enum. The matched value fixes omitted arguments,
so `Choice.Value(v)` matches the same variant as `Choice(i32).Value(v)`
when matching a `Choice(i32)`. Field and variant order follow the declaration.

Arguments can be numeric types, bool, str, ordinary nominal record or enum types, nested concrete applications, or supported Buffer types with named or applied element arguments. Fixed arrays and error unions can appear in fields and payloads. A read-only view such as `[]u8` is also allowed wherever the resulting storage is legal. Raw arrays, errors, void, Type, and contexts are excluded as arguments. A template can refer to its parameters within nested applications. Generic functions may use their Type parameters in applications within signatures and bodies; concrete specialization rechecks storage and operations. Other uses require concrete arguments. Default arguments and integer data parameters remain unsupported. See the [generic function contract](generic-functions.md).

## Trait bounds

A record or enum can constrain its parameters with `where` before the body.
For example, after `import "core:sort"`, a declaration
`type Key(comptime T: Type) where T: sort.Ordered { value: T }`
admits `Key(i32)`. A missing trait implementation rejects `Key(str)` with E223.
Combine traits with `+` and separate parameter bounds with commas.

Each bound belongs to a declared parameter and names a trait in the declaring
module's scope (E220). The compiler checks each concrete application, including
nested fields and types first formed when specializing a generic function.
An unused generic function can defer that check until specialization. A data
bound grants no additional methods inside a function. Write the function's own
`where` clause to call the trait's methods on a symbolic parameter.
See [bounded records and enums](../../tests/pass/generic-data-bounds.crk).

## Identity and validity

The identity of a specialization consists of its resolved declaration and the ordered concrete arguments. Two modules can declare different types with identical display names. A diamond import of one declaration preserves its identity. Private declarations remain private, including when a source identifier resembles a compiler-generated name. A type parameter belongs to its declaring scope.

The compiler shares repeated instances. The number of distinct data instances has no limit. A concrete storage type involving an instance admits at most 64 nested storage levels. Each displayed specialization name admits at most 4096 characters, including punctuation. Exceeding either bound produces E183. The compiler rejects direct, mutual and expanding declaration cycles even in unused templates. It validates every concrete argument and substituted field, including the element rules of Buffer. Source diagnostics identify a location deterministically.

An alias of a concrete record or enum application can be the explicit
type argument to a generic function or the element type of
`buffer.reserve`. For example, after `type Row = Pair(u32, u32)`,
`buffer.reserve(Row, mut heap, 8)` uses the same element type as
`buffer.reserve(Pair(u32, u32), mut heap, 8)`. It can also appear inside
another explicit argument such as `Pair(Row, u32)`. An imported alias
keeps the template and arguments resolved in its declaring module.
A `comptime Row: Type` parameter hides the alias inside its declaration.
See the [checker ID trial](../design/distinct-types-design.md#checker-id-trial).

## Values and storage

A record can borrow an owner through a shared [reference field](stored-views.md#generic-reference-fields)
such as `item: ref T`. The field target must be storable and contain no
views or references after substitution. A reference or a record containing
one cannot itself be a type argument (E172).

A concrete record or enum uses ordinary layout, variant tags, ownership, borrow origins, destruction, and export rules. The same template can have copyable and owning instances. A buffer of copyable concrete records can use fill and clone. A supported owning record instance can be the explicit element type in `buffer.reserve`. Full push destroys the offered owner once and preserves the committed prefix. A borrowed match can inspect an owning payload until arm cleanup. A consuming match can subsequently take that payload. Views into local owners cannot escape.

Printing uses source type names recursively, for example `Choice(Box(i32)).Value(Box(i32) {value: 7})`. Display spelling is for people. The compiler uses nominal identity for type checking, layout and cleanup. Public exports continue to use the existing scalar ABI.
