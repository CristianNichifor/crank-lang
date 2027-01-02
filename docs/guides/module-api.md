# What a module offers (`crank api`)

```sh
./crank api core/pool.crk                     # the declarations that importers can use
./crank api core:pool                         # by import name
./crank api core/pool.crk > pool.txt          # keep a copy
./crank api core/pool.crk --check pool.txt    # print the difference; exit 1 when there is one
./crank api core/pool.crk --json              # the whole interface, with hashes
./crank api core/text.crk --effects           # add inferred may-effects
./crank api core/pool.crk --declared          # without what the compiler infers
```

The module is checked first. A module with a fault prints the fault and exits 1.

## Read the public contracts

```sh
./crank api core:pool --contracts-only
./crank api core:pool --contracts-only --json
```

Use this view to look up a call or give an editor a compact summary.
It lists top-level `pub` and `export` declarations in source order with
the `///` lines immediately above each one. It preserves generic parameters
and constraints. A default trait method keeps empty braces to mark the
default. Function bodies, including generic bodies, and constant initializers
are omitted.

The list includes an `impl` when its header names at least one local type
or trait and every such name is public. A qualified name such as `ns.Value`
belongs to the imported namespace. Implementation items use the header
without `impl` as their name and show method signatures without bodies.

The list excludes `pub(package)` declarations, private declarations and
private fields. A public signature can still name a private
type. A record with hidden fields can look empty here even when callers
cannot construct it. Use the regular API view to inspect those dependencies.

With `--json`, the `format` is `crank.api-contracts.v1`. The object contains
`module` and an ordered `items` array. Each item has `kind`, `name`,
`declaration` and `docs`. The docs string joins lines with newlines, removes
the `///` prefix and one optional space, and is empty for an undocumented item.

Documentation immediately above a visible field, enum variant, trait
associated type or method stays inside `declaration` beside that member,
in both text and JSON. The `docs` field still describes the top-level
item alone. For example, `crank api core:io_source --contracts-only`
shows the short-read and EOF rules above `Source.read`. Comments on
hidden fields, comments inside bodies and documentation separated by
a blank line are omitted.

This view has no inferred facts or hashes. Use `api --json` for the canonical
interface. Run `--declared`, `--effects`, `--compare` and `--check` separately
from `--contracts-only`.

## Compare two revisions

Use two source trees with their imports available. Supply the candidate first.
The comparison reads and checks both files. It runs no guest code.

```sh
./crank api new/lib.crk --compare old/lib.crk
./crank api new/lib.crk --compare old/lib.crk --effects --json
```

The report orders names alphabetically. The most severe change determines
the overall level and exit status.

| Level | Meaning | Exit |
| --- | --- | --- |
| `breaking` | Removed a public or package name, narrowed access or dropped an `export` | 1 |
| `review` | Changed a declaration, widened access, changed inferred facts or changed private dependencies in the interface | 1 |
| `additive` | Added names without changing existing items | 0 |
| `unchanged` | No difference in the selected module interface | 0 |

For instance, changing a parameter type needs review. Adding a required
trait method changes the trait itself. Removing `export` while keeping
`pub` can break a host even though Crank callers can still use the name.
Ordinary implementation changes can leave the interface unchanged.
Check runtime behavior, other targets, imported dependencies and binary
compatibility separately. The comparison treats the inputs as two revisions
of the same module even if the filenames differ.

With `--json`, `crank.api-comparison.v1` identifies both modules and lists
`changes`. Each item records its name, level, reason, changed fact groups,
access and the old and new declaration text where available. Compiler-generated
items can have no corresponding source declaration. A source fault still
exits 1 and prints diagnostics instead of a report. Use `--declared` to
ignore inferred groups or `--effects` for additional may-effects. Use
`--check` separately to compare a saved rendering exactly.

## Text

Declarations in the order of the source, in the layout of `crank fmt`, without the
comments of the source and without bodies. What the compiler infers from a body, and a
caller has to know, is a comment below the declaration:

```
pub type Text {
    private bytes: Buffer(u8)
}
    // owns memory
pub(package) fn copy_valid_in(a: mut Allocator, source: []u8) -> mem.Error!Text
    // result: memory of a
    // uses: memory of a
pub fn as_bytes(text: ref Text) -> []u8
    // result: view of text
```

| Comment | Meaning |
| --- | --- |
| `result: view of a` | the result points into `a`, which must live as long |
| `result: memory of a` | the result owns memory of the allocator `a` |
| `list keeps: item`, `list keeps a view of: item` | after the call, `list` holds `item`, or points into it |
| `result: id of rows`, `at: id of rows`, `ends the ids of: rows` | which slab an `Id` belongs to |
| `uses: memory of a`, `uses: system memory` | where the call allocates |
| `reaches: files, output` | what the call can do outside the program |
| `reaches through an argument: output` | the same, through a function or type that the caller chose |
| `owns memory`, `must be consumed`, `holds: view, id, function` | of a type |
| `its Cleanup reaches: output` | what destroying a value can do |
| `unknown` | the body is in C, or the call meets an `own fn`, whose closures the whole program decides |

A generic function has no such comments: the facts depend on its type arguments.

- `export fn` is printed as `pub fn`, which means the same. `export extern "C" fn` stays.
- A private type, trait or constant is there when a printed declaration names it.
- Implementations are there with the signatures of their methods. In a trait, a method
  with a default has empty braces.
- Line breaks inside a declaration stay as written, so moving one is a difference.
- Bodies are not shown. An edit of a generic body, which importers compile
  themselves, is a difference only with `--json`.

## Inferred effects

`crank api FILE --effects` lists the inferred may-effect categories by
each function signature and implementation method. It uses the same
conservative summaries as [`crank effects`](../reference/function-effects.md).
`none tracked` means every tracked flag is clear. `unavailable` means the
interface has no corresponding lowered body, as with a generic signature
that importers specialize.

With `--json --effects`, the top-level `inferred_effects` map uses the same
function names as `items`. Each value is the full may-effect summary or
`null` for an unavailable summary. The extra map is outside the canonical
interface hash. Use `--check` with the same options used to save a report.
`--effects` and `--declared` are mutually exclusive.

## A file per target

A module with `os.native.crk` and `os.wasm.crk` has an interface per file, both with the
module name `os`. The declarations are the same (E299 otherwise), so `--declared --json`
prints the same for both. What is inferred may differ: compare a saved copy with the file it
came from. For a module that imports `os`, `--target` chooses, by default `native`.

## JSON

`--json` prints [the module interface](../design/module-interfaces-design.md). Names
are full (`core:mem::Error`), and a parameter is its position, from 0. Items are:

- every exported declaration and every implementation;
- the body, where importers compile it: generic functions, functions that take a
  function, and default methods;
- the private declarations that these refer to, with `"access": "private"`.

An item has these groups, each with its own hash, and the module has a hash over all:

| Group | Content |
| --- | --- |
| `declared` | the declaration; for a type also its size and what it owns and holds |
| `borrow` | views, owners that are kept or returned, slabs of ids |
| `effects` | allocation, traps, loops, the host; for a type, those of destroying a value |
| `task` | whether a spawn may run on the thread pool, and its estimated cost up to the cost of a submission |
| `emit` | whether the function grows storage, a body that is one comparison, and the body of a `core:` function that calls no other, which importers may inline |

Comments, positions, the order of declarations and the names of private functions
change no hash. An edit of a body changes a hash only when a fact changes, or when
importers compile that body themselves.
