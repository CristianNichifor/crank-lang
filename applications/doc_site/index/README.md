# Check the documentation index

After [building the optional index](../README.md#persistent-page-index), run
`outputs/doc-site-index/program check docs outputs/doc-site.sqlite` to compare
the visible Markdown files with a read-only snapshot of the database.

| Exit code | Meaning |
| --- | --- |
| 0 | All paths and source bytes match. Standard output is empty. |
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
metadata. Use `refresh` to update the snapshot.
