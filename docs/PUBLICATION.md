# First public repository preparation

Publishing remains an owner action. Local CI configuration does not establish
that GitHub-hosted jobs have run.

Before first publication:

1. The owner selected MIT OR Apache-2.0 for original code. Confirm the copyright
   attribution and install both license texts before publication; third-party
   components retain their own licenses. There is no implicit permission to
   redistribute merely because source is visible.
2. Choose the GitHub repository name and establish its development/default branch
   policy. This local repository currently has no configured Git remote.
3. Review the intended tracked source and historical benchmark evidence. Local
   absolute paths in raw reports are provenance, not portable run instructions;
   regenerate artifacts with the commands in the adjacent README.
4. Push the chosen branch and inspect the first Linux x64, real ARM64 and
   standalone Wasmtime CI results. Require successful checks before merging
   compiler changes. Do not describe an unexecuted workflow as validated hardware.
5. Keep generated build outputs, local tool environments and machine-specific
   caches outside version control. Published benchmark archives should retain raw
   data, hashes and explicit measurement limitations.

The project remains a work in progress. Native per-module incremental compilation
and owning-key readonly borrowing are unfinished. Fixed-region/allocator/key-policy
changes passed the recorded 1,129-check integration gate. GitHub-hosted CI still
requires its first remote execution before any real-ARM64 validation claim. Existing non-unwinding trap semantics
and target/resource-profile limitations remain in force.
