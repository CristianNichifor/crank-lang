# Views inside other values (design)

Status: partly built.

- Built: slices A1, A2 and B1, SPEC.md "Read-only views and origins" and [stored
  views](../reference/stored-views.md): `str` and constant records are plain values, and records and
  enums may hold records with views.
- Not built: arrays of such records (B2, E713 today), C0 (E112 today), containers of views (C1, C2)
  and slice D.

Written 2026-12-12 against commit 221dd91d. Continues the [stored
views](../reference/stored-views.md) page (slices 1 to 6). "Probe" is a small program run on that
commit; "prototype" is the same program on a throwaway copy of the compiler with the change
described. Sizes of work are **estimates**.

**Recommendation.** Three rules, built in this order, no new syntax:

| Case | Rule | New analysis |
| --- | --- | --- |
| (a) tables of literal text | `str` is always static, so it may be stored anywhere a number may; a constant table may hold records | none |
| (b) nested records, enum payloads, arrays | a value borrows what every part of it was **built** from | none for records and enums: the "holds a view" test becomes recursive |
| (c) `Buffer`, `List` | a container borrows everything ever **stored** into it, also by a callee | yes: stores are followed through calls |

Error payloads are a separate project (section 8); `fail` with a helper already solves the two-statement problem.

## 1. What works today

| Program | Result on 221dd91d |
| --- | --- |
| record with a `[]u8` field as local, parameter, result; payload of an enum; `Option(Entry)` | works |
| record with a view **and** an owner (`data: []u8, word: Buffer(u8)`) | works |
| record with a **`str`** field inside a record, enum payload, array, `[]Row` parameter or array result | works |
| `find(key) -> Option(Field)` with `Field { name: str, .. }`, then `Problem.WrongType { field }` | works: `config_check` needs no `Label` enum for this part |
| `Buffer(str)`, `Buffer(Row)` where Row has a `str` | E122 |
| `const T: [1]Row`, also with only numbers in Row; `const T: str` | E705 |
| view record in a record; enum with a view in a record or in another enum | E713 |
| `[1]Entry`, `[]Entry`, `Buffer(Entry)` / `[1][]u8` / `Buffer([]u8)` | E713 / E120 / E122 |
| enum with a view in one variant and an owner in another | E713 |
| `f(mut cursor, text)` when `cursor` borrows `text` | E112, though the call cannot write `text` |

So a local table of names exists today, but is rebuilt on each call and cannot reach a `Buffer`.

## 2. Why the rest is refused

| Refused | Safety reason? | Evidence |
| --- | --- | --- |
| `str` in a `Buffer` | No. A `str` comes only from a literal (SPEC, "`view(s)` on a `str`"), so it cannot dangle. The storage classifier (`_storable`) has no case for it | prototype: `Buffer(Row)` and `owned_list.List(Row)` right on four backends |
| records in a `const` table | No. Only integers and bools are folded and emitted | E705 in the constant evaluator |
| nested records and enums | No. `view_record` and `view_enum` look one level deep, so a second level would go unseen; E713 stands in for that | prototype, section 4 |
| arrays of view records | Yes, until the array literal passes on origins | prototype without analysis returns a view of a dead local |
| `Buffer(Entry)` | Yes. Origins are fixed when a binding is made; a push adds one later | prototype without analysis, next table |

With storage allowed and **no** new analysis, these programs were accepted, so (c) must not ship before its analysis:

| Program | What happened in the interpreter |
| --- | --- |
| push a view of an inner-scope buffer, read after the scope; the same through a callee or a generic | "Use of released buffer" |
| push a view, then `eat(move source)` or `arena_reset`, then read | "Use of released buffer" |
| push a view, write the source, read | the new byte is seen |
| push a view of a loop local; return the buffer from the function that owns the bytes | reads storage that ended |

## 3. Rule A: literal text is a plain value

**A `str` is a pointer and a length to bytes that live for the whole program. It is stored, copied and dropped like a
number.**

- A1: `str` becomes storable: `Buffer(str)`, `Buffer(Row)`, `List(Row)`.
- A2: a constant may be a record, an enum value, a `str`, a `[]u8` literal, or a fixed array of them, if every leaf is
  a constant: `const FIELDS: [2]Field = [2]Field { Field { name: "port", low: 1, high: 65535 }, .. }`.

| Attack surface | Why it holds |
| --- | --- |
| Lifetime, arena reset, tasks, closures, generics | no storage ends, so there is nothing to pin or to track |
| Move and Cleanup | a `str` owns nothing. A constant of a type with a `Cleanup` impl or an owner stays E708, or every read would make a second owner |
| Writes | `str` bytes have no writable route (E110, E170, E171); a constant is E110 |
| `[]u8` fields of a constant | the read has the existing origin `STATIC`, which already refuses `mut []u8` |

**Condition to keep:** no later feature builds a `str` from run-time bytes (`Text` is the owned type). A1 adds this to SPEC.

## 4. Rule B: a built value borrows what its parts borrow

**A type holds a view if any field, payload or array element does, at any depth. The origins of such a value are the
union of the origins of its parts, fixed when it is built. Every existing rule then applies to the whole value.**

| Operation | Origins |
| --- | --- |
| build a record, variant or array | union of the parts |
| read `p.cursor`, match an arm, destructure, copy, move | those of the whole value |
| view of an inline or owned part, `p.cursor.buf[0..]` | those, plus `p` itself (`stored_inside`, unchanged) |
| `p.cursor = value` | `p` is a local: allowed if the value's origins are among those of `p`, or static, else E245. `p` is a `mut` parameter: only static, else E245 (next table) |
| `advance(mut p.cursor)` | allowed: a callee can rebind only within the origins it was given (E245) |

Soundness, as one invariant: **the recorded set contains every storage the value really borrows.** Building takes the
union, and a store is accepted only if the set already contains the new source. A source in the set was declared
before the value, so it outlives it. An extra entry costs precision only: two fields over two texts pin both texts.

| Concern | Why it holds |
| --- | --- |
| Closures, tasks | a view capture stays E713; a view in the result of `task.join` has no known origin and stays E171 |
| Move | moving the record keeps its origins; moving a **source** while the value is live is E715 |
| Cleanup | a value is dropped at its last use, and `eat(g.entry.n, move source)` in that same statement is E715 |
| Arena reset | liveness follows origins through every edge (`effective_live`), so a reset under a live value is E172 |
| Generic code | checks run per concrete copy; an uncalled template uses the same recursive test on its substituted fields |
| `mut []T` inside a nested value; contexts | stay E713: a copy of the inner record would be a second writer, and a context is not tracked by binding |

**Prototype result.** About 15 changed lines in `frontend.py`, `generic_data.py` and `origins.py` (the recursive test,
field assignment, destructured fields). No backend file changed.

| Check | Result |
| --- | --- |
| parser holding its cursor; three-level enum payload; `Option(Out)` | same output on interpreter, native, Clang Wasm, Direct Wasm |
| attacks R1 to R7, section 6 (21 programs) | all refused |
| attack R8: `fn f(p: mut P) { p.i = borrow_of(p.buf[0..]) }` | **was accepted and read released storage.** One id stands for a `mut` parameter's own storage and for what it borrows, so `p` could be made to view itself. The rule for `mut` parameters above closes it |
| the 273 fixtures `tests/reject/*view*.crk` | 265 unchanged; the other 8 exist to forbid this nesting and would become pass tests |
| a context holding a nested view | was accepted at first: the old E713 also guarded contexts. B1 must keep that check by itself |

Arrays and `[]Entry` need one more step: an array literal must return the union of its elements instead of
"temporary", and `view(rows)` borrows `rows` and what its elements borrow. The prototype did not include it.

## 5. Rule C: a container borrows everything stored into it

**The origins of a container are the union of the origins of every value stored into it anywhere in the function. Each
must be static, a read-only parameter, or a binding declared before the container in the same or an outer scope. A
function that stores one argument into another says so in its inferred summary, and the caller applies the same rule
to its own bindings.**

```text
fn lex(text: []u8, out: mut List(Token)) -> Error!void { .. }   // inferred: out borrows text
let text = view(source)
mut tokens = try owned_list.new(Token, mut heap)     // borrows source from here on
try lex(text, mut tokens)
```

- The set is per function, not per statement: a loop that refills a buffer after pushing a view of it is refused
  without a fixed point over the loop. Declare the container after the code that fills its source.
- "Declared before" is the rule that arena owners have already (`check_store_order`). Owners that die together go in
  reverse declaration order (SPEC, "Destruction"), so an element whose `Cleanup` reads its view still finds the bytes.
- The summary has the same shape as `Summary.stores` in `arena_provenance.py`: destination parameter to source
  parameters, solved with the return summaries. Removing elements never shrinks the set.

| Concern | Why it holds |
| --- | --- |
| Growth moves the elements | a view points into the source, not into the container: `tokens[i].name` borrows the source only. A view of the elements or of an inline part also borrows the container |
| A container that views itself, or two that view each other | refused: the source must be declared before the destination, and a view of a `mut` parameter's storage cannot be stored |
| Parameters | each needs **two ids**, "its storage" and "what it borrows" (attack R8). Without them `mut []Entry` cannot be sorted, and K5 cannot be told from a legal store |
| Indirect calls | function values take scalars (E711) and traits are resolved statically, so every store has a known summary. Foreign functions cannot take such a container |
| Closures, tasks | capturing such a container is E713. A `spawn` whose callee stores a view into a `mut` argument is refused at first; reading the container in tasks is sound, since its sources are pinned until the join |
| Move, return | origins move with the container; the result borrows read-only parameters only, or E713 |
| Cleanup, arena reset | the container owns only its slab. Source arenas are found through origins, the slab's arena through `arena_provenance.py`, as today |
| Generic code | `push(T, ..)` gets its summary per copy: empty for `u64`, "list borrows item" for `Token` |

The same rule lifts E245 for a `mut` local: `mut last = Token.End` may later hold a view, because a local is a
container of one.

**E112 must be narrowed first.** A second `lex(text, mut tokens)` passes `tokens` and the `text` it borrows. A `mut`
value whose views are all read-only writes only itself, so it conflicts with its own binding, not with its origins.

## 6. Attacks that must stay refused

`t` is a local array or buffer, `Out` holds `Entry`, `Entry` holds `name: []u8`. R1 to R8 are refused by the prototype
of rule B with the codes shown; the codes of K1 to K9 are proposals.

| Id | Reject example | Code |
| --- | --- | --- |
| R1 | return `Out` built over a local, or over a `mut` parameter | E713 |
| R2 | write `t[0]` while `Out` is live; the same with `Out` in an enum in a record, after `let e = o.entry`, after `let Out { entry, tag } = o` | E715 |
| R3 | `o.entry = Entry { name: t[0..] }` with `t` from an inner scope; from another parameter; in a generic `keep(T, box: mut Box(T), v: T)`; rebinding `o` over a loop local; `o.entry.name = t[0..]` | E245 |
| R4 | `eat(move source)` while `Out` is live; in the statement of the last use of a `Cleanup` type that reads its nested view | E715 |
| R5 | a nested record with `mut []u8`; an enum with `Out` and an owner; `Out` captured in an own fn; `Out` in a context | E713 |
| R6 | return a view of an inline array two levels down (E171); write it while viewed (E172) | E171, E172 |
| R7 | arena reset under a live `Out` (E172); `Out` out of `task.join` (E171) | E172, E171 |
| R8 | through a `mut` parameter, store in `p.i` a view of `p`'s own inline or owned bytes | E245 |
| K1 | push a view of an inner-scope buffer; directly, by callee, by generic | E713 |
| K2 | write, grow, move or `arena_reset` the source after a push | E715, E172 |
| K3 | push a view of a loop local, or refill one buffer per round and push its view | E713, E715 |
| K4 | return a container, or `[1]Entry`, over a local | E713 |
| K5 | push a view of the container's own inline bytes; store a view of one `mut` container in another | E713 |
| K6 | pop or index an element, end the source, read the element | E715 |
| K7 | store a new source through `for mut e in rows` or a `mut []Entry` parameter | E245 |
| K8 | `spawn` a call that stores a view into a lent container; a recursive function that stores on its second call only | E713 |
| K9 | constant with an owner or a `Cleanup` type; write to a constant's text | E708, E110 |

## 7. Cost

Rules B and C add no code on any backend. Rule A should emit less than today (not measured): a `static const` table
(native C, Clang Wasm), a data segment holding interned string addresses (Direct Wasm), one shared tuple
(interpreter).

| Measurement (prototype of rule B) | Result |
| --- | --- |
| one program with the record flat and nested, Direct Wasm `--release` | byte-identical (904 bytes) |
| the same, Clang Wasm | code section 239 bytes both ways |
| eight existing view, drop, closure and task fixtures, Direct Wasm, before and after | byte-identical |
| compiler work: function calls in `crank check`, three programs (cProfile) | +0.1 %, +0.5 %, +0.5 % |

`Buffer(Entry)` and `List(Entry)` ran correctly on all four backends with storage allowed, so rule C is checker work
only. Its compile-time cost is unmeasured: the store pass should run only in functions that touch a container holding
a view, and the recursive type test should be cached per type (the prototype did not cache).

## 8. Error payloads

Separate project, because the problem is representation, not lifetime. A payload changes the layout `{ code, value }`,
the register return on three backends, the `include` offsets, `==` and the messages, and may widen the result on the
success path. A view in it would also end the rule "an error path borrows nothing".

The reported problem is two statements at every failure. This works today:

```text
fn stop(c: mut Cursor, at: usize, why: Error) -> Error { c.fault = at return why }
..
if bad { fail stop(mut c, at, Error.BadNumber) }
```

With rule B the cursor and the report list can also sit in one `Check` record. Decision TE-3 of
docs/design/typed-errors-design.md ("not now") stands. If it is reopened, allow plain values only and measure the
success path first.

## 9. Other languages

| Language | Views in values and containers | Constant tables | Who catches a dangling view |
| --- | --- | --- | --- |
| Rust | anywhere, but each type carries a lifetime parameter: `Parser<'a>`, `Vec<Token<'a>>` | `const`/`static` with `&'static str` | the compiler, from annotated signatures |
| Odin | anywhere | constant and read-only compound literals | nobody; the programmer |
| Zig | anywhere | `const` arrays evaluated at compile time | nobody; debug allocators find some at run time |
| Go | anywhere | package variables, not constants | the garbage collector keeps the bytes alive, at the cost of retained memory; writes behind a slice are visible |
| Crank, proposed | anywhere but contexts and closures | rule A | the compiler, from inferred summaries |

What Crank gives up against Rust: one origin set per value, not one per field, and a signature that does not show what
is stored. The second is answered by the diagnostic, which must name the callee and both arguments: "lex stores a view
of text in tokens; source ends before tokens".

## 10. Slices

| Slice | Scope | Acceptance | Size (estimate) |
| --- | --- | --- | --- |
| A1 | `str` storable; SPEC sentence | `Buffer(Row)`, `List(Row)` on four backends; Direct Wasm of existing fixtures unchanged | 20 lines, half a day |
| A2 | constant records, enums, `str`, `[]u8` literals and arrays of them | table in read-only data on three backends, no store at the use site; import, export, shadowing; attack K9 | 250 lines, 2 days |
| B1 | recursive test for records and enums; field assignment; contexts keep E713 | parser and token fixtures on four backends; R1 to R8; the 8 fixtures turned into pass tests | 60 lines, 1 day |
| B2 | two ids per parameter; arrays and `[]Entry`; `view(rows)` | sort and search of `[]Entry`; `p.i = p.j` in a callee; K4 for arrays, K7 | 200 lines, 2 to 3 days |
| C0 | E112 narrowed for `mut` values with read-only views only | `f(mut cursor, text)` passes; a record with `mut []T` still E112 | 40 lines, half a day |
| C1 | containers in one function, `mut` locals that grow | K1 to K3, K5 and K6 without calls | 250 lines, 2 to 3 days |
| C2 | store summaries through calls, generics, recursion; storage is enabled here | K1 to K8; `List(Token)` lexer; instruction counts unchanged | 300 lines, 3 days |
| D | `config_check` rewritten over A2, B1, C2 | same output as its oracle; `Label` and `label_text` gone | 1 day |

A1 and B1 together remove most of the reported gap. C1 stays behind E713 until C2 lands, so no half-checked container
is ever accepted.

## 11. Questions for the owner

| Id | Question | Recommended answer |
| --- | --- | --- |
| V1 | Is `str` static for ever? | Yes. It makes rule A free; run-time text is `Text` or `[]u8` |
| V2 | Name fields in examples and `core:`: `str` or `[]u8`? | `str` when the text is always a literal, `[]u8` when it is a piece of input |
| V3 | One origin set per value, or one per field? | Per value. Per field is more precise but makes summaries and messages much larger; revisit with a program that needs it |
| V4 | Stores inferred from the body, not shown in the signature? | Yes, as for returned views today; show them in `crank effects` and in editor hover |
| V5 | Source must be declared before its container? | Yes. Same rule as arenas, and it keeps `Cleanup` of elements simple. Relax later for elements without `Cleanup` |
| V6 | Nest records with `mut []T` (a parser holding a `Writer`)? | Not in these slices; pass the writer as a parameter |
| V7 | Error payloads now? | No. Document `fail stop(..)` in the guide |
