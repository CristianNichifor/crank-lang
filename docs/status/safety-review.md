# Safety review: what was attacked and what is left

Status: started 2026-12-14. This page collects the evidence for item F22 of the
[completeness checklist](completeness.md): someone who did not write the checks
attacks ownership, origins, cleanup and the `unsafe` border on four backends.

The reviewer so far is an agent inside the project. These results are evidence;
they do not close F22.

The hashes name the commits that were attacked. Most are branch commits, which
`dev` holds only squashed.

## Areas

| Area | Attacked at | State |
|---|---|---|
| Borrowed data: stored views, origins, view results, target files, large arrays | 08e7d3ef | done; findings 1 to 5 |
| Redirected `mut` slices keep their storage in place | 59dbcfc5, 12bb7ea6 | at 59dbcfc5, 771 random programs with a bad access were refused; at 12bb7ea6, about 110 hand programs and no finding. Open: random programs at 12bb7ea6, and the accepted ones on the backends |
| `allocator_of` and arena origins | 097dd091, a2028b13 | no unsound program; not tested: a custom native provider or tasks with the one-line form |
| Tasks and spawn rules | 99a3b016 | 1,520 random programs compared with a model, and ThreadSanitizer |
| File capabilities | c5052f9d | no escape, loss or leak; six smaller findings, reported |
| Files on WASI | f81266fd | reviewed |
| C exports | 4c8dd10f, db244898 | reviewed, failing cases added as tests |
| Facts given to Clang, permissions | 31d6210a, fb9a534e | reviewed once, without random programs in release mode |
| Removed bounds and overflow checks | f31bb101, 911f9447 | findings 6 to 8, corrected; open: random programs in release mode and on Clang Wasm, `--no-trap` builds |
| `unsafe`: `Ptr`, `c.slice_from`, C imports and callbacks | | open; the text on aliasing and provenance is missing too |
| Cleanup and ownership: partial moves, failure in the middle of construction, `Drop` order | 6e4ea52b, 536e3c52 | partly; open: random programs compared with a model |
| Slabs, pools and ids | f31bb101 | 17 hand programs with a stale or foreign slab id, all refused; pools and random programs are open |
| Incremental compiler against a full check | | open: its reuse of origin checks was only read |

## Findings of the borrowed data review

| | Finding | State |
|---|---|---|
| 1 | Use after free: a buffer could grow under a `mut` slice redirected to it | refused since 59dbcfc5 |
| 2 | Safe code writes to read-only bytes, also of a string literal | refused since 12bb7ea6 |
| 3 | A whole array replaced under a redirected slice: the interpreter read the old array, compiled code the new one | refused since 59dbcfc5 |
| 4 | After 59dbcfc5, two gaps without a memory error: the rule does not hold over a loop that comes back, and a record with a `mut` slice and a read-only view of the same bytes changes that view | refused since 12bb7ea6 |
| 5 | Clang Wasm stops with R011 after 20 recursive calls that pass `[200]i32` by value; the other backends finish | closed by decision: Clang Wasm has the same 64 KiB stack as Direct Wasm; the program ends with R011 on both (tests/test_trap_reports.py) |

Finding 1, with `bytes` of the caller behind `out`:

```crank
fn rest(out: mut []u8) -> mem.Error!void {
    mut heap = system_allocator()
    mut own = try buffer_fill(mut heap, 64, 1 as u8)
    out = own[0..]
    try buffer_grow(mut own, 5000)
    let other = try buffer_fill(mut heap, 64, 5 as u8)
    out[40] = 99
    print(other[40], own[40])
}
```

Compiled code printed `99 1`: the write reached `other`.

Finding 2. With a literal as `text`, native code dies with signal 11 and the
other backends go on:

```crank
type Writer { out: mut []u8, n: i32 }

fn write(out: mut []u8, text: []u8) {
    out = text[0..]
    mut writer = Writer { out: out[0..], n: 1 }
    writer.out[0] = 65
}
```

## Findings of the removed checks review

Each is a check that compiled code left out although it could fail. The
interpreter stopped in every case. The corrections are on `fix/bounds-facts`.

| | Finding | Where | State |
|---|---|---|---|
| 6 | Out-of-bounds read and write: an index kept its proof after a loop left by label from an inner loop, or after a deferred call that writes the index | Direct Wasm | corrected by 26050ef0 |
| 7 | `i += 1` under `i <= 18446744073709551615` wraps to 0 | Direct Wasm; native and Clang Wasm since 8e95e25b | corrected by 8481a611 |
| 8 | `v = v * 10 + d` under a limit on `d` loses its check when the body writes `d` twice; with `i32` this is undefined behaviour in C, and release printed 4219603968 | all compiled backends | corrected by 911f9447 |

Finding 6, where `s` has four elements and `m` is 4:

```crank
assert(i < s.len)
outer: while n < 2 {
    n += 1
    while true {
        i = m
        if n == 2 { continue outer }
        break
    }
    i = 0
    assert(i < s.len)
}
s[i] = 9
```

Hand programs without a finding, on the interpreter, native debug and release,
Clang Wasm and Direct Wasm:

- loops left by `break`, `continue` and `catch`, and range loops whose end changes in the body
- an index changed by a call, a closure, an assignment of its record, or inside the condition itself
- lengths compared with each other, remaining lengths, and an index returned by a function
- sums of slices at their limit and one past it, for five integer types and for counters in an array
- values narrowed by a comparison, casts, squares under `sqrt`, and counts of recursive calls
- ranges `a..a + k` and indexes `i - k` that wrap
- two arguments over one place, which would break `restrict`: refused by the checker

At 911f9447, 6,300 generated tests gave the interpreter's result on Direct
Wasm, 4,048 of them also on native debug. The same generators report findings
6 and 8 on f31bb101.

## Method

A generator writes random programs together with a small memory model. The model
knows for every view its storage, that storage's version, and the expected result.

- The model sees a stale access: the checker must refuse the program.
- The model sees none: an accepted program must give the model's result on the
  interpreter, native, Clang Wasm, Direct Wasm and an AddressSanitizer build.

At 08e7d3ef this covered 2,024 programs with views. All 924 with a stale access
were refused, and 515 accepted ones gave the expected result on native, the
sanitizer build and the interpreter; about half of them also ran on both Wasm
backends. The generators are not in the repository.
