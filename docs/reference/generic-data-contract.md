# Concrete generic records and enums

A data declaration takes one or more explicit type parameters. For example, `type Box(comptime T: Type) { value: T }` and `enum Choice(comptime T: Type) { Empty, Value(T) }` declare templates. Applications outside match arms spell all arguments in declaration order. Record construction uses `Box(i32) {value: 7}`. Enum construction uses `Choice(i32).Value(7)` or `Choice(i32).Empty`. Each match arm names the same enum, as `Choice.Value(v)` or in full as `Choice(i32).Value(v)`; the matched value fixes omitted arguments. Field and variant order follow the declaration.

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

## Values and storage

A concrete record or enum uses ordinary layout, variant tags, ownership, borrow origins, destruction, and export rules. The same template can have copyable and owning instances. A buffer of copyable concrete records can use fill and clone. A supported owning record instance can be the explicit element type in `buffer.reserve`. Full push destroys the offered owner once and preserves the committed prefix. A borrowed match can inspect an owning payload until arm cleanup. A consuming match can subsequently take that payload. Views into local owners cannot escape.

Printing uses source type names recursively, for example `Choice(Box(i32)).Value(Box(i32) {value: 7})`. Display spelling is for people. The compiler uses nominal identity for type checking, layout and cleanup. Public exports continue to use the existing scalar ABI.
