# Pin a Git collection

Choose a reviewed 40-digit hexadecimal commit ID. From the consumer project
use a public HTTPS repository or a local Git directory.

```sh
rev=$(git -C ../numbers rev-parse HEAD)
crank add math --git ../numbers --rev "$rev"
crank lock --check
```

This reads committed Git blobs. A working tree edit has no effect until
committed. Import `"math:numbers"` for a file named `numbers.crk` at
the repository root. Crank stages the collection in `.crank-git/math`
beside the manifest and applies the [local dependency checks](local-dependencies.md).
It grants no permissions and runs no installation scripts.

The lock records the Git origin, full commit, source tree digest and
individual source digests. A local repository is identified by
`git+local#COMMIT` so its absolute path stays private. An HTTPS origin
includes the URL. Share the manifest and lock. Copy the cached collection
byte for byte for offline use, or repeat the same command to restore
a missing directory. Repeating the command verifies an existing cache
without contacting the remote. Normal builds, tests and lock checks never
fetch. To adopt a different commit, supply its ID and append `--update`.
Changed cache files stop the update. Keep local edits elsewhere and
restore the reviewed snapshot before proceeding.

Use one project writer at a time. An interrupted update can require
restoring the cache from the locked commit. Git must be installed to
populate it. HTTPS uses Git with redirects, prompts and user configuration
disabled. Servers must allow fetching the requested commit. SSH, credentials
in URLs, branches, tags, submodules and symbolic links are unsupported.
Only visible Crank source files are installed. Hidden source paths are
rejected. The project selects its dependencies and their grants explicitly.
