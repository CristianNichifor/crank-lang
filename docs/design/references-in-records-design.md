# References in records: `ref T` as a field

Status: partly built.

- Built: slices 0 and 1 ([stored views, "Reference fields"](../reference/stored-views.md#reference-fields) and SPEC.md),
  approved by the owner on 2026-12-25.
- Slice 2 supports disjoint field loans. Slice 3 extends shared fields to generic records.
- The [formatter and build tool](reference-field-applications.md) use concrete fields from slice 4.
- Not built: slice 5 remains deferred.

The text below is the proposal as it was written against commit c1bf1cbe, before the compiler changed;
section 10 says what the built slices differ in. Continues [stored views](../reference/stored-views.md) (slices 1 to 7) and
[views inside other values](views-in-values-design.md). "Probe" is a small program run on that commit. "Prototype" is
the same program on a throwaway copy of the compiler with 14 changed lines in three files (section 10). Sizes of work
are **estimates**. Section 11 separates what was run from what is believed.

**Recommendation.** Allow `ref T` as a record field, with the rules a `[]T` field has today. Do not build `mut T`
fields now. Keep such a record out of enum payloads and type arguments, so that
[`Option(ref T)`](optional-references-design.md) stays unbuilt as the owner decided. No new syntax, no new code in any
backend.

## 1. The gap

```text
type Run { host: ref Host, options: ref Options }
```
```text
error[E172]: Borrowed results cannot be nested or stored in value types
```

Probe on c1bf1cbe: still refused. A record may hold `[]u8` and `mut []T`
([stored views](../reference/stored-views.md)), and since the trait work it may hold `ref dyn Trait` and
`mut dyn Trait` ([borrowed dispatch](../reference/borrowed-dispatch.md), "Shared record fields"). It may not hold a
plain `ref T`. So what every function of a program reads (the host, the options, two open folders) travels as
separate parameters.

Two ways round exist today, and both were probed:

| Way round | Result on c1bf1cbe |
| --- | --- |
| a slice of one element, `host: []Host`, read as `run.host[0]` | works for plain data; **E120** when `Host` owns storage, which a host, a plan and a folder all do |
| move the owners into the record, `Run { host: move host, options }`, pass `ref Run` | works, but only one record can own a value, and a `ref` parameter cannot be moved in at all |

## 2. Evidence

Counts are of `applications/` on c1bf1cbe and of `applications/text_diff` on `feat/text-diff-clean` (9e6f207d): 756
functions. Twelve have six or more parameters.

### 2.1 `text_diff/main.crk`, rewritten and compiled with the prototype

Before, as it is in the program:

```text
fn enter(host: ref core_host.Host, report: mut Report, chosen: ref arguments.Options, old: ref core_host.DirectoryAccess,
         new: ref core_host.DirectoryAccess, walk: mut tree.Walk, below: []u8, in_old: tree.What, in_new: tree.What) -> Failure!void
fn compare_entry(host: ref core_host.Host, report: mut Report, chosen: ref arguments.Options, old: ref core_host.DirectoryAccess,
                 new: ref core_host.DirectoryAccess, walk: mut tree.Walk, entry: ref tree.Entry) -> Failure!void
..
        return compare_folders(host, mut report, chosen, old, new)
```

After:

```text
// What every step reads: the host and what the user chose.
type Run { host: ref core_host.Host, chosen: ref arguments.Options }

// The two folders that are compared, and the run they belong to.
type Sides { job: Run, old: ref core_host.DirectoryAccess, new: ref core_host.DirectoryAccess }

fn enter(at: ref Sides, report: mut Report, walk: mut tree.Walk, below: []u8, in_old: tree.What, in_new: tree.What) -> Failure!void
fn compare_entry(at: ref Sides, report: mut Report, walk: mut tree.Walk, entry: ref tree.Entry) -> Failure!void
..
        return compare_folders(Sides { job: Run { host: ref host, chosen: ref chosen }, old: ref old, new: ref new }, mut report)
```

| Function | Parameters before | After (compiled) | With `mut T` fields as well (not compiled) |
| --- | --- | --- | --- |
| `enter` | 9 | 6 | 4 |
| `compare_contents` | 8 | 7 | 6 |
| `compare_entry` | 7 | 4 | 2 |
| `compare_folders` | 5 | 2 | 1 |
| `compare_named_files` | 5 | 4 | 3 |
| sum | 34 | 23 | 16 |

- The five signatures shrink from 1,008 to 580 characters. The longest line of the file goes from 247 to 194
  characters, and lines over 160 characters from 6 to 2.
- **No lines are saved.** The file grows from 278 to 286 lines: two declarations with their comments, and two
  `let chosen = at.job.chosen` lines. The gain is in what a reader must hold in mind at each call, not in size.
- Measured: the same output and exit status as the original on four runs (two folders, two files, equal folders, a
  missing file). Release build: 111,521 and 111,721 bytes of text, 494.4 thousand user instructions both ways (three
  runs each, the ranges overlap). Debug build: 690,763 and 681,779 bytes.

### 2.2 The other programs (estimates, not compiled)

| Place | Today | With `ref` fields | Helps? |
| --- | --- | --- | --- |
| `build_tool/main.crk`: nine functions take `host: ref Host, plan: ref read.Plan, build: mut/ref Build`; `plan` left `Build` because of build-tool gap 2 | 3 to 5 parameters each | `Build { host: ref Host, plan: ref read.Plan, .. }`: two fewer in each, 18 in all | yes, with section 3.5 (fields lent apart). But gap 2 is closed on c1bf1cbe (next row), and `main` has both values by value, so here they could also be **moved** into `Build` today |
| `formatter/syntax/source.crk`: `let tokens = view(scanned.tokens)`, `let comments = view(scanned.comments)`, then `lexer.Code { source, tokens, comments }` (formatter gap 8, E714, still there on c1bf1cbe) | an extra `let` for each field, at 4 places (the report's count) | `lexer.Code { source, scanned: ref scanned }` (prototype: accepted in a small copy of the case) | yes |
| `formatter/main.crk`, `format_file` | 6 | 4 with `Job { host, root }` | a little |
| `text_diff/compare/unified.crk`, `add_hunk` | 7 | 5 with `Pair { left: ref Text, right: ref Text }` | a little |
| formatter gap 9 (reading `text` after `step(mut c)`, E172, still there) | 1 place | unchanged: it is about a `[]u8` copied into a record. The same program with a `ref` field passed in the prototype, which is a difference between the two kinds of field that slice 1 must explain or remove | **no** |
| build-tool gap 2 (`let target = ref build.plan.targets[at]`, then `mut build.done`) | 2 places | **gone on c1bf1cbe**: the probe passes, a local `ref` of a field locks that field only. With `plan: ref Plan` in a `mut Build` the same function passes in the prototype | not needed |
| `problems: mut Buffer(model.Problem)`, a parameter of 14 functions of `build_tool` | 14 | unchanged: it is written, so a `ref` cannot hold it | **no** |
| `kv/main.crk` `run_line` (6: four `mut`, one `ref`), `search/main.crk` `search_text` and `say_line`, `text_diff` `advance` and `compare`, formatter `arithmetic` and `combine` | 6 or 7 | unchanged: their parameters are written, or are numbers and slices | **no** |

So of the twelve long signatures, five get shorter, and seven do not. `ref` fields remove the parameters that are
read by everyone. The parameters that are written stay. Only `text_diff` cannot do without: its host is used by
`main` after the run, and its folders are moved by a `defer`, so neither can be moved into a record.

## 3. The rule

**A record may hold `ref T` fields. Each is set when the record is made, with `ref place`, and never changes. The
record borrows every place its fields name: until the last use of the record, and of everything taken from it, those
places are not written, moved or lent `mut`. The record is a local, a parameter, a result built over read-only
parameters, or a field of another record. It is never an element, a payload, a capture or a context field. It owns
nothing it refers to.**

In one line: a `ref T` field is a `let r = ref place` that lives as long as the record.

### 3.1 The field

- `host: ref Host`. `T` is what a `-> ref T` result allows today: any storable type, also one that owns storage. Not
  a slice, not a `ref`, not a record that holds views (E172, "A borrowed result requires a storable pointee type").
  To bundle two such records, nest one by value: `Sides { job: Run, .. }` copies two pointers.
- The initialiser is `ref place`. The place is a local, a parameter or a reference the function has, or a field or
  element of one: `ref host`, `ref build.plan`, `ref rules[i]`. A temporary is refused (E122 today, "A borrow requires
  a stable local, parameter, or alias place"). Decision R2 asks whether a bare name should also do.
- Reading: `run.host.id`, `flush(run.host, mut report)`, `let h = run.host`, and a pattern `let Run { host, options } = run`. Each
  gives a `ref Host` with the origins of the record.
- The field is fixed: `run.host = ref other` is E245, as for a view field. Nothing is written through it (E110), no
  `mut` is lent through it (E103), and no owner is moved or copied out through it (E160, E122).

### 3.2 Where the record may be

| Place | Allowed | Otherwise |
| --- | --- | --- |
| `let` or `mut` local; a copy `let again = run` | yes; a copy borrows the same places | |
| parameter by value, `ref` or `mut`; a literal as a `ref` argument | yes | |
| result, `E!Record` | yes, when every field borrows a `ref` or `[]T` parameter or static bytes | E713 over a local, a `mut` parameter or a parameter passed by value |
| field of another record | yes | a record with a `mut []T` field stays E713 there, as today |
| moved (`move run`) | yes; it still borrows what it borrowed | moving a referent while the record is live is E715 |
| array, slice of records, `Buffer`, `List`, `Map` | no | E713, E122 |
| context field | no | E713 |
| closure capture, `own fn` | no | E713 |
| enum payload, type argument (`Option(Run)`) | **no, by decision R3** | E172; the present rules would allow it |
| argument of a spawned task | yes: the task and its spawner read; nobody writes the referents until the join | E172; a referent that is not `task.Shareable` is E172 with the field named |
| result of a joined task | no | E171 |

### 3.3 What is locked, and until when

- Every place a field names is read-only from the literal to the last use of the record, of its copies, of fields
  taken out of it and of views and references that calls returned from it. This is liveness, not scope.
- The lock is on the whole binding. `Pick { item: ref build.plan }` locks `build`, so `build.count = 4` is E715
  while the record is live. A local `let p = ref build.plan` locks only that field today (decision R5).
- A record whose `Cleanup` reads a reference uses it until it is destroyed (stored views, slice 7). A referent may not
  be moved in the statement of its last use.
- A referent that owns storage is kept alive by the record: it is not destroyed at its own last use while the record
  is live. The end of the record runs no `Cleanup` of a referent.
- Reading a referent by its own name stays allowed: `print(host.id)` beside a live `run`.

### 3.4 Beside `mut []T` fields

A record may hold both: `Writer { limits: ref Options, out: mut []u8, used: usize }`. The existing rule covers it
unchanged: **no field may reach what a `mut []T` field can write** (E172 at the literal, E112 when a call makes the
record). `Pair { all: ref bytes, out: bytes[0..] }` is refused in either order of the fields. Such a record keeps the
limits of a record with a `mut []T` field: it is not nested, and as a result it needs `mut` slice parameters.

### 3.5 Fields are lent apart

Two fields of one record may be arguments of one call, also when one is `mut` (stored views, "lent apart"). Today a
record that reaches a `ref` is left out of that rule (`known_views` in `crank_lang/frontend/frontend.py`). With this
design it is in:

```text
type State { env: ref Options, text: []u8, out: Buffer(u8), at: usize }
fn step(s: mut State) -> Error!void { try emit(mut s.out, s.env, mut s.at) }
```

**A reference field never points into the record that holds it.** That is the invariant the rule needs, and it is the
one view fields have. It holds because the field is fixed when the record is made, the literal cannot name the record
it makes, a later assignment of the whole record may only borrow what the record was built over (E245), and a callee
cannot be handed the record and a part of it (E112). Section 6 lists the programs.

This is the form to use for state that is written: the record **owns** what it writes and **refers** to what it
reads, and travels as one `mut` parameter.

## 4. `mut T` fields: not now

Recommendation: do not build `report: mut Report` in these slices. Refuse the spelling today (below).

For it: in `text_diff` it would remove 7 more parameters from the five functions (section 2.1, last column), and it is
the only thing that would help `problems: mut Buffer(Problem)` in `build_tool`.

Against it:

1. **It is a different kind of loan.** A `mut []T` field can write elements. It cannot grow, replace or free the
   storage (SPEC, "Evaluation and cleanup"). A `mut T` field to an owner can do all three, so every view that was ever
   taken from the referent is at risk, not only the elements.
2. **The record becomes a writer.** It may not be copied, nested, captured or given to two tasks. Those limits exist
   for `mut []T` fields, and `mut dyn Trait` fields are local only for the same reason ("The record stays local and
   cannot be copied, captured or returned"). A `mut T` record that may not be passed on would not serve the evidence.
3. **Results have no rule.** A record with a `mut []T` field is returned only when every `mut` parameter is a slice
   (E713), and `E!mut T` only from a function with exactly one `mut` parameter (E393). Neither fits two writable
   referents.
4. **One id per parameter.** A `mut` parameter stands for its own storage and for what it borrows (attack R8 of
   [views inside other values](views-in-values-design.md)). A write through a `mut T` field of a `mut` parameter is a
   write of the caller's referent, and the checker cannot tell it from a write of the record until parameters have two
   ids (slice B2 there, not built).
5. **There is a way without it.** State that is written goes into the record as an owner (section 3.5). Where the
   state must outlive the record, as `report` in `text_diff` does, it stays one `mut` parameter.

Found on the way: `type W { host: mut Host }` is **accepted today and the `mut` is ignored**. The field is a plain
`Host`. No program in `core/`, `applications/`, `examples/` or `tests/pass` writes it (grep). Slice 0 makes it an
error, so the spelling stays free for a later decision.

## 5. What the compiler does

A `ref T` field makes its record a view-carrying record. From there the existing analysis does the work:
`crank_lang/semantics/origins.py` gives the record the origins of its fields, pins them while it is live (E715), and
refuses the escapes (E713). The prototype shows where the code asks for a slice by name and must also accept a
reference:

| Place | Change | Without it (prototype) |
| --- | --- | --- |
| `valid_type` for a field (`frontend.py`) | admit `ref T` as the type of a record field | E172 |
| `holds_view` (`frontend.py`) | a `ref` field counts as a view | the record is not tracked at all |
| record literal, origins (`origins.py`) | a `ref` field adds its roots, like a slice field | a returned record is E713 always |
| record literal, sources (`frontend.py`) | the root of `ref place` is a source of the record | **a `mut` parameter could be made to refer to itself** (program S5) |
| field assignment (`frontend.py`) | `run.host = ..` is E245 | **accepted; the record then borrows storage it does not pin** (R1, S2, S3) |
| `bind_field` (`origins.py`) | a `ref` taken out by a pattern keeps the record's origins | **the referent could be written while the reference was read** (R4) |
| `known_views` and the E112 check of a call (`frontend.py`) | a `ref` field is lent apart; the check looks through the read of a reference | E112 on `emit(mut s.out, s.env)` |
| `verify_ir` (`ir/ir_verify.py`) | a `ref` field of a record is legal IR | I001 |
| `impl Equal for Run from fields` | refuse it (E237): a reference has no equality (SPEC, "no pointer identity API") | **accepted, and the backends disagree**: the interpreter compares the referents, the three others the addresses. Not fixed in the prototype |

The first three bold rows were accepted by the first four-line prototype and are refused by the 14-line one. The
fourth was found last and is open in it. They are the reason for the review in slice 1: `origins.py` has 43 places that name `"slice"`, `frontend.py` has 87, and each must
be read once with a `ref` field in mind.

## 6. Soundness

All programs share this start. `h` is a `Host`, `o` an `Options`, `r` is `Run { host: ref h, options: ref o }`.

```text
type Host { id: u64, names: Buffer(u8) }
type Options { depth: u64 }
type Run { host: ref Host, options: ref Options }
fn go(run: ref Run) -> u64 { return run.host.id + run.options.depth }
fn eat(h: Host) { }
```

"Refused" means refused by `crank check` of the prototype with the code shown. The codes are those of the checks that
exist; slice 1 may give some of them a better message.

### Escape

| Id | Program | Refused by |
| --- | --- | --- |
| E1 | `fn bad() -> Run { let h = ..; let o = ..; return Run { host: ref h, options: ref o } }` | E713, a returned record borrows a local |
| E2 | `fn bad(host: mut Host, o: ref Options) -> Run { return Run { host: ref host, options: ref o } }`; the same with `host: Host` by value | E713 |
| E3 | `type Outer { run: Run, n: u64 }`, returned over locals | E713 |
| E4 | `fn names_of(run: ref Run) -> []u8 { return run.host.names[0..] }`, then `return names_of(r)` with `h` a local | E171 |
| E5 | `fn host_of(run: ref Run) -> ref Host { return run.host }`, then `return host_of(r)` | E171 |
| E6 | `fn same(run: Run) -> Run { return run }`, then `return same(Run { .. })` over locals | E713 |
| E7 | `make(new_host(1), o)`: a record over a temporary; `Run { host: ref new_host(1), .. }` | E122 |
| E8 | `[1]Run { .. }`, `fn sum(rs: []Run)`, `buffer.reserve(Run, ..)` | E713, E713, E122 |
| E9 | `context App { run: Run }`; `context App { host: ref Host }` | E713; E172 |

### The referent is written, moved or replaced

| Id | Program | Refused by |
| --- | --- | --- |
| W1 | `h.id = 7 print(go(r))`; the same after `let r = make(h, o)`, with `buffer.push(mut h.names, 1)` | E715 |
| W2 | `eat(move h) print(go(r))` | E715 |
| W3 | `mut o = ..`, then `o = Options { depth: 9 } print(go(r))` | E715 |
| W4 | `let k = r.host eat(move h) print(k.id)`; `let k = host_of(r) eat(move h) ..` | E172 |
| W5 | `poke(mut h, r)`; `both(r, mut h)` | E715 |
| W6 | `defer print(go(r)) eat(move h)` | E715 |
| W7 | `Pick { item: ref build.plan }`, then `build.plan = ..` | E715 |
| W8 | `arena_reset(mut space)` while a record refers to a buffer of that arena | E172 |
| W9 | a record whose `Cleanup` reads `self.host.id`, then `eat2(g.n, move h)` in the statement of its last use | E715 |

### The record is changed to refer elsewhere

| Id | Program | Refused by |
| --- | --- | --- |
| R1 | `r.host = ref h2` | E245, fixed at construction |
| R2 | `if .. { let h2 = ..; r = Run { host: ref h2, options: ref o } }`; the same in a `for` body | E245 |
| R3 | `fn tie(s: mut S, o: ref Options) { s = S { .., r: ref o } }`, called with an inner local | E245 |
| R4 | `let Run { host, options } = r h.id = 4 print(host.id)` | E172 |

### A record that refers to itself (this is what "lent apart" rests on)

`type S { own: Host, r: ref Host }`, and `type T { box: Options, r: ref Options }` for the plain case.

| Id | Program | Refused by |
| --- | --- | --- |
| S1 | `S { own: move h, r: ref h }`; `S { r: ref h, own: move h }`, also in a function that returns it | E160; E172 |
| S2 | `fn tie(s: mut S) { s.r = ref s.own }` | E245 |
| S3 | `mut s = ..; s.r = ref s.own; s.own = new_host(3); print(s.r.id)` | E245 |
| S4 | `s = T { box: .., r: ref s.box }` for a local `s` | E245 |
| S5 | `fn tie(s: mut T) { s = T { box: .., r: ref s.box } }` | E245 |
| S6 | `tie(mut s, s.box)` with `fn tie(s: mut T, o: ref Options) { s = T { .., r: ref o } }` | E112 |

### Two fields over one storage

| Id | Program | Refused by |
| --- | --- | --- |
| A1 | `type Pair { all: ref [4]u8, out: mut []u8 }`, `Pair { all: ref bytes, out: bytes[0..] }`; the fields in the other order | E172, two fields would reach `bytes` |
| A2 | `fn pair(box: ref Box, out: mut []u8) -> Pair`, called as `pair(b, mut b.bytes[0..])` | E112 |

### An element that moves

| Id | Program | Refused by |
| --- | --- | --- |
| B1 | `let p = Pick { item: ref list[0] }`, then `buffer.push(mut list, ..) print(p.item.depth)` | E715: the buffer is pinned whole, so it cannot grow |
| B2 | `fn work(items: mut []Options)`: `Pick { item: ref items[0] }`, then `items[0] = ..` | E715 |
| B3 | `mut keep = Pick { item: ref first }`, then `for item in list { keep = Pick { item: ref item } }` | E245 |

### Owners behind the reference

| Id | Program | Refused by |
| --- | --- | --- |
| O1 | `r.host.id = 9` | E110, borrowed results are read-only |
| O2 | `bump(mut r.host)` | E103 |
| O3 | `eat(move r.host)`; `eat_bytes(move r.host.names)` | E103; E160 |
| O4 | `let n = r.host.names`; `let again: Host = r.host` | E122; E103 |
| O5 | a referent with `Cleanup`, three records over it | run: its `Cleanup` printed once per host, on four backends and under the sanitizers |

### Tasks

| Id | Program | Refused by |
| --- | --- | --- |
| T1 | `let a = try spawn tasks, make(h, o)`, then `let out = try task.join(move a)` | E171, a joined result has no known origin |
| T2 | `let a = try spawn tasks, go(r)`, then `h.id = 9` before the join | E172, "Cannot change or move h while task a reads it" |
| T3 | `spawn tasks, go(r)` and `spawn tasks, poke(mut h)` | E172 |
| T4 | `type Env { log: ref Log }` with a `host.Stream` in `Log`, lent to two tasks | E172, "Env is not task.Shareable, field log is Stream, which has a position" |

Two tasks that only read through one record are accepted and run right.

### Closures and trait views

| Id | Program | Refused by |
| --- | --- | --- |
| C1 | `closure_in(mut space, fn [copy r]() -> u64 { return r.host.id })` | E713 |
| V1 | `impl Read for Run`, then `dyn(Read, ref r)` | E228, a trait receiver has no views |

A closure that does not escape may capture the record by `ref` (`each(3, fn [ref r, mut total](i) { .. })`): accepted,
and it runs right.

### Identity

| Id | Program | Refused by |
| --- | --- | --- |
| I1 | `print(r)` | E193 |
| I2 | `impl Equal for Run from fields`, then `a == b` | **nothing yet.** Two records over two equal referents are equal on the interpreter and unequal on the other three backends. Slice 1 refuses the impl (E237), and `Hash`, `Ordered` and `Describe` with it |

## 7. `Option(ref T)` by another door

The owner decided not to build `Option(ref T)` ([optional references](optional-references-design.md)). This design
would bring it back if nothing were done: a record with read-only views may already be an enum payload and a type
argument (stored views, slices 5 to 7), so

```text
type Found { options: ref Options }
fn find(list: ref Buffer(Options), depth: u64) -> option.Option(Found)
```

**is accepted by the prototype and runs.** It is `Option(ref Options)` with one more word at each use.

The design therefore refuses it, as decision R3: a record that reaches a `ref T` field is not a payload of an enum and
not a type argument (E172). This is one test where the other two are made. `E!Record` stays allowed, as `E!ref T` is
today. The reasons of the earlier decision still hold: no program needs it, and the one form that is missing
("remember a place while a loop goes on") is refused by E245, not by the type.

If the owner lifts R3 later, the checker cost is nothing, since the prototype already has it. The layout is then a tag
and a pointer, 16 bytes, not the 8 of a null pointer.

## 8. Cost

| | Representation of a `ref T` field | Change needed |
| --- | --- | --- |
| Native C, Clang Wasm | a pointer in the struct: `Sides` with one nested `Run` and two references is 32 bytes in `module.layouts.json` | none |
| Direct Wasm | an address, as for a `ref` local | none |
| Interpreter | the reference value a `ref` local has | none |

The prototype changed no backend file, and its programs gave the same output on the four backends.

| Measurement | Result |
| --- | --- |
| `text_diff`, release, before and after the rewrite | text 111,521 and 111,721 bytes; 494.4 thousand user instructions each for a folder comparison |
| the same, debug | text 690,763 and 681,779 bytes |
| emitted C of `kv`, `search`, `build_tool` and `formatter` (no `ref` field), compiler before and after, same path, `PYTHONHASHSEED=0` | byte-identical (`module.c` and `module.h`) |
| compiler work, user instructions of `crank build --emit c`, least of two runs, before and after, in millions | `kv` 5,312.6 and 5,307.5; `search` 3,916.5 and 3,914.3; `build_tool` 9,161.7 and 9,162.1; `formatter` 17,957.1 and 17,965.2. The two runs of one side differ by as much |

Run time, believed and not measured beyond `text_diff`: a call passes fewer arguments, and a read of `at.job.host.id`
loads one more pointer than a read of a parameter. Both are small, and the optimiser removes most of either.

**For a program without such a field the compiler does nothing new.** The test "does this type hold a view" compares
one more name per field and is cached per type. No pass is added.

## 9. Alternatives

| Alternative | What it gives | Why not |
| --- | --- | --- |
| Do nothing | no risk | five of the twelve long signatures stay, and the next program that wants a bundle of what it reads meets E172 again (text-diff gap 3) |
| Context (`using`) | ambient values without parameters | a context cannot hold a view or a reference (E713, "a context is not tracked by binding"), so it would need the analysis this design avoids. It also hides what a function reads, and task code cannot take it |
| Pass a `ref` to a record of owners | works today (section 1) | a value has one owner. `host` comes in as a `ref` parameter and cannot be moved into a record. Two bundles cannot share `options`. Moving owners in and out is the partial-move gap (formatter gap 16) |
| View-only wrappers: `[]T` of one element | works today for plain data | E120 for a type that owns storage, which is the common case. `run.host[0].id` also reads badly and checks a bound |
| `mut T` fields at the same time | 7 more parameters in `text_diff` | section 4 |
| Lifetime parameters, as `Run<'a>` in Rust | one origin per field, results over any input | new syntax, and against "no lifetime annotations". Decision V3 of views in values chose one origin set per value |
| Wider `Option(ref T)` | optional lookups | decided against; section 7 |

## 10. Slices

Each can merge alone. Sizes are estimates.

| Slice | Scope | Acceptance | Size |
| --- | --- | --- | --- |
| 0 | Messages only. E172 on a `ref` field says "A record cannot hold ref T" and names this page. `mut` before a field type that is not a slice or `dyn` is an error | two reject fixtures; no accepted program changes (grep found no such field) | 15 lines, half a day |
| **1** | `ref T` fields in a record that is not generic: section 3.1 to 3.4. Payloads and type arguments refused (R3). The review of every `"slice"` test in `origins.py` and `frontend.py` | a pass fixture with the six tests of the prototype (copy and pattern; calls, results and nesting; references to elements; a writer; two tasks) on four backends and under the address and undefined-behaviour sanitizers. One reject fixture for each row of section 6 but S6 and the lent-apart case. The 463 fixtures `tests/reject/*{view,ref,borrow,dyn}*` unchanged. Emitted C of `kv`, `search`, `build_tool` and `formatter` byte-identical. `impl .. from fields` refused (I2). `tools/checks/ownership_programs.py` learns to put a reference in a record | 80 lines and tests, 2 days |
| 2 | Fields lent apart with a `ref` field in the record (section 3.5) | `emit(mut s.out, s.env, mut s.at)` on four backends; S1 to S6 as reject fixtures; `tests/test_field_borrows.py` extended; every module that mentions E112 run | 20 lines and tests, 1 day |
| 3 | Generic records, `Box(T) { item: ref T }`, and templates nothing calls (`generic_data.py`) | the rows E1, W1, R1 for an instance and for an uncalled template | 40 lines, 1 day |
| 4 | Use it: `text_diff/main.crk` as in section 2.1, `build_tool` with `host` and `plan` in `Build`, `lexer.Code` in the formatter | same output as before for each program; parameter counts of section 2 | 1 day |
| 5 | Only if R2 is answered with yes: a bare name as initialiser | `Run { host, options }` from `ref` parameters and from owners; a temporary stays refused | 30 lines, half a day |

**Built, slice 3.** A generic record may store `item: ref T`. The compiler
checks the field declaration and rechecks the concrete target at each
instantiation. The [generic fixture](../../tests/pass/generic-reference-fields.crk)
exercises the ordinary origin and lifetime rules. A reference-bearing
record still cannot be a type argument or an enum payload. The initializer
still requires `ref place`.

**Built, slice 2.** `tests/pass/reference-fields-beside-mut.crk`, `tests/reject/ref-field-beside-*.crk`,
`tools/checks/field_arguments.py`. S1 to S6 have their reject fixtures.

**Built, slices 0 and 1.** `tests/pass/reference-fields.crk`, `tests/reject/ref-field-*.crk` and `mut-field-*.crk`,
`tests/test_reference_fields.py`. What differs from the table and from the sections above:

- Slice 0 kept the code E172 for `mut T` as a field type and gave it its own message; the message for a `ref` field
  in a place that still refuses it names what is refused (a payload or a type argument).
- The four holes of section 5 are closed, each with a reject fixture: field assignment (`ref-field-assign*`), a
  reference taken out by a pattern (`ref-field-pattern-*`), a `mut` parameter rebuilt to refer to itself
  (`ref-field-self-rebuilt-*`) and `impl Equal ... from fields` (`ref-field-equal-from-fields*`; `Hash`, `Ordered` and
  `Describe` too, and `assert_equal` and the built-in `==` on such a record).
- **A fifth hole was found by attack and closed.** A call skipped arguments that are numbers or `bool` when it
  collected what its result borrows, but a `ref u64` parameter takes the number by address:
  `fn tie(s: mut Count) { s = make(1, s.count) }` made a `mut` parameter refer to its own field, and
  `return make(cursor.at)` returned a reference into a local record whose views were all static
  (`ref-field-self-number-argument*`, `ref-field-number-argument-escapes`, `ref-field-number-of-value-parameter`).
- **A sixth hole was older than reference fields and is closed for both.** `slab_clear` did not count as a write, so
  `let k = ref all[id] slab_clear(mut all)` and a push gave `k` another value (`slab-reference-cleared`,
  `ref-field-slab-cleared`). No memory was read outside the slab. `slab_push` changes the length, as `buffer.push`
  does, and is a write as well (`slab-reference-pushed`, `ref-field-slab-pushed`).
- **A seventh hole was older too.** Two view fields of one record were apart for tasks, also when both showed one
  `host.Stream` (`view-field-task-stream-twice`, `ref-field-task-stream-*`).
- Owners that get another value, lose a field or are taken by a deferred call came after the design. All three are
  refused while the record is live (`ref-field-referent-*`, `ref-field-cleanup-referent-deferred`).
- A constant is no place for `ref` (E714), and `tests/reject/capability-drop-guard.crk`, which expected E172 for a
  guard that holds `ref DirectoryAccess`, now holds a guard that is still unsafe (E715).
- `tools/checks/ownership_programs.py` writes such records (`--records` for every program).

**Build tool and formatter use.** See the [application measurements and probes](reference-field-applications.md).

**The smallest useful slice is 1.** It alone allows section 2.1. Slice 2 is what makes the `mut` state record work,
which `build_tool` needs.

Not in these slices: `mut T` fields (section 4), payloads and type arguments (section 7), a loan of one field instead
of the binding (R5).

The prototype patch is kept at `/tmp/claude-1000/s/057680018924/scratchpad/w-refdesign/prototype.patch` with its
programs beside it (`att/`, `pass/refs.crk`, `td-after/`). It is evidence, not a start for slice 1: it has no
messages, no generic case and no review.

## 11. Proven and believed

Proven, by running the prototype on c1bf1cbe:

- The gap exists (E172), and both ways round behave as section 1 says.
- Every row of section 6 but I2 is refused with the code shown, and the accepted programs of the pass file give the same
  output on the interpreter, native, Clang Wasm and Direct Wasm, and under AddressSanitizer and UBSan on native.
- 463 of 463 reject fixtures whose name has `view`, `ref`, `borrow` or `dyn` still fail with their expected code.
- `text_diff` compiles after the rewrite and behaves the same on four runs. Sizes and counts as in section 8.
- No backend file changes.
- `Option(Found)` is accepted unless it is refused on purpose.

Believed, not run:

- The other 1,056 reject fixtures, the unit suite and the corpus. A fixture that expects E172 for a `ref` field was
  not found by grep, but unit tests keep programs in strings: slice 1 must run every module that mentions E172, E245,
  E713, E714 and E715.
- The `build_tool` and formatter numbers of section 2.2.
- Generic records, module interfaces (an exported function that returns such a record), the incremental compiler,
  and the language server.
- That the list of section 5 is complete. Four holes were found by writing attacks, not by reading the code. The
  review in slice 1 and the random programs are there because a fifth may exist.
- Compile time beyond the four programs measured, and run time beyond `text_diff`.

## 12. Decisions for the owner

| Id | Question | Recommended answer |
| --- | --- | --- |
| R1 | Build `ref T` fields? | Yes, slices 0 to 2, then 4. The analysis exists; the change is small and no backend moves |
| R2 | Is the initialiser `ref place` only, or also a bare name as for a `ref` argument? | `ref place` only. A literal then shows what is borrowed and what is moved or copied, as `dyn(Read, ref x)` and `let r = ref x` do. A bare name can be added later without breaking a program |
| R3 | May such a record be an enum payload or a type argument? This is `Option(ref T)` with a wrapper | No. It keeps the earlier decision. Lift it only with a program that needs it |
| R4 | `mut T` fields? | Not now. Refuse the silent `mut` in slice 0. Look again when a program cannot use a state record that owns what it writes |
| R5 | Does a record that refers to `build.plan` lock `build` or only `build.plan`? | The whole binding at first, as a view record does. A local `ref` already locks one field; giving a record the same precision is a later slice, shared with view fields |
| R6 | May a function return such a record? | Yes, over `ref` and `[]T` parameters, as `-> ref T` and view records are returned today |
| R7 | May such a record be lent to tasks? | Yes, read by all, as a view is. Nothing new is shared: a referent that is not `task.Shareable` is refused |
| R8 | Which program is rewritten first? | `text_diff/main.crk`: it is measured here, and it is the report that asked |
