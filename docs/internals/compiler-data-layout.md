# Compiler data layout for performance and self-hosting

This is a design proposal. Only the parts listed under
[Implemented so far](#implemented-so-far) exist; everything else is not
implemented behavior. It describes data
representations and algorithms to adopt in the Python compiler so that each
step improves the current implementation and the self-hosted compiler can
port the same layout directly. Every step must preserve the existing
interpreter/native/Wasm agreement, diagnostics and `./crank verify`.

## Implemented so far

### Core prerequisites 1 to 4 (`crank_lang/frontend/compiler_data.py`)

Each structure is a few flat arrays plus scalars. Ids are dense `u32` values
assigned in insertion order from zero; `NO_ID` (`2^32 - 1`) is the only
sentinel. Tables are append-only, so there are no tombstones. An id never
depends on a hash value, so iteration order is deterministic.

| Python | Intended Crank layout |
| --- | --- |
| `SymbolId`, `TokenId`, `NodeId`, `TypeId`, `DefId`, `FileId`, `BindingId` (`typing.NewType` over `int`) | One thin record over `u32` per kind, for example `type SymbolId { raw: u32 }`. |
| `IndexVec(Id, typecode)` | `{ items: []T, len: u32 }` over an arena slice. `push` returns the new id. |
| `HashIndex` | `{ slots: []u32, hashes: []u32, used: u32 }`. Linear probing, power-of-two capacity, at most 3/4 full. A slot holds `entry + 1`; zero is empty, so a zeroed slice is an empty table. Stored hashes filter probes and let growth rehash without reading keys. |
| `U32Map` | `{ keys: []u32, values: []u32, index: HashIndex }`. Iteration walks the dense arrays in insertion order. |
| `Interner` | `{ data: []u8, ends: []u32, index: HashIndex }`. Symbol `s` spans `data[ends[s - 1]..ends[s]]`, from zero for the first. |
| `BitSet` | `{ words: []u64, size: u32 }`. Union, intersection and difference work a word at a time and report whether the receiver changed. |

Python ids are plain `int` values, so mixing two kinds is an error only for
a type checker. In Crank it is a compile error.

Byte strings hash with a `(h * 31 + byte) % 1000000007` fold (the former
`core.text.hash_bytes_unstable`), and
`u32` keys with one multiply and shift. Neither can overflow `u64`, which
Crank's checked arithmetic requires.

The Python `Interner` also keeps one canonical `str` per symbol and a `str`
memo. `intern` therefore costs one dict probe, and the hash index is brought
up to date only when the byte-level `find_bytes` needs it. Those are host
accelerators. The Crank port keeps only the three flat fields and inserts
into the index for every new symbol. `tests/test_compiler_data.py` checks
that the flat fields alone reproduce every lookup.

### Migration step 1, symbols in the frontend

- The lexer interns every identifier and operator spelling. Equal spellings
  in a parse share one `SymbolId` and one string object. Numbers, strings,
  comments, whitespace, bad characters and EOF are not interned, so literal
  text never enters the symbol table.
- `Parser.symbols` is the table and `Parser.token_symbols` is a flat `u32`
  array parallel to `Parser.tokens`. `Token` has no new field, so token
  dumps, snapshots and copies are unchanged.
- Keywords and operators the parser matches have fixed ids, the same in every
  table. `accept` and `expect` compare ids. A spelling without a fixed id
  falls back to comparing text.
- Module parsing tests the reserved `mN__` prefix once per distinct spelling
  instead of once per identifier token.
- The lexer fills the parser's significant-token view and stamps the file
  name in the same pass. The parser still lexes through `frontend.lex`, once.

A table currently lives for one parse. `Parser(source, symbols=table)`
accepts a shared table from `frontend.new_symbol_table()`. That is the hook
for one table per program, which makes ids comparable across modules.

`tests/test_symbol_interning.py` keeps the previous lexer, parser and module
parser as oracles. It requires identical tokens, trees and faults over every
`.crk` file in the repository, and identical AST, IR, C and Direct Wasm output on a
sample of programs.

Not done yet: `Node` values, scopes, declarations and the checker still use
strings, and the hash-consed type table is the rest of migration step 1.

## Current representation

- `Node(kind: str, token: Token, children: list, attrs: dict)` in
  `crank_lang/frontend/frontend.py`. Kinds and attribute keys are strings; every `Token` holds
  copied text and a file-name string.
- Lowering mutates AST nodes in place, so specialization deep-copies whole
  functions (`crank_lang/ir/ir.py` `Lowerer.specialize`) and generic data instantiation
  deep-copies templates (`crank_lang/frontend/generic_data.py`).
- `Ty` is a frozen dataclass with string names; equality and hashing are
  structural and recursive. Layouts are cached by concrete type and target,
  but other derived type facts are not.
- Ownership, liveness and origin analyses walk trees and keep sets of Python
  objects.
- Loader module numbers follow traversal order. Opt-in parsed declaration
  identities ([syntax identities](semantic-identities.md)) are already
  traversal-independent; they are not yet the compiler's internal keys.
- Direct Wasm emission builds function bodies by repeated `bytes`
  concatenation.
- `core/map.crk` keeps entries, key bytes and an open-addressed index in three slabs.

The roadmap's connected-workload profile after #52 still recorded 116 direct
deep copies from generic-data expansion and 46 from specialization per
unchanged request. [Immutable function snapshots](semantic-identities.md) and
the [immutable analysis pilot](immutable-analysis-pilot.md) are the first steps
toward the representation below; this document describes where that
migration should end so the self-hosted compiler can port it directly.

## Target representation

### Identities are integers

- **Spans, not token copies.** One buffer per source file. A token is
  `(kind: u8, start: u32, end: u32)`. Line and column are derived lazily from
  a line-start table. Diagnostics carry `(FileId, start, end)`. This matches
  the self-hosted lexer slice (docs/internals/selfhost-lexer.md).
- **Interned symbols.** Identifiers, field names and module paths become a
  `Symbol` (u32) backed by one byte arena. Name comparison is integer
  comparison.
- **Stable definition identities.** Promote the existing parsed declaration
  IDs (module path, namespace, kind, source name) to a dense `DefId` used as
  the internal key, so caches survive edits and ordering is deterministic
  without string sorting.

### Hash-consed types

- One type table; each distinct type is created once and named by `TypeId`
  (u32), for example `Array(elem: TypeId, len)` or
  `Record(DefId, args: range)`. Type equality is `a == b`.
- Derived facts live in dense arrays indexed by `TypeId`: layout, owning,
  copyable. Substitution is memoized by `(TypeId, SubstId)`.
- In Python: a dict from tuple keys to integers plus lists indexed by them.

### Immutable flat AST and side tables

- Struct-of-arrays storage: `kind: []u8`, `token: []u32`,
  `first_child: []u32`, `child_count: []u16`, with children stored as
  contiguous ranges in an extra array (postorder, as in the self-hosted
  parser).
- The AST is never mutated after parsing. Checking writes dense side tables
  such as `types[NodeId]` and `symbols[NodeId]`.
- Generic instantiation is `(DefId, type-argument list)`; lowering reads the
  shared template through a substitution. No AST copying, and parse-cache hits
  share trees.

### Separate flat IR

- Per-function IR: instruction arrays, `ValueId` operands, basic blocks or
  structured regions lowered to blocks, allocated in a per-function arena
  released after emission.
- The interpreter, C and Direct Wasm backends consume this IR. It is also the
  home for the optimizations listed in the roadmap performance track
  (scalar replacement of aggregates, multi-value results, check elimination,
  inlining).

## Algorithms

- **Dataflow with bitsets.** Bindings get dense per-function indexes;
  liveness, ownership and move state become bitsets of u64 words iterated in
  reverse postorder to a fixed point.
- **Origins** use bitsets, or sorted small vectors when sparse.
- **Interprocedural summaries** (origins, function effects, specialization)
  use Tarjan SCCs processed bottom-up, with a worklist that revisits only
  callers whose callee summary changed.
- **Scopes** are one stack with an undo log (`Symbol -> Binding`, popped at
  block exit) rather than per-scope dictionaries. The current scope
  implementation has not been measured.
- **Emission** writes into one growable byte buffer (`bytearray` now,
  `ByteBuilder` later). Size prefixes use reserved padded LEB128 slots or a
  measure-then-write pass.
- **Incremental reuse** uses per-declaration fingerprints (own hash plus
  dependency hashes). Flat arrays serialize directly and can be memory-mapped,
  replacing JSON IR dumps for caching purposes.

## Self-hosted memory strategy

- Arenas per phase: parse arena per module, typing arena per program, IR
  arena per function reset after emission. Few individually owned objects.
- After signature collection, function checking and emission are independent
  per function, which permits parallel compilation later without redesign.

## Language and core prerequisites

1. Distinct index types (`NodeId`, `TypeId`, `Symbol`) so mixing them is a
   compile error; a thin wrapper over `u32` is sufficient.
2. `IndexVec(Id, T)`: arena-backed dense storage indexed by such a type.
3. An open-addressing hash map (linear or Robin Hood probing, power-of-two
   capacity, stored hashes) with u32 keys, and an `Interner` built on it.
4. `BitSet` with word-level union, intersection and difference.
5. Sorting, and slices over arena-backed record arrays.

## Migration order

Each step must produce identical IR dumps, diagnostics and execution results
before and after, under the existing verification gate.

1. Symbol interning and the hash-consed type table.
2. Spans instead of token text copies.
3. Side tables and copy-free generic instantiation (removes `deepcopy`).
4. Flat AST storage.
5. Separate flat IR with bitset dataflow.
6. Per-declaration fingerprints and memory-mappable caches.

Steps 1-3 are expected to reduce Python compile time; steps 4-6 mainly make
the self-hosted port a transcription rather than a redesign. No speedup is
claimed until measured with `tools/bench/benchmark_scalability.py` and
`tools/bench/benchmark_programs.py`.
