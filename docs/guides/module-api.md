# What a module offers (`crank api`)

```sh
./crank api core/pool.crk                     # the declarations that importers can use
./crank api core/pool.crk > pool.txt          # keep a copy
./crank api core/pool.crk --check pool.txt    # print the difference; exit 1 when there is one
./crank api core/pool.crk --json              # the whole interface, with hashes
```

The module is checked first. A module with a fault prints the fault and exits 1.

## Text

Declarations in the order of the source, in the layout of `crank fmt`, without
comments and without bodies:

```
pub type Search { found: bool, index: usize }
pub fn lower_bound(comptime T: Type, items: []T, key: ref T) -> usize where T: Ord
```

- `export fn` is printed as `pub fn`, which means the same. `export extern "C" fn` stays.
- A private type, trait or constant is there when a printed declaration names it.
- Implementations are there with the signatures of their methods. In a trait, a method
  with a default has empty braces.
- Line breaks inside a declaration stay as written, so moving one is a difference.
- Bodies are not shown. An edit of a generic body, which importers compile
  themselves, is a difference only with `--json`.

## JSON

`--json` prints what [the module interface](../design/module-interfaces-design.md) holds
today, its declared part. Names are full (`core:mem::Error`). Each item has a hash,
`declared`, and the module has one over all items. Items are:

- every exported declaration and every implementation;
- the body, where importers compile it: generic functions, functions that take a
  function, and default methods;
- the private declarations that these refer to, with `"access": "private"`.

Comments, positions, the order of declarations and the bodies of other functions
change no hash. Facts that the compiler infers from bodies, such as the argument a
returned view comes from, are not in the interface yet.
