# Capability effects: enforced OS authority (design)

Status: partly built.

- Built: `core:path`, `DirectoryAccess` and `FileAccess` (#156, SPEC.md "Directories" and "Files"),
  `ProcessAccess` for `core:process` (#215) and granted streams for `core:net` (#257). E410 and E414
  are built in the other form of [enforced permissions](enforced-effects-design.md) (#178): a table
  per library, no clause in the source.
- Not built: `effects(...)` clauses, E411 to E413, E415 and W410 to W412.

Written 2026-12-11. Line numbers refer to branch `docs/status-2026-12-11` at 9b601f41; "Today" is
that commit.

Evidence labels: **cited** means a file and line in this tree; **proposal**
is this design's decision; **estimate** is a target, not a measurement;
**unverified** is from memory. No benchmark was run for this document.

This design turns `crank_lang/semantics/function_effects.py` from an informational report into
an enforced rule: code reaches the file system, processes, the network or a
clock only through a capability value that its signature shows. It builds
on the host tokens of #126 (SPEC.md:747-800) and on the distinct types of
docs/design/distinct-types-design.md.

## 1. Motivating example: NemesIIS (CVE-2026-142748)

docs/status/language-gaps.md:216-218 records what matters here: NemesIIS involved
no memory corruption; it chained a path-parse differential, string-built
code and runtime compilation. The exploit details beyond those three links
were not checked for this document, so the chain below is stated in general
terms and each link is mapped to the Crank mechanism that breaks it.

| Link | What goes wrong | Crank answer | Where |
| --- | --- | --- | --- |
| 1. Path differential | a checker and the OS parse one path string differently (separators, `..`, encodings), so a path that passed the check opens a file outside the intended tree | a parsed `Path` with no parent or root segment, opened only beneath a `DirectoryAccess`; the host receives segments, never a string to re-parse | section 5 |
| 2. String-built code | attacker bytes are concatenated into source text | `UntrustedText` cannot be concatenated; code builders accept only comptime fragments | docs/design/distinct-types-design.md sections 5 (C4) and 8.3 |
| 3. Runtime compilation | the built text is compiled and run in process | Crank has no runtime `eval` and no API that compiles or loads code (SPEC.md:804-805, cited); spawning an external compiler needs `ProcessCap`, visible in every signature on the path | sections 4, 6 |

The design goal is that each link is either a compile error or a capability
argument a reviewer sees in a signature. Memory safety alone stops none of
them.

## 2. Goals

| Crank goal | What it means here |
| --- | --- |
| Safety | A function with no capability in its signature cannot reach fs, process, net or clock, transitively, through any call, closure or foreign import. |
| Explicit authority | Authority is a value: a parameter, the one `using` context, or a captured token. No ambient global. |
| Zero cost when unused | The check is compile-time only. Tokens are erased or stay 8-byte records; no runtime check is added to any call. |
| Parse, don't validate | A path is parsed once into a type that cannot express escape; nothing re-validates it later. |
| Differential parity | The path parser is Crank code, identical on all four backends; hosts receive the parsed form. |

Non-goals: sandboxing foreign code at run time, information-flow tracking,
effect polymorphism beyond what section 6 needs, async effects.

## 3. Today (cited)

**The effect analysis is informational.**

- `crank_lang/semantics/function_effects.py` computes "conservative, observational may-effect
  summaries" and "does not certify purity" (crank_lang/semantics/function_effects.py:1-5;
  docs/reference/function-effects.md:3-8). It neither annotates IR nor rejects
  programs (docs/reference/function-effects.md:4-5); its report "does not authorize
  optimization or rejection decisions" (docs/reference/function-effects.md:27-28).
  `crank effects` prints it under a scope line saying so (crank.py:69-75).
- It has one I/O flag, `may_io`, set by the intrinsics in `_IO`: `print`,
  `write_stdout`, `write_stderr`, `read_host_file`, `write_host_file`,
  `read_stdin`, `allocator_read_file`, `IO`
  (crank_lang/semantics/function_effects.py:19-20, :136). The clock read `__time_monotonic_ns`
  counts as state observation, not I/O (crank_lang/semantics/function_effects.py:21). There is no
  split by fs, process, net or clock.
- Indirect calls, foreign calls and unknown intrinsics set every flag
  (crank_lang/semantics/function_effects.py:61-64, :116-129). Propagation is a monotone fixed
  point over the call graph with recursive SCCs (crank_lang/semantics/function_effects.py:148-178;
  docs/reference/function-effects.md:10-12).

**Authority is already a value at the intrinsic layer.**

- `main(host: Host)` receives the only `Host`, minted by `core.host.mint`,
  which is `pub(package)` (SPEC.md:754-759; core/host.crk:25-33). Tokens
  cannot be constructed, cast, compared or field-read outside `core.host`
  (E141, E206; SPEC.md:770-772), are affine (E160; SPEC.md:773-775), and
  rights only shrink (SPEC.md:776-780; core/host.crk:35-49).
- The file and stderr intrinsics are reserved to `core.*` (E204;
  SPEC.md:673-674, :685-687). User code reaches files only through
  `core.fs.read_file`/`write_file`, which take `ref Files`
  (SPEC.md:675-688; core/fs.crk:9-17).
- `io.read_all` and `io.write_all` require `IO`, bound only by
  `with IO = stdio(host)` or `with IO = context_of(input, output)`; `IO {}` is
  E141. Its two streams are real handles with rights (SPEC.md, "Host
  capability tokens").
- The clock descends from `Host`: `time.monotonic(host)` borrows the whole
  `Host`; without it the call is E309 (SPEC.md:1461-1467).
- No runtime compilation exists (SPEC.md:804-805).

**Holes this design closes.**

| # | Hole | Evidence |
| --- | --- | --- |
| H1 | `Files` has rights but no directory: "Paths are host paths" (core/host.crk:13). A path is `[]u8` passed straight to the host (core/fs.crk:9-17), so `..` and absolute paths reach the OS. `file_open` takes raw bytes (HOST-ABI.md:33). | cited |
| H2 | `extern "C"` calls do anything; their effects are only "unknown" and propagate through wrappers (SPEC.md:1028-1033; crank_lang/semantics/function_effects.py:125-127). A function with no token can call a wrapper that opens a socket. | cited |
| H3 | `print` is capability-free (SPEC.md:791; HOST-ABI.md:43-44). | cited; kept as a diagnostic channel, see Q2 |
| H4 | A token can sit in an ordinary record field; the record's type in a signature does not say it carries authority. Only element storage is forbidden (E144, SPEC.md:771-772). | cited |
| H5 | `time.monotonic(host)` needs the whole `Host`, so a function that only reads a clock holds every authority (SPEC.md:1465). | cited |
| H6 | Indirect calls are "unknown" (crank_lang/semantics/function_effects.py:116-118), so a function value hides what it reaches. | cited |
| H7 | No process or network capability exists; `Host` has `stdin`, `stdout`, `stderr`, `files` (core/host.crk:18-23). SPEC.md:752 still lists only the three streams. | cited; SPEC line is stale |

docs/status/language-gaps.md:226 says only docs/design/tooling-design.md mentions
`DirectoryAccess` or `openat`; neither word appears there at 9b601f41. The existing
openat design is the first library design of 2026-12-10, which never reached `dev`
(section 3, "Path rules", and section 6, native `openat` with `O_NOFOLLOW`
per component). This design adopts those path rules and makes them a type.

## 4. The rule (proposal)

### 4.1 Effect kinds and capability types

| Kind | Capability types | Root |
| --- | --- | --- |
| `files` | `DirectoryAccess`, `FileAccess` | `host.files` (a `DirectoryAccess` on the program's directory) |
| `anywhere` | `AnywhereAccess` | `host.anywhere` (any path of the host, as the user names it) |
| `process` | `ProcessCap` | `host.process` |
| `net` | `NetCap` | `host.net` |
| `clock` | `MonotonicClock`, `WallClock` | `host.clock`, `host.wall_clock` |
| `stdio` | `Stream`, `IO` | `host.stdin`/`stdout`/`stderr` |
| `foreign` | none; see 4.4 | the `extern` declaration |

All are `core.host` records with private fields, affine, attenuable only
downwards, minted only by `mint`, exactly as tokens are today
(SPEC.md:770-780). The freestanding profile has none of them.

### 4.2 Reach and authority

For each function F the checker computes two sets after lowering, reusing
the fixed point of crank_lang/semantics/function_effects.py:148-178:

- **reach(F)**: the kinds of the host intrinsics F can execute, transitively
  through direct calls, function values (4.5) and foreign imports (4.4).
  Each reserved intrinsic gets one kind: `read_host_file` is `fs`,
  `__time_monotonic_ns` is `clock`, and so on. This splits today's
  `may_io` (crank_lang/semantics/function_effects.py:136) by kind.
- **authority(F)**: the kinds of every capability type reachable through the
  type graph of F's parameters, its `using` context and, for a closure, its
  captured environment. A record with a `DirectoryAccess` field contributes `fs`;
  `Host` contributes every kind.

**Rule E410.** reach(F) must be a subset of authority(F) for every function
F outside `core.*`. The message names the missing kind and prints the shortest
call chain from F to the intrinsic.

Inside `core.*` the rule holds per exported function (the token parameter is
what makes the intrinsic call legal); `core.host.mint` is the one exemption,
since it creates the root.

Because tokens are unforgeable, E410 cannot fire for a program that only
uses `core.fs` and `core.io` through tokens: those calls already need the
token as an argument. E410 fires for what the token discipline cannot see:
foreign imports (H2), function values (H6) and the legacy paths below.

### 4.3 Pure and arena-only functions

A function whose authority set is empty cannot reach fs, process, net or
clock. Proposal: two named classes, computed, not declared:

- **pure**: empty authority, and reach contains no allocation flag
  (`may_allocate`, crank_lang/semantics/function_effects.py:138).
- **arena-only**: empty authority, and every allocation goes through an
  `Arena` or `Allocator` parameter.

An optional assertion locks a class in: `fn parse(...) -> Error!Ast effects()`
means "authority and reach are empty"; `effects(fs)` allows exactly `fs`.
A body that exceeds its assertion is E413 even if the caller passes the
token. A module may write `effects()` once in its header to assert it for
every function (E413 per offending function). Parser, formatter and
codec modules are the intended users.

### 4.4 Foreign imports

`extern "C" fn f(...) effects(net);` declares the kinds a foreign function
may exercise. Without a clause it is `effects(fs, process, net, clock)`, the
conservative reading today's analysis already takes (crank_lang/semantics/function_effects.py:125-127).
A pure C library declares `effects()`. Calling `f` adds its kinds to the
caller's reach, so E410 then requires the caller to hold matching tokens,
even though C does not receive them. The declaration is the audit point and
already sits behind `unsafe` and the `allow-unsafe` gate (E805,
docs/design/tooling-design.md section "Diagnostic codes"). A false `effects()` is
an unsafe author's error, like any `unsafe` contract
(docs/design/unsafe-model-design.md:342-363).

### 4.5 Function values and closures

A function type may carry a row: `fn(i32) -> i32` has the empty row;
`fn(ref Path) -> fs.Error!Buffer(u8) effects(fs)` allows `fs`. Converting a function
to a value of a type whose row is smaller than its reach is E412. An indirect
call then adds the row, not "unknown", to the caller's reach. For a closure
the captured tokens count as authority (4.2), so a closure that captures
`host.fs` may have an `effects(fs)` type, and its creator must hold `fs`
anyway. Function values passed to `extern` callbacks keep the D5 rules
(`CFn`, SPEC.md:1077-1078).

### 4.6 Attenuation by kind

`time.monotonic(host)` migrates to `time.monotonic(ref host.clock)`; passing
a whole `Host` below `main` gives warning W410 ("pass the leaf"), because a
signature taking `ref Host` grants every kind and says nothing to a reviewer.

## 5. DirectoryAccess, FileAccess and the parsed Path (proposal)

### 5.1 Path

```
// core/path.crk
pub distinct type SegmentName = Buffer(u8) { base }
pub enum Segment { Name(SegmentName) }
pub type Path { private bytes: SafePath, private count: u32 }

export fn parse(space: mut Allocator, raw: []u8) -> Error!Path
export fn join(space: mut Allocator, base: ref Path, rest: ref Path) -> mem.Error!Path
export fn segments(p: ref Path) -> PathSegments   // iterator of Segment
```

- P1. **No escape is representable.** `Segment` has no `Parent` and no
  `Root` variant. A `Path` is a sequence of names, relative by construction.
  Adding a variant later breaks every exhaustive `match` on it (SPEC.md
  section "Enums and exhaustive matching"), so the change cannot slip in.
- P2. **One parser.** `parse` splits on `/` and rejects: an empty input; an
  absolute path; an empty segment (`a//b`); `.` and `..`; NUL; `\` and `:`
  on every target, so Windows drive and stream syntax cannot appear in a
  segment; any byte below 0x20; invalid UTF-8. Errors are
  `path escapes directory` (`..`, absolute) and `invalid path segment`
  (everything else), the same text on all four backends.
- P3. **No normalisation.** `parse` never rewrites `a/./b` or `a/x/../b`; it
  rejects them. A differential needs two parsers to disagree on a rewrite;
  with no rewrite and one parser there is nothing to disagree about.
- P4. **Literals are checked at compile time.** `path.parse` applied to a
  string literal is folded by the checker, and an invalid literal is E415.
- P5. `SafePath` is the distinct type of docs/design/distinct-types-design.md 8.1,
  exporting `base` only. The bytes are the segments joined by `/`; because
  no segment contains `/`, NUL, `\` or `:`, the joined form has exactly one
  reading on POSIX, Windows and WASI.

### 5.2 DirectoryAccess and FileAccess

```
// core/fs.crk
export fn open_dir(d: ref DirectoryAccess, p: ref Path) -> fs.Error!DirectoryAccess
export fn open_read(d: ref DirectoryAccess, p: ref Path) -> fs.Error!FileAccess
export fn create(d: ref DirectoryAccess, p: ref Path) -> fs.Error!FileAccess
export fn read_file(d: ref DirectoryAccess, space: mut Allocator, p: ref Path) -> fs.Error!Buffer(u8)
export fn read_only(d: DirectoryAccess) -> DirectoryAccess
```

- F1. Every operation takes a `DirectoryAccess` and a `Path`, never bytes. The result
  is beneath the directory or the call fails.
- F2. Rights are `read`, `write`, `create`, `list`, as bits that only shrink
  (the `rights & mask` rule of core/host.crk:35-49).
- F3. Symlinks are the host's half of P1. Native opens component by component
  with `openat(..., O_NOFOLLOW | O_CLOEXEC)`, or one `openat2` with
  `RESOLVE_BENEATH` on Linux where available; Clang and Direct Wasm use WASI
  `path_open` beneath a preopened descriptor (section 6 of the
  first library design). A symlink that leaves the directory fails
  with `path escapes directory`.
- F4. The host receives segments. The native runtime walks them with one
  `openat` each; the private Wasm ABI gains `dir_open(handle, ptr, len)`
  over the joined `SafePath` bytes, which P5 makes unambiguous.
- F5. `host.files` is a `DirectoryAccess` on the process's working directory, minted
  once. What the user names on the command line, an absolute path or one with
  `..`, opens only through `host.anywhere`, a capability of its own under the
  permission `anywhere`: a program without it stays beneath its directory, and
  the check is E410. Under `--wasi` such a path must be in a directory that the
  embedder gave.

Built: section "Directories" of SPEC.md. The operations that take a `DirectoryAccess` are in
`core:dir`, rights are read and write, and `Files` was removed with no deprecation
(M5 without M3's W413, and no E416): nothing is kept for old sources before launch.

### 5.3 ProcessCap and NetCap

- `ProcessCap` (`core:process`, docs/status/language-gaps.md:341-342 placement):
  `spawn(ref ProcessCap, program: ref Path, dir: ref DirectoryAccess, args: ref
  ArgVector)`. The program is a `Path` resolved beneath a `DirectoryAccess`, never
  `$PATH`; arguments are a vector, never a shell line. Attenuation:
  `process.only(cap, ref allowed)` narrows to a fixed program list.
- `NetCap` (`core:net`) is named and reserved; its operations wait for
  concurrency (docs/status/language-gaps.md:345-346). E410 applies to it from the
  first slice that adds an intrinsic.

## 6. NemesIIS chain in Crank (illustrative)

```
error ServeError { include path.Error, include fs.Error }

fn serve(root: ref DirectoryAccess, request: ref UntrustedText, space: mut Arena) -> ServeError!void {
    let rel = try path.parse(mut space, untrusted.bytes_for_path(request))
    let page = try fs.read_file(root, mut space, ref rel)
    ...
}
```

- Link 1: `../web.config` or `C:\x` fails in `path.parse` (P2); a symlink out
  of `root` fails at `openat` (F3). No second parser exists to disagree.
- Link 2: `request` cannot be concatenated into a template or query
  (distinct design C4); a code builder takes comptime fragments only.
- Link 3: `serve` has no `ProcessCap`, so neither it nor anything it calls,
  including a C library declared without `effects()`, can start a compiler:
  E410 at compile time, with the call chain. In-process compilation does not
  exist (SPEC.md:804-805).

## 7. Migration (proposal)

| Step | Change | Breaks |
| --- | --- | --- |
| M1 | `crank dev effects` reports kinds (`fs`, `process`, `net`, `clock`, `stdio`) and authority; schema `uni.function_effects` version 2 | nothing; version 1 fields stay |
| M2 | E410 and E412 as warnings W411 for one release; `extern` without an `effects` clause warns W412 | nothing |
| M3 | `core:path`, `DirectoryAccess`, `host.files` as a `DirectoryAccess` (done) | nothing |
| M4 | W411 becomes E410/E412; `time.monotonic(host)` becomes `time.monotonic(ref host.clock)` | sources that ignored M2 warnings |
| M5 | `Files`, `file_open` and the raw-path intrinsics removed (done) | every source with `Files` |

`ProcessCap` and `NetCap` are new, so their rules are errors from the
start. Existing tests in `tests/reject/host-*.crk` keep their codes
(SPEC.md:798-800).

## 8. Cost

- **When unused: none.** The analysis runs in the checker; no code, flag,
  header or import is emitted. A program without `Host` compiles to the same
  output, checked by the count gate as the host-token slice was
  (SPEC.md:792-796).
- **Compile time.** One more fixed point of the size the existing analysis
  already has (crank_lang/semantics/function_effects.py:148-178, linear in the call graph);
  estimate below 2% of check time on the compiler workload, to be measured
  in slice 1.
- **Run time.** Tokens stay 8-byte records; `IO` holds two of them. `path.parse` is a single pass over the bytes. Opening
  a path of n segments costs n `openat` calls natively where `openat2` is
  missing, against one `open` today (estimate; the stdlib design states the
  same trade-off).

## 9. Lowering per backend (proposal)

| Backend | Path and DirectoryAccess | Effect check |
| --- | --- | --- |
| Interpreter | `DirectoryAccess` holds a host directory fd in the fixture host; same parser | checker only |
| Native C | `openat`/`openat2` per F3; `DirectoryAccess` is an fd | checker only |
| Clang Wasm | WASI `path_open` beneath the preopen, or `env.dir_open` (F4) | checker only |
| Direct Wasm | same imports as Clang Wasm | checker only |

Error texts are identical on all four (P2, F3); the differential corpus
gains a path-escape fixture per backend.

## 10. Slice plan

| Slice | Content | Gate |
| --- | --- | --- |
| 1 | per-kind reach in crank_lang/semantics/function_effects.py, authority from types, report version 2 (M1) | unchanged outputs for version 1 fields; new golden reports |
| 2 | E410, E412, `extern ... effects(...)`, W410-W412 (M2) | tests/reject fixture per code; `core/` and `examples/` clean |
| 3 | `core:path` with E415; `DirectoryAccess`, `FileAccess`, `host.fs` on all four backends (M3) | four-backend differential with escape attempts (`..`, absolute, symlink out, `\`, NUL) |
| 4 | `effects()` assertions E413; `host.clock` leaf (M4) | count gate flat |
| 5 | `ProcessCap` and `core:process` | spawn fixture native and WASI-less Wasm reject |

## 11. Diagnostic codes

Checked against SPEC.md at 9b601f41 (codes in E001-E004, E101-E399 with
gaps, E700-E769, E800-E819, E900-E909) and the registry on
`docs/design-order`, which assigns E140-E149 to capabilities with E141-E144
used and ends at E389. No E4xx code exists in SPEC.md or under docs/.
E145-E149 stay with the host-token design (docs/status/language-gaps.md:348-349).
This design takes **E410-E419 and W410-W419**; the distinct-types design
takes E400-E409.

| Code | Meaning |
| --- | --- |
| E410 | function reaches an effect kind not in its authority; message shows the kind and the call chain |
| E411 | capability type as a `comptime` type argument of a generic outside `core.*`, where it would hide authority (constants already reject it, E708) |
| E412 | function value converted to a function type whose effect row is smaller than its reach |
| E413 | body exceeds its `effects(...)` assertion (function or module header) |
| E414 | malformed `effects(...)` clause: unknown kind, duplicate kind |
| E415 | string literal given to `path.parse` is not a valid path |
| E416 | not used: the raw-path `Files` API went without a warning release |
| E417-E419 | reserved |
| W410 | whole `Host` passed below `main`; pass the leaf |
| W411 | E410 or E412 during the migration release |
| W412 | `extern` declaration without an `effects` clause |
| W413 | not used, as E416 |

E141, E143, E144, E204 and E206 keep their meanings (SPEC.md:757-772).

## 12. Open questions for the owner

1. **Names: `DirectoryAccess` or `Dir`?** The first library design uses `Dir` and
   `File`; docs/status/language-gaps.md:338 names the process root `host.exec`. *Recommendation:* `DirectoryAccess`, `FileAccess`, `ProcessCap`, `NetCap`: the
   suffix says it is authority, which is the point of the type, and keeps
   `Dir` free for a directory listing value.
2. **Does `print` count as an effect?** It writes to stdout with no token
   (SPEC.md:791). *Recommendation:* keep it capability-free as a diagnostic
   channel, but report it in its own kind `diag`, excluded from "pure" in
   reports and forbidden under `effects()` assertions. It reaches no file,
   process, network or clock.
3. **Effect rows on function types (4.5) or forbid capturing tokens?**
   *Recommendation:* rows, default empty. Without them every callback is
   "unknown" (crank_lang/semantics/function_effects.py:116-118) and E410 cannot be sound.
4. **Default effects of an `extern` without a clause.** *Recommendation:* all
   four kinds, so the safe reading is the default and a pure library writes
   `effects()` once; this matches the conservative analysis today
   (crank_lang/semantics/function_effects.py:125-127).
5. **Absolute paths.** *Recommendation:* never parseable; the embedder grants
   extra preopens as additional `DirectoryAccess` roots, as WASI does.
6. **Windows reserved names (`CON`, `NUL`, trailing dots).** *Recommendation:*
   reject them in `parse` on every target, so the accepted set does not
   depend on the host (parity over permissiveness); measure nothing, it is a
   rule.
7. **Fix docs/status/language-gaps.md:226.** It points to docs/design/tooling-design.md for
   `DirectoryAccess`/`openat`, which has neither. *Recommendation:* point the row at
   this document.
