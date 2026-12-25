# Language direction: what to take, what to refuse, how to replace code step by step

Status: partly built.

- Built: items 1 to 3, 5, 7, 8 and 10 of the ranked plan: exports with data, C types in imports,
  emitted C as a product, errors and traps at the border, permissions, compiled interfaces ([module
  interfaces](module-interfaces-design.md)) and `crank bindgen`. Of item 11, the generated `ctypes`
  file and [a wheel recipe](../guides/calling-crank.md#python-wheel).
- Not built: item 6 in its first form ([keyed hash](keyed-hash.md)), item 9 (owned handles across
  the border) and item 12 (compile-time calls and `Columns(T)`). `restrict` on slices of item 4
  waits for its condition.

Research and proposal, 2026-12-12, base a8dfd900.

Scheduling update (2026-12-18): the [roadmap](../../ROADMAP.md#phases-ahead)
supersedes the performance-first recommendations below. Explicit SIMD comes
in phase A2; dedicated optimization follows phase E and precedes self-hosting.

Status note (2026-12-24): the text below describes a8dfd900. These statements no longer hold:

- Exports: `export extern "C" fn` passes slices, C records and typed errors, and `export fn` only
  lets another module import a function (SPEC.md, "C exports"). `crank build --emit c` and
  `--native-artifact static` exist, and native library builds write `module_ctypes.py`.
- C imports: `usize` and `u8` are accepted, `strlen` is declared with `Ptr(c.Char)`, `qsort` and
  `strtoll` build, `--link-library` links system libraries, and `...` is refused with E210.
  docs/reference/c-interop.md describes pointers and callbacks.
- Writing: `\xNN` escapes exist, `catch` gives a value in an expression (`f() catch 0`), and the
  expected type fills in enum type arguments (`return Option.Some(f)`).
- Tools and libraries: `crank api`, `crank bindgen`, explicit SIMD and `#line` mapping in debug
  builds exist.

How to read the evidence:

- **Probe**: a small program built and run for this document on that commit (Linux x86-64, Clang 22.1.8, GCC 16.2.1,
  rustc 1.99.0, Zig 0.17.1, Go 1.27.4, Python 3.14.0).
- **[n]**: a primary source read on 2026-12-12 (section 9). **(memory)**: not checked.
- Effort is an **estimate**: S is one pull request, M two to four, L five or more. Code marked *proposed* does not compile today.

## 1. The answer on one page

Crank's design is good. Its position is not yet: a new language is adopted inside programs that already exist, and
today **an existing program cannot pass a Crank function a slice, a record or a pointer**, only numbers. `export fn sum(values: []i32)` is refused
with B001, "Public exports currently require scalar parameters/results". Every other finding is smaller than this one.

| Area | Where Crank stands | Evidence |
| --- | --- | --- |
| Safety without lifetime annotations, no garbage collector | **strong** | ownership and origins, SPEC.md "Ownership", "Read-only views and origins" |
| Can refuse every operation that might trap (`--no-trap`) | **strong**: nearest relative is SPARK "silver" [1] | probe: E720 on an unproven `assert` |
| Runtime weight of a library | **strong**: plain C with no start-up call and no exported runtime symbols | probe: one `T` symbol in the object; GCC compiles the emitted `module.c` |
| Explicit allocation and capabilities | **strong** | SPEC.md "Host capability tokens"; `--memory-limit` |
| Syntax | **equal** | on one task: fewer tokens than Rust and Zig, more than Go and Python (docs/design/syntax-ergonomics.md, section 3) |
| Run time against C | **equal on five of nine programs, behind on four** | 0.84x to 1.05x; sort 1.39x, group-by 1.43x, word-count 1.45x, json 1.90x (ROADMAP.md, one noisy CI run) |
| Loops the CPU can do in parallel | **behind** | probe at a8dfd900: three of five simple loops are not vectorised; C vectorises its versions of those three. All five are since c2b6b394, native only (section 2) |
| Crank calls C | **partly**: works for C written for it, not for most real headers | probe: section 5.2 |
| C calls Crank | **behind every compared systems language** | probe: B001 for slices, records and errors |
| Compile time | **behind** | probe: a 552-line application takes 1.9 s to check and 6.9 s for a cold release build (machine under load, one run; direction only) |
| Network, processes, packages, macOS, Windows | **partial** | [Native C inputs](../reference/c-interop.md) support Linux ELF and macOS Mach-O objects and archives. See [platform coverage](../guides/ci.md). |

### The five changes with the highest value

| # | Change | Why it comes first |
| --- | --- | --- |
| 1 | **Export real functions to C**: slices, records and errors in, out and through a generated header | Makes "replace one function" possible in C, C++, Rust, Zig, Go and Python at once |
| 2 | **Match real C headers**: `size_t`, `char *`, `void *`, small integers, system libraries, then header import | `strlen` and `qsort` cannot be declared today |
| 3 | **Make the emitted C an official product**, with a static library and recipes for make, CMake, Cargo, Zig, Go and Python | The generated file already builds in each tool chain we tried (section 5.4). It needs a promise, recipes and a test |
| 4 | **Give the optimizer what the checker already knows**: equal lengths, bounded sums; no overlap only later (section 7) | Speed from facts C does not have, without new syntax |
| 5 | **Compile a module against the interfaces of its imports**, not their source | The one change that helps both large programs and the edit loop, and it does not wait for self-hosting |

### Where the current direction is weak or wrong

1. **Interop is planned in one direction.** docs/design/interop-design.md has slices for calling C, packages and Wasm. Its only
   word on exports is "This slice adds no export form" (section 2.2). No item in docs/status/completeness.md asks that another
   language can call a Crank library with data. F15 asks for a Wasm component first, which none of the code bases in
   section 5 needs for its first replaced function.
2. **`export` means two things** in the entry module: visible to importers, and a C symbol. docs/reference/collections.md says the
   second spelling is "to be chosen with the interop design", and the interop design does not choose it. The other door,
   `extern "C" fn` with a body, gets the C name but traps when a host calls it, and `module.h` does not list it (probe).
3. **The speed work chases single programs instead of general facts.** The lanes list map, sort and json. The probe shows a
   general loss: index loops over two slices, and every checked sum, stay scalar. The emitted C for a `mut []f64`
   parameter has no `restrict`, though the checker has proved it cannot overlap.
4. **Compile speed has a gate but no plan that changes its shape.** The gate stops it getting worse per line. The README
   says source checking and global analyses "still run" for a small edit. Waiting for self-hosting makes the
   constant smaller and leaves the shape.
5. **"Same on four backends" blocks tests at the border.** One `extern "C"` line makes `crank test` refuse the whole file on the
   interpreter (E212, probe). The answer is a pattern: logic in one file, border in another (section 5.3). It should be documented.
6. **Maps are open to chosen-key attacks.** The hash seed is fixed, and docs/design/keyed-hash.md says so itself. No
   network service should use `core:map` on outside input until that changes.

## 2. Scorecard

| Area | Best today | What makes it best | Crank has | Gap |
| --- | --- | --- | --- | --- |
| Performance | C, C++, Rust | mature optimizer input; Rust adds exclusivity, which lets values stay in registers and reads be removed [2] | emitted C through Clang `-O3`; link-time optimization | no `restrict` on slices; checks stop vectorising; no column layout; no SIMD |
| Memory safety | Rust; SPARK for proof | borrow checker; SPARK proves the absence of run-time errors [1] | ownership without annotations; `--no-trap` | a view cannot be stored in most containers (E713; a design exists); no contracts across calls |
| Errors | Zig, Rust | error sets known to the compiler; `?` and typed results (memory) | typed `E!T`, `try`, `catch`, `include` | errors carry no data; no trace of where they passed |
| Modules, large programs | OCaml, Go | OCaml: an interface file hides everything else and compiles to its own artifact [3]. Go: the compiler reads export data of direct imports only [4] | one file is one module; private by default; no cycles | no compiled interface; no way to review an interface change |
| Concurrency | Erlang (isolation), Go (ease), Rust (data races) | a failed Erlang process takes down nothing else; supervisors restart it (docs/design/concurrency-lessons.md) | scoped tasks, cancellation, deadlines, races refused | no channels; threads are native only; a trap ends the whole process |
| Compile time | Go; Zig is moving fast | Go's dependency rule [4]; Zig 0.17 offers incremental builds for most x86-64 Linux projects [5] | function and object reuse in sessions | about 1.0 s per native program against 0.09-0.15 s for C (ROADMAP.md) |
| Tooling | Go, Rust | one command for build, test, format, packages (memory) | build, test, fmt, fix, lsp, profile | no package manifest, no C header tool, no line mapping to `.crk` in debuggers |
| Syntax | Go and Python to learn, Rust to say much | few forms (memory) | short, and one way to do most things | small rough edges (section 3.3) |
| Interop | Zig, Swift, C++ | Zig compiles C and reads its headers; Swift can implement a C header and gets safe slices from annotated pointers [6][7] | pinned objects, layout checks, callbacks, header check | exports carry numbers only; imports miss the commonest C types |

**Vectorising probe.** Each module was built with `--release`, then `module.c` was compiled again with `clang -O3 -Rpass=loop-vectorize`.
The C column is the same loop in C with the same flags, for the rows where it was run. The last column is the repeat on
2026-12-14 at c2b6b394, after length facts and bounded sums landed ([ideas-review-2026-12.md](ideas-review-2026-12.md),
E1). Text elsewhere on this page that calls these loops scalar describes a8dfd900.

| Loop | Crank at a8dfd900 | C | Cause then | Crank at c2b6b394 |
| --- | --- | --- | --- | --- |
| `for mut v in out { v = v * 3.0 }` | vectorised | not run | no checks left | vectorised |
| count newlines in `[]u8` | vectorised | not run | the counter is proved bounded | vectorised |
| `for i in 0..out.len { out[i] = left[i] * 3.0 + right[i] }` after two length asserts | **scalar** | vectorised | the index checks on `left` and `right` stay; the asserts are not used as facts | **vectorised**: no index check is emitted |
| sum of `[]i32` into `i32` | **scalar** | vectorised | overflow check on each step | **vectorised**; a checked copy runs when the sum might overflow |
| sum of `[]i32` into `i64` | **scalar** | vectorised | same, though it needs 2^32 elements to overflow | **vectorised**; same checked copy |

## 3. What to take

### 3.1 Speed

| Idea, from | Mechanism | In Crank | Serves | Cost and risk | Effort | Needs | Syntax |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Exclusivity for the optimizer (Rust, C) | LLVM `noalias` promises that memory written through one pointer is not reached through another during the call [8]. Without it the vectoriser adds run-time overlap checks [9] | emit `restrict` for `mut []T`; source unchanged | speed beyond C | wrong if any safe path can overlap; `unsafe` authors are already bound by rule U6 | M | overlap tests as reject fixtures | none |
| Length facts (SPARK preconditions) | a checked condition at the top of a function is true below it | `assert(left.len == out.len)` removes the later index checks on `left` | speed, safety | more compile time; limit it to equalities and ranges of lengths | M | the existing check-elision pass | none |
| Bounded sums | a 32-bit value added fewer than 2^32 times fits in 64 bits, so test the length once | the `i64` sum above becomes vectorised | speed | must trap at the same inputs as today | S-M | SPEC.md "Bounded-loop accumulators" | none |
| Columns, "structure of arrays" (Odin, Zig) | each field in its own array; element access still looks like a record. Odin `#soa` [10], Zig `MultiArrayList` [11] | by hand today: `type Particles { x: Buffer(f64), speed: Buffer(f64) }` (probe: runs). *Proposed*: `Columns(Particle)`, with `for mut v in all.x` | speed, readable | one more container; views of a whole row are copies | M-L | one showcase that needs it | none; a compiler-known type |
| Portable SIMD (Zig, Mojo) | a vector type whose width is part of the type [12] | `base:simd`, already designed in docs/design/numerics-design.md section 7 | speed | work on four backends | L | after the three rows above, which help code nobody rewrote | none |
| Run ordinary code at compile time (Zig, D) | the compiler evaluates a pure function and stores the result | `const TABLE: [256]u32 = crc_table()` is E705 today | speed, short code | needs a step limit and a pure callee; types as values stay out | M | the interpreter, which exists; F9 to know a function is pure | none |

### 3.2 Scale, safety and modules

| Idea, from | Mechanism | In Crank | Serves | Cost and risk | Effort | Needs | Syntax |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Compiled interfaces (OCaml `.cmi`, Go export data) | importers read a small file with the checked signatures, not the source [3][4] | automatic, cached; holds types, effects, borrow rules and generic bodies | scalability | origins are inferred from bodies, so a body edit can change an interface; hash the inferred facts too | L | none | none |
| Readable interface (OCaml `.mli`) | a generated text of everything a module exports | *proposed* `crank api core/map.crk`; a test compares it with a committed copy | modularity, stable libraries | none at run time | S | none | none |
| Preconditions across calls (SPARK) | a caller must prove a callee's condition [1] | under `--no-trap`, a leading `assert` is allowed when every caller proves it; today it is E720 | safety, speed | messages must show the caller; keep to what the range pass can prove | M | length facts | none |
| Failure isolation (Erlang) | a part that fails is restarted from a clean state, with a limit on restarts | a worker process or a Wasm instance, not a language feature; a `core:process` helper with an explicit limit | reliable servers | a process is a heavy unit | M | `core:process` | none |
| Exclusive ends of a channel (Rust, Go) | one owner sends, one receives, the value moves | the later `core:sync` slice in docs/design/concurrency-design.md | scalability | deadlocks under the sequential runner must be errors | M | C4 of that design | none |

### 3.3 Interop, reading and writing

| Idea, from | Mechanism | In Crank | Serves | Cost and risk | Effort | Needs | Syntax |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Implement an existing C header (Swift 6.4) | `@c @implementation` supplies the body for a function that a header declares [7] | `export extern "C" fn` (section 5.1), checked by the existing `--foreign-header` | incremental rewriting | none when unused | M | none | none; a present form gets a meaning |
| Safe slices from annotated C (Swift) | `__counted_by` and `__noescape` on a C parameter give a bounds-checked overload [6] | `crank bindgen` turns such a pair into `[]T`; without the notes it stays a pointer | safety, less glue | few headers carry the notes; still a promise by C | S on top of bindgen | bindgen | none |
| Header to declarations (Zig, Rust, D) | Zig translates C in the build system and removed `@cImport` in 0.17 [5]; D compiles C and turns simple macros into constants [14] | `crank bindgen` run by hand, output committed, as designed. Zig's move supports this choice | easy integration | the AST dump of Clang can change between versions | M | complete C types | none |
| Build on import (Mojo, Python) | Mojo's import hook compiles a `.mojo` file when Python imports it [15] | later: `import crank_importer`; first a generated `ctypes` module | reach | Mojo itself calls this beta | S, then M | exports | none |
| Better first errors (Rust, memory) | name the habit the writer came with | `var total: i64 = 0` says "Label total must precede a while or for loop" (E114). Say "write `mut total`" | ease of writing | none | S | none | none |
| Infer enum type arguments in constructors (Rust, Swift) | the expected type fills them in | `return Option.Some(f)`; today E130 | ease of writing | one more inference site | S-M | none | none |

Two more small gaps, from writing `config_check`: string escapes such as `\xNN` are missing, and
`catch { }` works as a statement but not in an expression. Both are S.

## 4. What to refuse

| Idea | Attractive because | Why not |
| --- | --- | --- |
| Implicit context (Odin) | allocator and logger reach every call without being written; Odin passes it as a hidden argument [16] | hidden allocation and hidden control flow; foreign callers have no context to give |
| Direct C++ import (Carbon, Swift) | huge C++ code bases | needs a C++ compiler inside ours: templates, overloads, exceptions. Carbon has built its project around it and still names the end of 2026 as the soonest for 0.1 [17]. Use the C border |
| Stopping a panic at the border and going on | a host survives a bug in our code | cleanup did not run, so state is unknown. Rust also aborts when a panic reaches `extern "C"` [18]. Offer `--no-trap`, a report hook, or a separate process |
| Exceptions, unwinding through C | familiar | hidden control flow; costs tables in every frame |
| Reference counting with reuse (Koka, Swift) | no ownership to learn; Perceus reuses memory in place [19] | counts cost on every share; lock 1 forbids them. Ownership already gives in-place update |
| Colourless async with growable stacks (Go) | simple servers | a runtime in every program; breaks "zero cost when unused" and calls from C |
| Mailboxes and copied messages (Erlang) | full isolation | a copy and an allocation per message. Move ownership instead |
| Macros, or types computed by running code (Zig, Nim) | fewer features needed | errors appear far from the cause, and editors and compiled interfaces become harder. Take compile-time *values* only |
| Turning overflow checks off in release | closes part of the gap at once | two behaviours for one program. Prove checks away, or call `int.wrapping_add` by name |
| User-written `noalias` | quick wins | an unchecked promise. The checker already knows |
| A shared library ABI for Crank types | plug-ins | freezes layout before 1.0. The C border is the stable one |

### Design rules for new surface

- **Options are plain records with defaults** (a thread name, a stack size).
  No builder types and no type-level tricks to encode them.
- **One type per concept** (`Option(T)`, `E!T`). A new type must show why an
  existing one does not fit; a queue or channel type waits for a real program
  that needs it.
- **Old forms are deleted, not layered.** Before 1.0 there is no shim and no
  warning period (see docs/guides/versioning.md for what changes at 1.0).

## 5. Replacing code step by step

### 5.1 The rule: the C header stays the truth

In every language below the same thing has to work: the caller keeps its declaration, and the body moves to Crank.
*Proposed*, with no new syntax:

```text
export extern "C" fn checksum(data: []u8) -> u32 {
    return sums.checksum(data)
}
```

| Question | Rule (proposed unless marked) |
| --- | --- |
| Symbol and spelling | exactly `checksum`. `export fn` then means only "visible to importers", and the `uni_` prefix is gone (no warning period: nothing is kept before launch) |
| Who may call it | any host code, on any thread. Calling it while this thread is inside a foreign call made by Crank still traps, as public exports do today. An `extern "C" fn` without `export` stays a callback |
| Slices | `[]u8` becomes `const uint8_t *data, size_t data_len`, the rule imports already use. Borrowed for the call only. Any length with a null pointer except 0 traps |
| Text | `[]u8` plus length, never NUL-terminated by accident. `c.terminated_in(mut scratch, text)` (designed) makes the one copy visible |
| Records | `extern "C" type` by value, or `[]Point` as pointer and count. Layout asserts go into the header |
| Results that can fail | `ParseError!u32` becomes `int32_t config_parse(..., uint32_t *out)`; 0 is success, other values are named in a generated C enum. `out` is written only on success |
| Owned values | an opaque pointer plus a generated `parser_free`. Only Crank frees what Crank made. C memory stays with C |
| Callbacks | `CFn(fn(i32) -> i32)` plus a user pointer. Works today when Crank calls C and C calls back on the same thread (probe) |
| Threads | an export has no global state, so calls on different data are safe. Probe: 8,000 calls from four Python threads agreed. Two threads passing the same `mut` slice is the host's bug, as in C |
| Traps | the process ends by the trap signal, after a report with code, message and `.crk` line, in `--release` too. The host may take the report with `LIBRARY_on_trap(hook)`, which logs it; then the process ends (SPEC.md, "C exports"). For critical libraries, build with `--no-trap` |
| Unwinding and `longjmp` | must not cross a Crank frame, as today |
| Debugging | debug builds of native code and Clang Wasm carry `#line`, so a debugger stops at `.crk` lines; variables keep their C names. `--emit c` and release builds have none. What is open is in F12 |
| ABI stability | the generated header is the ABI. `crank api` plus a committed header makes a change visible in review. From 1.0, a language version per package, as Rust editions do [13] |
| Permissions | code called *from* Crank needs `extern` in `crank.toml` (docs/design/enforced-effects-design.md). The host itself is outside the table: it can do anything. An export cannot take `host: Host` (E325): C cannot hand over a capability |

### 5.2 What works today, by probe

| Code base | It calls Crank | Crank calls it | Missing | Smallest useful step |
| --- | --- | --- | --- | --- |
| C | numbers: yes. Data: only with the hand-over shim of 5.3 | yes: numbers, `[]T` of 32/64-bit values, callbacks (probe); bytes and C records (tests/test_c_interop.py) | exports with data; `size_t`, `char *`, `void *`, variadics | item 1 of section 7 |
| C++ | as C (probe) | plain `extern "C"` code without the C++ library; `std::vector` inside fails to link (probe) | a way to name `libstdc++`; exceptions must be caught in C++ | `--link-library stdc++` |
| Rust | as C (probe: shared and static library) | yes: a `staticlib` built with `panic=abort` (probe) | a Cargo recipe; a declaration file | compile `module.c` with the `cc` crate in `build.rs`; Cargo has the link instructions [20] |
| Zig | as C (probe: shared library, and `module.c` given to `zig build-exe`) | yes: `zig build-lib` (probe) | a `build.zig` recipe | add `module.c` as a C source |
| Go | as C (probe: shared library, and `module.c` dropped into the package) | yes: `-buildmode=c-archive` (probe), which brings Go's runtime | a `//go:generate` recipe | drop-in `module.c` |
| Python | numbers through `ctypes`; bytes through the same shim (probe) | not tried. Would mean embedding Python: refuse for now | generated module, wheel | generate `module.py` from `module.json` |

What fails when Crank declares real C functions (probe; `getpid` and `cbrt` work, with a dummy `--foreign-object`):

| Declaration | Result |
| --- | --- |
| `strlen(text: Ptr(u8)) -> u64` with `--foreign-header string.h` | E213: differs from the header, because `char` is not `u8` and `size_t` is not `uint64_t` in C's type system |
| result `usize`, parameter `u8` | E210 |
| `qsort(...)`, `strtoll(...)` | Clang error in generated code: the emitted C includes `stdlib.h`, which declares them differently |
| `...` | E002 |
| `/usr/lib/libz.so` as input | refused: only `.o` and `.a` |

### 5.3 Worked example: one C function replaced, built and run

The program reads standard input and prints a checksum. `main.c` never changes.

```c
/* main.c */
#include <stdint.h>
#include <stdio.h>
uint32_t checksum(const uint8_t *data, size_t length);
int main(void) {
    static uint8_t buffer[65536];
    size_t length = fread(buffer, 1, sizeof buffer, stdin);
    return printf("%08x %zu\n", checksum(buffer, length), length) < 0;
}
/* checksum.c, the function to replace */
#include <stddef.h>
#include <stdint.h>
uint32_t checksum(const uint8_t *data, size_t length) {
    uint32_t low = 1, high = 0;
    for (size_t i = 0; i < length; i++) { low = (low + data[i]) % 65521; high = (high + low) % 65521; }
    return high << 16 | low;
}
```

The logic is ordinary Crank, and its test runs without any C:

```crk test
// checksum.crk
export fn checksum(data: []u8) -> u32 {
    mut low: u32 = 1
    mut high: u32 = 0
    for byte in data {
        low = (low + (byte as u32)) % 65521
        high = (high + low) % 65521
    }
    return high * 65536 + low
}

test "known value" { assert_equal(checksum("Wikipedia"), 300286872 as u32) }
```

The border is the part that should disappear. Crank may not receive a pointer, so C parks it and Crank fetches it:

```text
// boundary.crk
import "base:c"
import checksum.{checksum}

extern "C" fn checksum_input() -> Ptr(u8);

export fn checksum_pending(length: u64) -> u32 {
    unsafe { return checksum(c.slice_from(checksum_input(), length)) }
}
```
```c
/* shim.c */
#include <stddef.h>
#include <stdint.h>
uint32_t uni_checksum_pending(uint64_t length);
static _Thread_local const uint8_t *pending;
const uint8_t *checksum_input(void) { return pending; }
uint32_t checksum(const uint8_t *data, size_t length) {
    pending = length ? data : (const uint8_t *)"";
    return uni_checksum_pending(length);
}
```

```text
$ cc -O2 main.c checksum.c -o before
$ printf Wikipedia | ./before
11e60398 9
$ crank test checksum.crk
PASS known value
$ clang -O2 -fPIC -c shim.c -o shim.o
$ crank build boundary.crk --target native --release --foreign-object shim.o -o out
$ cc -O2 main.c out/module.so -Wl,-rpath,'$ORIGIN/out' -o after
$ printf Wikipedia | ./after
11e60398 9
$ ./before < in.txt; ./after < in.txt          # 60,000 bytes of SPEC.md
1d9a73e4 60000
1d9a73e4 60000
$ gcc -O2 main.c shim.c out/module.c -Iout -o static && printf Wikipedia | ./static
11e60398 9
```

The last line matters most: no Crank library, no Clang, one generated C file in somebody else's build. With section 5.1 in
place, `shim.c`, `boundary.crk`'s `unsafe` block and the parked pointer are gone, and the border is three lines.
The shim still needs a thread-local and one extra call in each direction; this was not timed.

### 5.4 Build systems

| Build | Recipe | State |
| --- | --- | --- |
| make | a rule: `out/module.c: checksum.crk`, then the normal C rule | works by the commands above; needs a dependency file listing the imported `.crk` files |
| CMake | `add_custom_command(OUTPUT module.c module.h COMMAND crank build ...)` and the file in `add_executable` | works (probe) |
| Cargo | `build.rs` calls `crank build`, then `cc::Build::new().file("module.c")` | parts work (probe with `rustc` and a static library); Cargo itself not run |
| Zig | `module.c` as a C source | works on the command line (probe); `build.zig` not written |
| Go | commit or generate `module.c` in the package; cgo compiles it | works (probe) |
| Python | wheel with one shared library and a `ctypes` file. It uses no CPython ABI, so it needs a wheel per platform, not per Python version | `ctypes` works (probe); wheel not built. `ctypes.CDLL` releases the interpreter lock during the call [21] |

Work needed: `crank build --emit c` that writes only `module.c`, `module.h` and a dependency file; `--native-artifact static`; a rule that
emitted C is C11 for GCC and Clang; a CI job that runs this table. Committing `module.c` lets a project build without Crank installed.

### 5.5 From one function to a whole program

| Step | What moves | What must exist | Done when |
| --- | --- | --- | --- |
| 1. Function | one leaf function, no state, no allocation | exports with slices | old and new run on the same recorded inputs and agree |
| 2. Both at once | old body kept as a test oracle | `crank bindgen`, or three hand-written lines | a fuzz test compares them |
| 3. Module | all functions behind one header, with state in an opaque handle | owned handles, error codes, header check | the old `.c` file is deleted and its header is unchanged |
| 4. Turn the border round | Crank owns more callers than C does; `main` moves | complete C types, `--link-library` | Crank's `main` calls the remaining C |
| 5. Tighten | wrappers become `vendor:` packages; `extern` leaves the project's permission list | enforced permissions | `project = ["files", "output"]` compiles |

Choose first: parsers, decoders, checksums, compression, text scanning. They take bytes, return values and are where memory bugs live. Choose
last: code full of callbacks, shared mutable graphs or C macros. In Go and Python, replace loops over a whole buffer and
never a call per element, because each crossing costs more than a plain call (memory).

### 5.6 Wasm components as the second route

| | C border | Wasm component |
| --- | --- | --- |
| Data | shared memory, no copy | strings and lists are copied at each crossing (docs/design/interop-design.md 2.4) |
| A bug on the other side | can corrupt everything | stays inside its own memory; a trap ends one instance |
| Host languages | anything that calls C | the official guide covers C, C++, C#, Dart, Go, JavaScript, Python, Rust and MoonBit [22] |
| Crank today | section 5.2 | `--wasi` modules build (probe); components not tried, as no component tool is installed here |
| Use for | speed, step-by-step rewriting | plug-ins, code you do not trust, surviving a trap |

The guide now names WASI 0.3.2 as the stable release, with native async [22]. Our design weighs only 0.1 against 0.2. Keep
"0.1 first"; the adapter only wraps a 0.1 module and does not close F15. Read 0.3 before any native component work starts.

## 6. "Beat them", honestly

| Claim we can make | Against | Measured by | State |
| --- | --- | --- | --- |
| As fast as C on real programs | Clang and GCC, `-O3` | the nine competitor programs, wall time, five rounds, quiet machine | true for five of nine in one noisy run |
| Faster than plain C where the checker proves what C cannot say | C without `restrict` | the loops of section 2, instructions and time; also show C *with* `restrict` | not yet; item 4 |
| A library that provably cannot crash its host by a trap | Rust, Zig, Go libraries | a showcase decoder that builds with `--no-trap`, plus a fuzz run. Stack use needs its own bound | possible now for small code |
| No runtime to start, one C file to add | Go archives, Nim (needs `NimMain` [23]), Swift | size and exported symbols of the same function; the build table of 5.4 in CI | true today for number-only functions |
| Safe without lifetime syntax | Rust | the same five programs: annotations, `unsafe` blocks, tokens, and programs we must refuse | refusals are the honest half of this claim |
| Small edits compile in under 0.2 s in a 50,000-line project | Go, Zig incremental, Rust | tools/bench/benchmark_scalability.py, leaf edit and interface edit | far away; item 8 |
| Data races refused at compile time, with no runtime | Go, Zig, C | reject fixtures plus ThreadSanitizer on task programs | true in design; threads are native only |

Claims we should **not** make:

| Claim | Why not |
| --- | --- |
| "Faster than C" in general | C can be written to match whatever we emit, since we emit C |
| "Faster than Rust" | same LLVM and similar facts; we have no published comparison table |
| "Memory safe" without a condition | `unsafe`, `extern` and compiler bugs stay; there is no proof of the checker |
| "Scales like Erlang or Go" | no suspended tasks, no channels, no network library |

## 7. Ranked plan

Order is build order. "Before" means before the rest of the completeness list, "part of" names an item, "after" means after it.

| # | Item | Acceptance test | Effort | Depends on | Completeness |
| --- | --- | --- | --- | --- | --- |
| 1 | **Exports that carry data**: `export extern "C" fn` with slices, C records, `bool`, `u8`, `usize`; exact symbol; listed in `module.h`; checked by `--foreign-header`; an ordinary function on the other backends | section 5.3 without `shim.c`, in C, C++, Rust, Zig, Go and Python, in CI; `crank test` runs the border file | M | none | **new, before**; add as F21 |
| 2 | **Real C types in imports**: `usize`, `bool`, small integers, `c.Char`, `c.Opaque`; no libc header in the unit that declares imports; `--link-library NAME`, recorded in the build report | `strlen`, `qsort` and zlib's `crc32` called with their real headers checked | M | F11 for `i8`, `i16`, `u16` only | part of F11 and F15 |
| 3 | **Emitted C as a product**: `--emit c`, static library, dependency file, recipes | every row of 5.4 builds in CI with GCC and Clang | S-M | 1 | before; part of F21 |
| 4 | **Facts for the optimizer**: length asserts, bounded sums. `restrict` on exclusive slices is **later**, see below | the three scalar loops of section 2 are vectorised; no count rises | M | none | part of F19; it is ROADMAP next action 2, not a new lane |
| 5 | **Errors and traps at the border**: error enum plus out parameter, `crank_on_trap`, `#line` for debuggers | a C caller prints the error name; a debugger stops at a `.crk` line | M | 1 | part of F12 |
| 6 | **Keyed hash seed** | the collision program in examples/map-words.crk no longer collides; counts within the gate | S-M | choice of seed source | before any network library |
| 7 | **Enforced permissions** as designed | E410 on a library that reaches C without `extern` | M | the effect report still misses output printed by a `Cleanup` (probe) | part of F9 |
| 8 | **Compiled interfaces** and `crank api` | editing one body in a 400-module project re-checks one module, plus users only when inferred facts changed | L | none | **new, part of**; needed for F20 |
| 9 | **Owned handles across the border** | a C program creates, uses and frees a Crank parser; leak check clean under AddressSanitizer | M | 1, 5 | after F21 |
| 10 | **`crank bindgen`**, with annotated pointers as slices | golden output for three headers; the zlib wrapper uses it | M | 2 | part of F15 |
| 11 | **Python package**: generated `ctypes` file with types, and a wheel recipe | `pip install` of a wheel, call with `bytes` and `bytearray` without a copy | S-M | 1, 3 | after |
| 12 | **Compile-time calls and `Columns(T)`** | a CRC table built by a function; a particle program beats its array-of-records version by instructions | M each | 4, 7 | after |

**Later: `restrict` on exclusive slices** (decided 2026-12-14). Condition: a benchmark loses to C and the cause is that
Clang cannot rule out overlap. The measured gain is at most 0.03% of the instructions on eight programs, each built as one C
unit ([review, E3](ideas-review-2026-12.md#experiments)). The risk is a silent wrong result: C callers can pass slices that
overlap, and atomic cells behind a reference change during a call. So it would never go on parameters that C supplies or on
such references, and it needs the overlap reject fixtures first.

**Plans to change**

| Current plan | Change |
| --- | --- |
| F15, "C records in `extern`; one component world" | split. Library exports (F21) and C types come first. The component moves to the end of the list. Decided 2026-12-16: the preview 1 adapter route does not close F15; it is a `--component` build mode of `export extern "C" fn` (interop-design.md section 2.5) |
| interop-design.md C6 and V1 before any export work | put items 1 to 3 in front |
| V1 package manifest in JSON (D5-7) | drop it. `crank.toml` exists now and will hold permissions; one file, one format |
| `base:simd` as the next numeric step | after item 4. First make ordinary loops fast |
| `export` with two meanings, `uni_` symbols | end both with item 1, with a warning period and `crank fix` |
| Lanes D2 and D3 (json, sort, group-by) | keep, and re-measure after item 4 before more program-specific work |
| docs/reference/c-interop.md | out of date: it says pointers and callbacks are unavailable, while SPEC.md "base:c types, pointers and callbacks" and the probes show they work. SPEC.md "Native scalar C imports" has the same problem |

## 8. Decisions (2026-12-12)

| # | Question | Decision | Trade-off |
| --- | --- | --- | --- |
| Q1 | Add "another language can call a Crank library with slices, records and errors" to the completeness list, ahead of components? | **Decided: yes**, as F21 | delays the component; self-hosting waits for one more item |
| Q2 | Should `export extern "C" fn` be the C export and `export fn` only "visible to importers"? | **Decided: yes**, built without a warning period | existing embedders rename `uni_x`; one more word at the border |
| Q3 | Is the emitted C a supported product that others may commit and compile? | **Decided: yes**: C11, GCC and Clang, no promise about its inner names | GCC joins CI, and emitter changes need care |
| Q4 | May a leading `assert` count as a precondition that callers prove under `--no-trap`? | **Open.** Recommended: yes, no new keyword | a message may point at the caller and not at the assert |
| Q5 | When a trap happens inside a host, only report and end the process? | **Decided: yes**. Recovery means a separate process or a Wasm instance | hosts that want to survive pay for isolation |
| Q6 | Work on compiled interfaces now, in the Python compiler? | **Open.** The order is accepted: after items 1 to 4 | some work is repeated at self-hosting; the file format and the rules carry over |

## 9. Sources and limits

[1] SPARK User's Guide 28.0w, levels: <https://docs.adacore.com/spark2014-docs/html/ug/en/usage_scenarios.html>. [2] Rustonomicon, aliasing: <https://doc.rust-lang.org/nomicon/aliasing.html>. [3] OCaml modules: <https://ocaml.org/docs/modules>.
[4] R. Pike, "Go at Google", 2012: <https://go.dev/talks/2012/splash.article>. [5] Zig 0.17.0 notes: <https://ziglang.org/download/0.17.0/release-notes.html>.
[6] Swift safe interop: <https://www.swift.org/documentation/cxx-interop/safe-interop/> (experimental flag as of 6.2). [7] Swift 6.4, 2026-09-15: <https://www.swift.org/blog/swift-6.4-released/>.
[8] LLVM `noalias`: <https://llvm.org/docs/LangRef.html#noalias>. [9] LLVM vectorisers: <https://llvm.org/docs/Vectorizers.html>. [10] Odin `#soa`: <https://odin-lang.org/news/soa-and-ispc/>.
[11] Zig 0.14 source: <https://raw.githubusercontent.com/ziglang/zig/0.14.0/lib/std/multi_array_list.zig>. [12] Zig vectors: <https://ziglang.org/documentation/master/>.
[13] Rust editions: <https://doc.rust-lang.org/edition-guide/editions/>. [14] D ImportC: <https://dlang.org/spec/importc.html>. [15] Mojo from Python, 1.2.0: <https://mojolang.org/docs/manual/python/mojo-from-python>. [16] Odin overview: <https://odin-lang.org/docs/overview/>.
[17] Carbon roadmap: <https://docs.carbon-lang.dev/docs/project/roadmap.html>. [18] Rust reference, functions: <https://doc.rust-lang.org/reference/items/functions.html>.
[19] Perceus: <https://www.microsoft.com/en-us/research/publication/perceus-garbage-free-reference-counting-with-reuse/> (search summary only). [20] Cargo build scripts: <https://doc.rust-lang.org/cargo/reference/build-scripts.html>.
[21] Python `ctypes`: <https://docs.python.org/3/library/ctypes.html>. [22] Component Model guide: <https://component-model.bytecodealliance.org/>. [23] Nim backends 2.4.2: <https://nim-lang.org/docs/backends.html>.

Pages were read through a summarising reader, so wording was not compared with the originals. erlang.org could not be opened (certificate
error); Erlang statements rest on docs/design/concurrency-lessons.md, which checked them on 2026-12-10. Not measured: the cost of a
call across the border, the speed-up from section 3.1, and anything on ARM64, macOS or Windows. The compile times are one run
on a busy machine.
