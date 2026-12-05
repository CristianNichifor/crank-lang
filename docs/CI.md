# GitHub CI

`.github/workflows/correctness.yml` configures native Linux x64 and ARM64
correctness jobs. It has not been run on GitHub yet. This checkout has no Git
remote, so there is no remote workflow run or ARM64 hardware result to cite.

## Runner and tool contract

The matrix uses `ubuntu-24.04` and `ubuntu-24.04-arm`. GitHub documents the latter
as a standard ARM64 hosted runner. Availability and billing depend on repository
visibility and account policy; the owner must check that entitlement. This
workflow does not silently substitute emulation. The environment check verifies
`x86_64` or `aarch64` and records the runner image identifiers.
[GitHub hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)

Python 3.14.0 and Node 24.11.1 are exact patch pins for the test environment.
GitHub's Python manifest includes Ubuntu 24.04 distributions for both
architectures, and Node publishes both Linux distributions.
[Python distributions](https://github.com/actions/python-versions/blob/main/versions-manifest.json),
[Node release](https://nodejs.org/en/blog/release/v24.11.1/)

`scripts/ci_bootstrap.sh` runs only under GitHub Actions on Ubuntu 24.04. It
installs Clang/LLD/compiler-rt **22** from LLVM's official signed apt repository,
checking its documented primary signing-key fingerprint before configuring a
repository-scoped `signed-by` key. LLVM supports amd64 and arm64 packages.
Clang 18 is insufficient: its Wasm linker lacks `--no-growable-memory`, which
our default fixed-region build requires. The bootstrap checks that option.
[LLVM packages and signing key](https://apt.llvm.org/),
[LLVM 18 linker options](https://github.com/llvm/llvm-project/blob/release/18.x/lld/wasm/Options.td)

The LLVM major is fixed; apt package revisions and hosted VM images can change.
Their exact versions are recorded, not claimed immutable. The workflow pins each
external action to a full commit SHA and uses actions with a Node 24 runtime.
Wasmtime 51.0.0 is installed using the two Linux wheel SHA-256 hashes in
`scripts/ci_requirements.txt`; pip must refuse source builds or unmatched wheels.
[Wasmtime release metadata](https://pypi.org/pypi/wasmtime/51.0.0/json)

## Checks and evidence

Each architecture runs these independent phases after environment validation:

1. `python uni.py verify`, which runs full unittest discovery once, plus
   interpreter/native/Clang-Wasm/direct-Wasm conformance, rejection tests and
   the existing native AddressSanitizer,
   UndefinedBehaviorSanitizer and LeakSanitizer corpus. Sanitizer failures are
   failures, never converted into skips. The environment rejects ptrace before
   running the leak checks.
2. `scripts/check_wasmtime.py` for the standalone runtime corpus, including the
   exact fixed-region, allocator-authority and key-policy outputs, same-instance
   reuse, fresh-instance traps and freestanding nested region binary proofs.
   See [PORTABILITY.md](PORTABILITY.md) for corpus and optimization limits.

The CI driver records source hashes, commit, dirty state, tool versions and
binary hashes, installed package versions, runner identifiers, per-phase command,
exit code and complete stdout/stderr. It rechecks source hashes after each phase.
Timeouts kill the entire subprocess group. The job has a 90-minute ceiling;
individual phases also have bounded timeouts (40 minutes for combined verification,
20 for Wasmtime). CI sets the verifier’s inner unittest deadline to
1800 seconds (the local default is 600); this is a failure deadline, not a claim that slower ARM64 execution
has already completed within it. Nothing invokes benchmark timing.

Artifacts retain `outputs/ci/` and the conformance JSON report for 14 days,
including failure logs and Wasmtime modules/manifests. Later phases still run
when an earlier test phase fails, provided environment setup succeeded. These
artifacts are test evidence, not release packages or trusted build inputs.

## Pull requests and owner steps

The workflow uses `pull_request`, `push` and manual dispatch, with only
`contents: read`. It does not use `pull_request_target`, repository secrets,
self-hosted machines, write permissions, package publishing or deployment.
Checkout does not persist credentials; there are no caches restored from
untrusted pull requests. GitHub may require an owner's approval before a
first-time contributor's job starts.
[GitHub secure use guidance](https://docs.github.com/en/actions/reference/security/secure-use)

The owner still needs to publish the repository, choose its visibility, enable
Actions under the account's policy, and select required checks in branch rules.
No remote, repository setting, branch rule or publishing action was changed by
this work. A green local gate does not establish a GitHub runner result. ARM64
hardware validation remains pending until this workflow actually succeeds there.

CI sets `UNI_UNIT_TEST_TIMEOUT_SECONDS=1800` for the verifier’s single unit phase. The local default remains 600 seconds; values outside 60–3600 or non-integers are rejected. The outer conformance phase remains capped at 2400 seconds.
