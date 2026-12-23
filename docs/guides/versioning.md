# Versioning and release milestones

Crank currently publishes source development snapshots identified by their full
Git commit. It has not assigned a numbered language/compiler release. The old
`v0.4` specification heading described a development milestone, not a product
release or a measure of completeness. Historical proposals, diagnostics and
benchmark archives may retain older milestone labels; they do not assign the
current product version.

## First numbered release

The proposed first public prerelease is `0.1.0-alpha.1`, followed by alpha
increments for deliberately published, tested snapshots. This proposal does not
create a tag or release. Feature commits and merged PRs do not automatically bump
the product version. Existing commit-pinned benchmark archives remain unchanged.

A numbered prerelease should include a clean source revision, passing required
CI on the advertised targets, reproducible installation/build instructions,
release notes, known limitations, and an explicit compatibility statement.

## Compatibility milestones

- Alpha: syntax, ownership rules, library APIs and artifacts may change. Record
  breaking changes and migration guidance in release notes.
- Beta: the declared release scope is feature-complete; focus on compatibility,
  diagnostics, documentation and fixes. Publish any remaining exceptions.
- `1.0.0`: establish a documented compatibility policy for supported language
  syntax/semantics, library APIs, CLI and supported targets. State separately
  whether C ABI, module artifacts and package formats are stable.

### The 1.0 policy

Nothing below is built before 1.0, and before launch old forms are deleted
without a warning period. At 1.0 the policy states:

- **Language version per package.** `crank.toml` names it; the compiler accepts
  exactly the versions it lists. Source files carry no marker.
- **Safety exception.** A new edition may refuse unsafe code that an older one
  accepted, so a safety fix never waits for compatibility.
- **Migration rule.** A change to accepted code ships with an automatic
  `crank fix` rewrite where one can be proven; otherwise a clear error and a
  migration note.
- **`deprecated`.** No message template. The deprecated function's body is a
  call to its replacement, which the compiler checks, and `crank fix` puts that
  body in place of old calls where safe. Open: `crank fix` demands identical
  emitted code today, so this rule needs its own proof first.
- **The standard library is shared by all packages**, so editions cannot version
  it. `core:` is frozen right before 1.0, after its names and shapes are right.
- **API comparison.** `crank api --check` is the base. Enforcing version numbers
  waits for packages and a registry.
- **Binary interface.** Layout inside a build stays free (SPEC.md: no public
  aggregate ABI). The language-neutral description is the WebAssembly component
  interface, not a Crank-only ABI file. Keep owned opaque handles, and an
  "open" enum for exported enums that may gain variants.

Rejected: a symbol versioning attribute (two exported functions do it) and a
built-in `@extensible` record (a library can do it).

Feature count, competitor version numbers, benchmark wins and self-hosting do
not determine release numbers. Self-hosting is a separate engineering milestone;
a Python bootstrap compiler can still have an intentional release contract.

Once numbered releases exist, never move or reuse their tags. Fixes get a new
release. Release publication and promotion to `main` remain owner-controlled;
normal changes use branches and PRs targeting `dev`.

## Identify a toolchain

`crank --version` (or `crank version`) prints the source revision and the
compiler digest. It reads only the toolchain directory. It does not run Git,
search parent directories or use the network.

```text
crank revision 0123456789abcdef0123456789abcdef01234567 (install)
compiler = "crank sha256:..."
```

- An installed toolchain reports the commit in its `REVISION` file as
  `install`. A Git checkout reports the commit of `HEAD` as `checkout`.
  A checkout can contain uncommitted changes that the commit does not name.
- The revision is `unknown` when neither source gives a full commit ID.
  The command still exits with status 0.
- The second line is the `compiler` line that `crank lock` writes. It covers
  the bundled `base:` and `core:` sources, not the Python compiler. Compare it
  with a project's `crank.lock` to see whether the lock was written with the
  same bundled modules.

`crank version --json` prints one object with sorted keys: `schema`
(`crank.version`), `schema_version` (1), `release` (`null` until a numbered
release exists), `revision` (a string or `null`), `source` (`install`,
`checkout` or `null`) and `compiler`.
