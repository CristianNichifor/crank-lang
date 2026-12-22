# Check project changes in an editor

Start `crank lsp` and open the [project entry](../reference/project-entry.md)
to check a program under its own permissions. The editor treats each open
Crank source as an explicit entry. An imported file can also have diagnostics
when checked on its own. Opening the parent workspace does not give a member
another member's collection roots, permissions or lockfile.

The editor reads `crank.toml` and `crank.lock` from disk. Save a manifest
before expecting its policy to change. Configure the client to send
`workspace/didChangeWatchedFiles` for `*.crk`, `crank.toml` and `crank.lock`,
including files written by command-line tools. A save notification for
either configuration file also rechecks open entries.

Open source buffers take precedence over source files on disk. For pinned
imports the server compares the UTF-8 bytes of the buffer with the saved
pin. Even a change between LF and CRLF can trigger E802. Keep the editor's
line endings consistent with the checkout.

To reproduce this with a [local collection](local-dependencies.md), open its
consumer and change a return value in the imported source without saving.
The consumer reports E802. Revert the edit or close the buffer without
saving to check the original file again. To adopt a change, save and review
the source, then explicitly update the consumer's pin. Another member
using the same source keeps its own pin. The editor never writes the lock.

Save a Crank source file to run ownership checks on it and its open
importers. For a loan conflict, follow the related locations to the storage,
borrower and last explicit use when available. Clients without related
location support show these notes in the diagnostic text. Editing refreshes
the diagnostics. Save again to repeat the full ownership check.

Hover over the opening bracket of an indexed access to see why the native
backend retains a bounds check. The server uses the current buffers and
computes the report on demand. A missing hover can also mean the program
could not be lowered.
