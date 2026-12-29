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

If the compiler pin changed while a cache was missing, restore the exact
locked snapshot first. This leaves the manifest and lock untouched.
After restoring all missing snapshots, run `crank lock --check`, review
the changes and run `crank lock` before updating dependencies.

## Preview a pinned commit

Run the preview from the consumer directory. Add `--update` when switching
to a different reviewed commit.

```sh
rev=$(git -C ../numbers rev-parse HEAD)
crank add math --git ../numbers --rev "$rev" --dry-run --json
```

A matching pin with a verified cache needs neither Git nor the original
repository. Otherwise a local preview reads committed blobs into a temporary
directory outside the project and removes it on exit. Select a temporary
directory outside the project if your system normally uses one inside it.
The preview leaves the project, lock and cache untouched. It never fetches
an HTTPS repository. An HTTPS preview requires the exact URL and commit
already pinned and cached. A missing cache or different commit produces a
diagnostic.

The [preview report](local-dependencies.md#preview-a-local-addition-or-update)
includes `previous_origin`, `origin` and the proposed `cache` action. A new
dependency uses `install`, an existing verified snapshot uses `reuse`,
a missing copy of the same pin uses `restore`, and an update to another
commit uses `replace`. Restoring a missing cache gives `status` of `changed`
even when the manifest and lock bytes would stay the same. Without `--json`,
the command prints the action, origin and changed files for review.

## Apply changes

Use one project writer at a time. An interrupted update can require
restoring the cache from the locked commit. Git must be installed to
populate it. HTTPS uses Git with redirects, prompts and user configuration
disabled. Servers must allow fetching the requested commit. SSH, credentials
in URLs, branches, tags, submodules and symbolic links are unsupported.
Only visible Crank source files are installed. Hidden source paths are
rejected. The project selects its dependencies and their grants explicitly.
