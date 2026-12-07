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

Feature count, competitor version numbers, benchmark wins and self-hosting do
not determine release numbers. Self-hosting is a separate engineering milestone;
a Python bootstrap compiler can still have an intentional release contract.

Once numbered releases exist, never move or reuse their tags. Fixes get a new
release. Release publication and promotion to `main` remain owner-controlled;
normal changes use branches and PRs targeting `dev`.
