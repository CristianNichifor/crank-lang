# Standard library foundation and real capabilities (design)

Status: design only, no compiler change. Phases 2 and 3 of
[ROADMAP.md](../ROADMAP.md). Dependencies: the traits design
(`docs/TRAITS-DESIGN.md`, not on `dev` when this was written) for generic
sorting and searching; `docs/PRINCIPLES.md` (branch `docs/principles`) for
the tests answered in section 11.

## 1. Where the code is today

- `IO` is a built-in empty context. `frontend.py` registers it as
  `Node("context", ..., "IO", attrs={"intrinsic": True})` after declaration
  collection, and the checker's intrinsic-call branch raises E140 for
  `read_stdin`/`write_stdout` only when `"IO" not in self.caps`.
- Any function can write `with IO = IO {} { ... }`
  (`examples/utf8-echo.uni`, `selfhost/driver.uni`). The marker is therefore
  **forgeable**; [HOST-ABI.md](../HOST-ABI.md) says so: it grants no
  unforgeable permission and authority comes from the embedder's imports.
- Lowering: `backend.py` `call` emits `uni_read_all` / `uni_output`
  (`c_runtime.h`); `runtime.py` uses `input_reader` / `byte_writer`; Direct
  Wasm routes `IO_INTRINSICS` (`direct_wasm.py`) through
  `direct_wasm_io.install_io_imports` / `emit_io` to the `env` imports `read`
  and `write_bytes`. Clang Wasm uses the same imports.
- `using C` passes one hidden context pointer per function
  ([SPEC: Errors, capabilities, and allocation](../SPEC.md#errors-capabilities-and-allocation));
  a function declares one context and contexts cannot own buffers.
- `function_effects.py` flags `may_io` from `_IO = {print, write_stdout, IO}`;
  `resource_profile.py` rejects `IO` in the freestanding profile.
- Library: `core/io.uni` (`read_all`, `write_all`), `core/text.uni`
  (validated owner, private field, E206), `core/utf8.uni`,
  `core/bytebuf.uni`, `core/map.uni`, `core/set.uni`, `core/owned_list.uni`.
  `export(core)` (`modules.py`, E204) already restricts a declaration to
  bundled `core.*` modules.
- Self-hosting ([lexer](SELFHOST-LEXER.md), [parser](SELFHOST-PARSER.md))
  reads all of stdin and reports with `print`. It cannot open a file by
  path, read arguments, write a file, or format without the host `integer`
  and `number` imports.

## 2. Goals, ordered by what self-hosting needs

**Stage 1 (what a self-hosted compiler driver needs), in this order:**

1. Host tokens and files: read sources, write `.c`/`.wasm` outputs, resolve
   modules, use a cache directory.
2. Process: arguments, environment (`CC`), exit status.
3. Formatting and a string builder without hidden allocation (diagnostics,
   emitted C and Wasm text).
4. String interning (names, symbols).

**Stage 2 (utilities, after stage 1 lands):** sorting and searching, clocks,
math, float formatting, remaining string functions.

Out of scope: networking, process spawning, threads and async (phase 4),
locale, time zones, Unicode tables beyond UTF-8.

## 3. Capability model

A capability is an **affine value of a `core.host` type whose fields are
private**. Rights travel with the value, not with a lexical name. The
example uses today's syntax except `main(host: Host)` and the fixed-array
local, which are illustrative.

```text
module app.main
import core.host.{Host, Dir, File, Stream, arg}
import core.fs.{open_dir, open_read, create, read_all, read_only, close}
import core.fmt.{writer, str, int, flush}

fn compile(src: ref Dir, out: ref Dir, name: []u8) -> !void {
    let file = try open_read(src, name)          // fails outside src
    let source = try read_all(mut file)          // allocates: Buffer(u8)
    let target = try create(out, "a.out.c")
    let scratch: [4096]u8 = zeroed()
    let w = writer(mut target, mut scratch)      // no allocation
    try str(mut w, "/* bytes: ")
    try int(usize, mut w, source.view().len)
    try str(mut w, " */\n")
    try flush(mut w)
    return try close(move target)
}

fn main(host: Host) -> !void {
    let cwd = try open_dir(host.fs, ".")
    let src = try read_only(move try open_dir(cwd, "src"))   // attenuated
    let out = try open_dir(cwd, "build")
    return try compile(src, out, try arg(host.args, 1))
}
```

| Property | Mechanism |
| --- | --- |
| Explicit | Capabilities are ordinary parameters (`ref Dir`, `mut Stream`) or the one `using` context. No ambient `open(path)`, no global. |
| Unforgeable | Private fields (E206) forbid literals and field reads outside `core.host`. The only root is the `Host` argument of `main`, minted by the entry adapter. Minting intrinsics are `export(core)` (E204). No cast, zero value or integer conversion produces one (new E141). |
| Attenuable | `open_dir(dir, rel)` yields a subtree; `read_only`, `write_only`, `no_create` consume a capability and return one with fewer rights. Rights only shrink: `new = old & mask`. No operation widens. |
| Revocable by scope | Affine owners: the handle closes at last use through the existing cleanup plans (`backend_cleanup.py`). Borrowed `ref` access cannot outlive the owner (`origins.py`). |

Types: `Host` has public fields `args: Args`, `env: Env`, `stdin`, `stdout`,
`stderr: Stream`, `fs: Dir`, `clock: Clock`, `exit: Exit`, and `threads: Threads`
(the authority behind D4's `spawn_pool(host.threads, n)`), each of a
private-field type. Every leaf is `{ handle: i32, rights: u32 }`: 8 bytes,
passed like any small record.

**One token model for WASI and components.** Tokens are the owned
resources of `docs/INTEROP-DESIGN.md` section 6 (branch
`docs/design-interop`), not a second mechanism:

| Crank | WIT / WASI preview 2 | Rule |
| --- | --- | --- |
| `Dir`, `File` owner | `own<wasi:filesystem/types.descriptor>` | i32 handle index; drop calls `[resource-drop]` |
| `ref Dir`, `mut File` parameter | `borrow<descriptor>` | existing loan rules |
| `Stream` | `own<wasi:io/streams.input-stream / output-stream>` | same |
| `Host` fields | imports of the `wasi:cli/command` world (`environment`, `stdin`, `stdout`, `stderr`, `exit`, `preopens`, `wall-clock`, `monotonic-clock`) | minted once at entry |
| `with fs.Fs = host.fs` ... `using fs.Fs` | the capability context that guards a WIT-ingested interface | a token is the context value |

A function may take a token as a parameter or receive it through `using`;
both name the same value, and no host operation exists without one. There
are no ambient globals: `core.host` exports no function that returns a
token from nothing. The rights mask is Crank-side attenuation on top of the
descriptor's own WASI flags, which the host also enforces.

Path rules, identical on all backends and checked in library code before
the host call: relative only; no empty, `..` or NUL component; symlinks
that leave the directory fail. Violations are `path escapes directory`.

**`IO` migration.** `IO` becomes a context with private fields
(`in: Stream`, `out: Stream`). `with IO = IO {}` keeps compiling for one
release with warning W140, then is E141; the replacement is
`with IO = stdio(host)`. `read_stdin`/`write_stdout` keep requiring `IO`.
`print` stays capability-free and is documented as a diagnostic channel, as
HOST-ABI.md already states; the freestanding profile keeps rejecting it.

**Errors** stay `!T` with fixed strings, mapped from POSIX and WASI errno
by one shared table (a new `host_errors.py`, generated into `c_runtime.h`
and the Wasm adapter): `not found`, `permission denied`, `already exists`,
`is a directory`, `not a directory`, `capability denied` (rights mask),
`path escapes directory`, `input read failed`, `output write failed`,
`host unavailable` (adapter missing). Anything else maps to `io error`.

## 4. Library surface

### 4.1 Files and directories (`core.fs`)

| Function | Rights | Allocates |
| --- | --- | --- |
| `open_dir(d: ref Dir, path: []u8) -> !Dir` | lookup | no |
| `open_read(d, path) -> !File`, `create(d, path) -> !File`, `append(d, path) -> !File` | read / create+write | no |
| `read(f: mut File, into: mut []u8) -> !usize` (0 = EOF) | read | no |
| `read_all(f: mut File) -> !Buffer(u8)` (64 MiB limit, as `read_stdin`) | read | yes |
| `write(f: mut File, data: []u8) -> !void` (all bytes or error) | write | no |
| `size(f) -> !u64`, `exists(d, path) -> !bool`, `remove(d, path)`, `rename(d, a, b)`, `make_dir(d, path)` | stat / mutate | no |
| `entries(d: ref Dir, names: mut ByteBuf, ends: mut List(usize)) -> !void` | list | caller's buffers |
| `close(f: File) -> !void` | - | no |

`entries` returns names **sorted bytewise**; host directory order is not
observable, so the four backends agree. Dropping a `File` closes it and
discards the close status; `close(move f)` reports it. No seek in the first
slices (the compiler does not need it).

### 4.2 Process (`core.host`)

`arg_count(a: ref Args) -> usize`; `arg(a: ref Args, i: usize) -> ![]u8` (a
view pinned to `Args`; the entry adapter copies arguments into guest memory
once); `env_get(e: ref Env, name: []u8, out: mut ByteBuf) -> !bool`;
`exit(x: Exit, code: u8)` does not return, runs no further cleanup, and is
the only way to choose a status other than 0 or 1 (`main` returned an
error). Arguments are bytes, not `Text`: POSIX does not guarantee UTF-8.

### 4.3 Formatting and the string builder (`core.fmt`)

`Writer` holds a sink (`mut Stream` or `mut File`) and a caller-supplied
`mut []u8` scratch. Functions: `str`, `byte`, `int` (any integer type through
`comptime T: Type`), `hex`, `padded`, `bool`, `float` (shortest round-trip
digits), `flush`. Each appends to the scratch and calls `write` only when it
is full; none allocates. `slice_writer(mut []u8)` has no sink and fails with
`buffer full`; the one allocating variant has a `ByteBuf` sink and is named
`buf_writer`.

Digit generation is Crank source, so the bytes are the same on all four
backends and the host `integer`/`number` imports are not used. There is no
format-string language in the first slices: it needs variadic comptime
arguments, which the language lacks. A later
`fmt(mut w, comptime "x={} y={}", x, y)` can expand to the same calls.

A `Writer` has no destructor, so unflushed bytes would be lost silently.
New E142: a function that creates a `Writer` and neither moves it out nor
calls `flush` on every non-error exit is rejected. The rule is syntactic
and conservative (a `flush` inside a conditional does not count).

### 4.4 Strings and interning

Decision: **no new built-in string type.** `[]u8` remains the borrowed
view, `core.text.Text` the owned validated UTF-8 string
([TEXT.md](TEXT.md), [UTF8.md](UTF8.md)), `core.bytebuf.ByteBuf` the
builder. Additions:

- `core.str` over `[]u8`, allocation-free: `eq`, `compare`, `find`,
  `find_byte`, `starts_with`, `ends_with`, `trim_ascii`, `split_once`, `lines`
  (a cursor record; no iterator protocol needed), `parse_u64`, `parse_i64`,
  `parse_f64` (errors `invalid number`, `number out of range`).
- `core.text`: `append`, `concat`, `from_builder(ByteBuf) -> !Text`
  (validates once), and a `chars` cursor yielding `u32` scalar values
  without revalidation (`Text` proves validity).
- `core.intern`: `Interner` over one `ByteBuf` plus `Map`;
  `intern(i: mut Interner, s: []u8) -> !Symbol` (`u32`) and
  `text(i: ref Interner, s: Symbol) -> []u8`. This is what
  [COMPILER-DATA-LAYOUT.md](COMPILER-DATA-LAYOUT.md) needs for names.

A language-level `str` view (Rust `&str`) is rejected: it duplicates `[]u8`
in the checker, origins and four layouts for an invariant `Text`'s private
field already enforces at no run-time cost.

### 4.5 Stage 2 utilities

- **Clocks (`core.time`).** `monotonic(c: ref Clock) -> u64` nanoseconds,
  never decreasing; `wall(c: ref Clock) -> !i64` nanoseconds since the Unix
  epoch. No calendar or zones. Without a `Clock` a program cannot observe
  time, which keeps compiler output reproducible by construction.
- **Sorting and searching (`core.sort`).** Generic `sort(comptime T: Type,
  items: mut []T)` needs an ordering constraint and waits for the traits
  design; the comparison is known at specialization, so it inlines with no
  indirect call (as Rust and Zig; unlike C `qsort`). Before traits:
  `sort_u64`, `sort_i64`, `sort_keys` (index permutation over `[]u8` keys).
  In-place introsort (median-of-three quicksort, insertion sort below 16,
  heapsort past `2*log2(n)` depth): unstable, O(n log n) worst case, no
  allocation. `sort_stable` takes an explicit scratch slice. `lower_bound`
  returns `usize`; `binary_search` returns `!usize`. Loop index checks use
  only the existing range proofs (#73, #74).
- **Math (`core.math`).** Integers: `min`, `max`, `abs`, checked `pow`,
  `gcd`, `clz`, `ctz`, `popcount`, and named `wrapping_*`, `saturating_*`,
  `checked_* -> !T`; default operators stay checked. Exactly rounded float
  intrinsics (`sqrt`, `floor`, `ceil`, `trunc`, `nearest`, `fabs`,
  `copysign`, `fmin`, `fmax`) are Wasm opcodes and C builtins fixed by
  IEEE 754. `sin`, `cos`, `exp`, `log`, `pow`: **not** the platform
  `libm`, whose results differ by platform; they ship as Crank source
  (ported from FreeBSD msun or musl, stated error bound) on all four
  backends, FMA contraction off.

## 5. Checking rules and diagnostics

| Code | Rule |
| --- | --- |
| E140 (existing) | Operation requires a capability that is not in scope. |
| E141 | A capability type is constructed, zero-initialized, cast or compared outside `core.host`; later also `IO {}`. |
| E142 | `Writer` leaves scope on a success path without `flush` or `move`. |
| E143 | `main` has a signature other than `()` or `(host: Host)`; or `Host` is a parameter of a public C/Wasm export. |
| E144 | A capability is stored in a `Buffer`, `Map` or other element storage, or escapes through a public export (context pointers already may not). First slices keep capabilities in locals, parameters and record fields. |
| W140 | Deprecated `IO {}` literal. |

E140-E149 and W140-W149 are the capability range in the diagnostic registry
of docs/DESIGN-ORDER.md (branch `docs/design-order`).

Ownership: capabilities are affine owners; `ref` shares, `mut` is exclusive,
`move` transfers, attenuation consumes its argument. Reads and writes take
`mut`, so two writers to one stream cannot interleave unseen. Views returned
by `arg` pin `Args` through the existing origin rules. Comptime generics:
capability types are valid type arguments for records and functions, not
for element storage (E144). Effects: `function_effects.py` gains `may_fs`,
`may_clock` and `may_env` (schema version 2) derived from the intrinsics
reached, still observational. `resource_profile.py` gains per-profile deny
lists, rejecting at check time as it rejects `IO` for freestanding today.

## 6. Lowering

The library is Crank source over a small set of `export(core)` intrinsics
(`host_open`, `host_read`, `host_write`, `host_close`, `host_stat`,
`host_readdir`, `host_unlink`, `host_rename`, `host_mkdir`, `host_args`,
`host_env`, `host_clock`, `host_exit`). Each takes scalars and byte views
and returns a normalized status. Rights and paths are checked in Crank
before the call, so the check is the same code everywhere.

| Backend | Lowering |
| --- | --- |
| Interpreter (`runtime.py`, beside `read_stdin`) | A host adapter object: real (`os.open(..., dir_fd=)`, `time.monotonic_ns`) or the deterministic fixture host. |
| Native C (`backend.py` `call`, `c_runtime.h`) | POSIX.1-2008: `openat` with `O_NOFOLLOW\|O_CLOEXEC` per component (Linux: `openat2` with `RESOLVE_BENEATH` when available), `read`, `write` looping on `EINTR` and short writes, `fstat`, `fdopendir`, `unlinkat`, `renameat`, `mkdirat`, `clock_gettime`, `_exit`. C `main(argc, argv)` builds `Host` with `fs` opened on `.`. |
| Clang Wasm | Imports from `wasi_snapshot_preview1`: `path_open`, `fd_read`, `fd_write`, `fd_close`, `fd_filestat_get`, `fd_readdir`, `path_unlink_file`, `path_rename`, `path_create_directory`, `args_sizes_get`, `args_get`, `environ_get`, `clock_time_get`, `proc_exit`. `Host.fs` is preopen fd 3. |
| Direct Wasm (`direct_wasm_io.py` `install_io_imports`, `emit_io`) | The same WASI imports, declared only when the intrinsic is reachable, as the `env` imports are today; iovecs are built on the shadow stack. |

The existing `env` contract stays for the playground: `wasm-runtime.mjs`
gains a WASI shim over the same callbacks, and `node:wasi` and Wasmtime
(already in CI, [CI.md](CI.md)) run the real interface. The token types are defined against the
preview 2 resource shapes above; core Wasm lowers them through preview 1
imports today because Node and Wasmtime both run it, and the Component
Model phase changes only this lowering, not library or user code. A handle and its rights are two scalars in
registers or locals: no boxing, no vtable.

**Fixture host.** Host results are not deterministic, so differential tests
run every backend with `--host-fixture tree.json`: an in-memory tree, fixed
args and env, and a scripted clock, implemented once per adapter family
(Python, C shim, JS shim).

## 7. Comparison

| | Authority | Strings | Formatting | Sort |
| --- | --- | --- | --- | --- |
| Rust | Ambient `std::fs`; `cap-std` is a crate | `String`/`&str`, validated | `fmt` macros, trait objects | pattern-defeating quicksort, traits |
| Zig | I/O and allocator passed explicitly; `Dir` handles; `std.posix` still ambient | `[]const u8`, unvalidated | comptime format string | comptime `lessThan` |
| Go | Ambient `os`; `os.Root` confines a subtree | immutable `string`, unvalidated | `fmt` by reflection, allocates | `slices.Sort` generics |
| Swift, C++ | Ambient | validated `String`; `std::string` bytes | `std::format`, checked at compile time | `std::sort` introsort |
| Crank | `Host` from `main` only; rights shrink | `[]u8` + validated `Text` | caller buffer, no allocation | introsort, traits |

Crank takes Zig's explicit passing and directory-relative files, the
directory confinement of WASI and `cap-std`, and Rust's validated owned
string. It differs from all of them in having no ambient authority in safe
code; the remaining escape is `unsafe` foreign calls, which are already
lexically marked and content-pinned.

## 8. Benchmark that gates it

`benchmarks/programs/file-index/`: read a fixture directory of N text files
through an attenuated read-only `Dir`, split lines with `core.str`, intern
words, sort symbols by text, write `word count` lines to a file with
`core.fmt`, and print a checksum. C, Rust, Go and Zig versions join
`benchmark_programs.py`. Two microbenchmarks run under
`bench_changed.py --max-count-increase 1`: `fmt-ints` (10^6 integers into a
4 KiB writer; target within 5% of hand-written C) and `sort-u64` (10^6
keys; target within 10% of Rust `sort_unstable`). Host calls are counted
separately from executed instructions and must be equal across backends for
the same fixture. Zero cost when unused is gated by the existing programs:
their instruction counts and Wasm import lists must not change.

## 9. Test plan

- **Rejections:** E141 (literal, zero value, cast, cross-module field read),
  E142, E143, E144, W140; forging attempts through generics, enums,
  destructuring and `clone`.
- **Differential (four backends, fixture host):** every `core.fs` function
  on success and on each mapped error; rights after each attenuation; path
  escapes (`..`, absolute, symlink, NUL); short reads and writes; EOF; the
  64 MiB limit; sorted `entries`; non-UTF-8 arguments; exit codes.
- **Real host smoke:** native Linux, Node WASI and Wasmtime in a temporary
  directory.
- **Formatting:** every integer width at its limits; float round-trip on the
  existing float-bit corpus; scratch sizes 1, exact fit and one short.
- **Sorting:** sorted, reversed, equal, organ-pipe and seeded random inputs
  compared with Python `sorted`; an adversarial median-of-three input must
  reach the heapsort path.
- **Math:** source functions against a table of correctly rounded values
  within the stated bound; bit-identical across backends.
- **Cleanup:** `live_allocations() == 0` and no open handles after success,
  error propagation and `defer`; `fuzz_differential.py` seeds extended with
  fixture-host programs.

## 10. Implementation plan

| # | Slice | Rough size (lines) |
| --- | --- | ---: |
| 1 | `core.host` tokens, `main(host: Host)`, E141/E143/E144, private `IO` and W140; streams only, through the existing imports | 900 |
| 2 | Fixture host and `host_*` intrinsics in the interpreter; `core.fs` with rights and path checks | 700 |
| 3 | Native POSIX lowering; errno table | 500 |
| 4 | WASI preview 1 imports (interim lowering of the WASI 0.2 token shapes) on Clang Wasm and Direct Wasm; JS shim; Wasmtime job | 800 |
| 5 | Args, env and exit on all four | 350 |
| 6 | Integer `core.fmt`, `Writer` over streams, files and `ByteBuf` (the string builder), E142; `fmt-ints` benchmark | 700 |
| 7 | `core.intern`, `core.str` subset the lexer and resolver use | 500 |
| 8 | Port `selfhost/driver.uni` to file arguments; `file-index` benchmark with competitors; `IO {}` becomes E141 | 500 |
| 9 | Stage 2: clock; `core.sort` concrete forms and `sort-u64`; `core.math`; float formatting; rest of `core.str` and `Text` | 4 PRs, ~400 each |
| 10 | After traits: generic `sort` and `binary_search`; source transcendental functions | 600 |

Slices 1-8 are stage 1 and land in order. Slices 2-4 sit behind an
experimental flag and are enabled together, so no backend disagrees on
`dev`. Slices 6-7 are pure library and can proceed in parallel with 2-5.

## 11. Principles check

1. **Safety by default.** *Can a safe program reach undefined behaviour?*
   No: handles are private integers that only `core.host` produces, so a
   stale or forged descriptor cannot be named; closed handles are dead by
   ownership; every buffer handed to the host is a checked view. Stated
   conservatism: E142 is syntactic; E144 keeps capabilities out of
   containers; a symlink leaving a directory fails even when its target
   would be permitted.
2. **Proven checks cost nothing.** *Is there a proof for each removed
   check?* This design removes none. Rights and path checks always run.
   Sort and format loops use only proofs already in SPEC.md (#73, #74); a
   new proof needs its own SPEC entry first.
3. **One meaning, every backend.** *Identical on all four, shown
   differentially?* Formatting, parsing, sorting, path validation, rights
   and transcendental math are Crank source, the same everywhere. Host
   results are normalized (one error table, sorted directory entries,
   complete writes) and compared under the fixture host. Stated limit: real
   file systems differ (case folding, timestamps); the smoke tests record
   those differences instead of hiding them.
4. **Performance, measured honestly.** *What do the counts say?* Nothing is
   measured yet. Section 8 sets the gates, by executed instructions against
   C, Rust, Go and Zig. Costs expected and to be reported: per-component
   `openat` where `openat2` is missing (more system calls than one C
   `open`); source math without FMA may trail platform `libm`; one mask
   test and branch per host operation.
5. **Explicit over implicit.** *Can a reader see allocation, transfer,
   failure and capability use?* Capabilities are named parameters;
   allocating functions return `Buffer` or take a `ByteBuf`, the others
   take caller buffers; every host call returns `!T`; ownership moves with
   `move`. Recorded exceptions: a dropped `File` closes without reporting
   its status (explicit `close` exists), and `print` stays capability-free.
6. **Zero cost when unused.** *Same instructions without the feature?*
   Functions not imported are not emitted; host imports are declared only
   when reachable; `main()` without `Host` builds none. Gate: unchanged
   counts and import lists for the six existing programs. Covering
   benchmarks: `file-index`, `fmt-ints`, `sort-u64`.
7. **Established standards.** *Which standard, and any departure?*
   POSIX.1-2008 `*at` calls; WASI 0.2 (preview 2) resource shapes for the
   tokens; IEEE 754 for float operations
   and shortest round-trip printing; UTF-8 as already validated; Unix epoch
   for wall time. Departures: core Wasm modules lower through
   `wasi_snapshot_preview1` imports until the component build of
   INTEROP-DESIGN.md slice 8, because Node runs preview 1 only; errors are fixed strings, not errno values
   (`!T` carries a string today); transcendental functions avoid platform
   `libm` (principle 3 takes precedence); directory listings are sorted.
8. **Measure, then decide.** *What measurement, recorded where?* None yet:
   this document records decisions and open questions only. Each slice
   records its counts beside the benchmark programs and its status in
   ROADMAP.md, negative results included.

## 12. Decided (2026-12-10)

From [DESIGN-ORDER.md](DESIGN-ORDER.md) section 5:

- D3-1: typed error codes replace strings, as one error-enum design shared
  with D5 `result<T, E>` and the D6 resolver, decided before D3.2 fixes the
  error table.
- D3-2: rights as comptime type parameters (`Dir(ReadOnly)`) wait until D1
  lands; the run-time mask stays, measured by `file-index`.
- D3-3: Windows handles, seek and memory-mapped files are out of scope and
  recorded as not designed.
- D3-4: WASI 0.2 is the interface; preview 1 imports are an interim lowering
  removed at D5.8.
- D3-5: `print` stays capability-free as a diagnostic channel only;
  freestanding keeps rejecting it (recorded exception to principle 5).
- D3-6: D3.1 starts after the performance close-out, as ROADMAP says.
- X-2: one `core.option.Option(T)` lands in stage 1.
