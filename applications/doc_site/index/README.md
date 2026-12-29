# Check the documentation index

After [building the optional index](../README.md#persistent-page-index), run
`outputs/doc-site-index/program check docs outputs/doc-site.sqlite` to compare
the visible Markdown files with a read-only snapshot of the database.

| Exit code | Meaning |
| --- | --- |
| 0 | All paths and source bytes match and metadata values are nonempty BLOBs. Standard output is empty. |
| 1 | The index is stale. Standard output lists the differences in path order, one JSON object per line. |
| 2 | The comparison failed. Read the diagnostic on standard error and discard any output. |

For example, editing a paragraph, deleting a page and adding another can produce

```jsonl
{"path":"guide.md","status":"changed"}
{"path":"old.md","status":"removed"}
{"path":"reference/new.md","status":"added"}
```

A rename appears as a removal and an addition. A body edit counts even when
the headings stay the same. The comparison uses the same file selection as
`refresh`. It neither creates a missing database nor reparses the cached
metadata. If another SQLite client empties a page’s metadata or writes it
as a different storage type, `list` fails and `check` reports the page as
`changed`. Run `refresh` to regenerate the affected rows. These checks do
not validate the JSON inside a nonempty BLOB.

## List pages in a folder

Run `outputs/doc-site-index/program list outputs/doc-site.sqlite guides/setup`
to list every page under `guides/setup`, including nested folders. Omit the
folder for the whole index. Each JSON line keeps the full source-relative
path, title and headings. Output follows path byte order.

Use a source-relative folder with `/` between names, including on Windows.
Matching is literal and case-sensitive. Empty names, a trailing slash,
`.` and `..` are invalid. An unknown folder succeeds with no output.
Listing reads only the stored snapshot, so the source tree can be offline.

## Rebuilding the table with SQLite

All three commands check the index header and the `pages` schema in the
same transaction as the rows they read or change. The three non-null BLOB
columns can appear in any order. Keep `path` as the sole primary key and
`source` and `metadata` as ordinary columns. An incompatible schema causes
exit status 2 even if the index version still matches.
