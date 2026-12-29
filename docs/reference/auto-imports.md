# Namespace import fixes

In an editor running `crank lsp`, open the quick fixes on a missing
namespace. For example, a call to `bytes.starts_with(view("ab"), view("a"))`
can offer `import "core:bytes"`. The diagnostic for a missing namespace
in a signature such as `fn f() -> io.Error!void` may appear on the
declaration keyword.

The server checks the canonical bundled module name and top-level files
in the project and configured [collections](collections.md). A new plain
module such as `scores.crk` counts while its buffer is open, even before
the first save. Save it before checking the project from the command line.
If more than one root supplies the name, choose a module explicitly. Write nested
paths and selective imports by hand. If the file already imports a module
with an alias, use that alias.

The fix inserts one import in the current file, preserving the module header
and attached item documentation. The server first checks the edit using
open buffers, including unsaved edits in imported files. It offers the edit
only if the resulting entry checks cleanly. Other errors may need attention
first. Existing permission declarations and dependency pins apply. The
server neither changes the manifest nor creates a lockfile.
