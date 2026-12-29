# Doc site

Turns a folder of Markdown into a static site.

```sh
./crank build applications/doc_site/main.crk --release --target native -o outputs/doc-site
outputs/doc-site/program --title Crank docs outputs/docs-html
```

```text
docs/design/a.md:16:1: no such heading: b.md#gone
216 pages, 217 files written, 1 faults
```

## Usage

```text
doc_site [--title TITLE] [--template FILE] [--outside URL] SOURCE OUTPUT
```

| Argument | Meaning |
| --- | --- |
| `SOURCE` | the folder; each `.md` file in it becomes an `.html` file, and other files are copied |
| `OUTPUT` | the folder for the site, which is made when it is not there |
| `--title` | the name of the site, on its list of pages and in the template |
| `--template` | the frame of all pages, in place of the one built in |
| `--outside` | the address of the folder around `SOURCE`, with a `/` at its end, for links that lead there |
| `--` | what follows is a folder, also when it starts with `--` |

A template is text with `{{title}}`, `{{site}}`, `{{root}}` (the way to the top folder, such as `../`),
`{{contents}}` (the headings below the first level, as `<li>`) and `{{content}}`.

A file is written only when its bytes change, and then in one step that replaces it whole. Files of pages
that are gone stay. Hidden names and symbolic links are passed over. Without an `index.md` in the top
folder, `index.html` is the list of all pages.

The status is 0 when all is well, 1 when there are faults, and 2 when a file could not be read or
written or the program stopped. Faults go to the standard error:

| Fault | Meaning |
| --- | --- |
| `no such file` | a link to a file or folder that is not in `SOURCE` |
| `no such heading` | a link to a part of a page that has no heading of that name |
| `link left out, its scheme is not allowed` | the text stays without its link |
| `not UTF-8 text` | the first broken byte; each becomes U+FFFD |
| `a page becomes a file of this name` | the file is not copied |

Lines and columns count from 1, and columns count characters. A link that leaves `SOURCE` by one folder
is not looked up; one that goes further is a fault. A link to a folder leads to its `index.md` or `README.md`.

## Persistent page index

The optional `doc_site_index` command runs on native Linux and macOS on x86-64 and ARM64
and on native Windows x64.
On Linux install the SQLite development package (`libsqlite3-dev` on Debian and Ubuntu).
On macOS use Clang with the active SDK. On Windows use Clang in a Visual Studio
x64 developer shell with the Windows SDK and `dumpbin`. All three hosts load
their system SQLite library.

```sh
./crank build applications/doc_site/index/main.crk --release --target native -o outputs/doc-site-index
outputs/doc-site-index/program refresh docs outputs/doc-site.sqlite
outputs/doc-site-index/program list outputs/doc-site.sqlite
```

In an x64 Developer Command Prompt use the same arguments with the Windows executable.

```bat
python crank build applications/doc_site/index/main.crk --release --target native -o outputs/doc-site-index
outputs\doc-site-index\program.exe refresh docs "%CD%\outputs\doc-site.sqlite"
outputs\doc-site-index\program.exe list "%CD%\outputs\doc-site.sqlite"
```

`refresh` maintains one source tree per database. Give it a database file path outside the source tree. Pages use the same
Markdown parser, titles, anchors and directory walk as the site generator. Each refresh reads all visible Markdown
files and compares their exact bytes with the indexed copies. It parses new and changed pages, removes vanished
paths, and commits the updates together. A failed refresh preserves the previous index. Unreadable pages and
subdirectories are reported by source-relative path. A successful refresh writes nothing to standard output.

`check SOURCE DATABASE` compares paths and exact source bytes against a read-only snapshot.
It lists added, changed and removed pages in path order as [JSON Lines](index/README.md).
It exits with 0 for a current index, 1 for a stale index and 2 for an error.

`list DATABASE [FOLDER]` opens the database read-only and writes one JSON object per line, ordered by source-relative
path. An optional [folder](index/README.md#list-pages-in-a-folder) restricts output to its subtree. Each object
contains `path`, `title` and `headings`. Each heading has a `level`, `id` and `text`, in document order. The database
stores these JSON objects in `pages.metadata` and the original source bytes in `pages.source`. Other programs can read
the snapshot between refreshes through SQLite.

The index project pins the [SQLite wrapper](../../libraries/sqlite/README.md) and its C input manifest in
`index/crank.lock`. Crank reports E824 for a missing link input or a mismatch in the ELF SONAME,
macOS SDK install name or Windows SDK import library. The site generator and its portable
tests build independently of SQLite.

## Markdown

The program follows the description of [CommonMark 0.31.2](https://spec.commonmark.org/0.31.2/). Of its 652
examples 496 give the same bytes; the others use what is missing below. From GitHub it has tables and the names of headings.

What differs:

- Raw HTML is text: `<b>` shows as it is written. This is on purpose.
- Only `http`, `https` and `mailto` links are kept.
- There are no link reference definitions (`[a]: b`), so `[a]` and `[a][b]` are text.
- Of the named characters 20 are known, such as `&amp;`, `&nbsp;` and `&mdash;`. Numbers all work.
- Containers beyond 100 inside each other are text.
- A row of a table that lacks cells gets one wide empty cell for all of them.
- There are no task lists, footnotes, strikethrough, or links from bare addresses.

## How it works

| Module | What it does |
| --- | --- |
| `markdown/source`, `characters`, `symbols` | bytes to UTF-8 text, places, kinds of characters |
| `markdown/blocks`, `tables`, `document` | lines to a list of blocks |
| `markdown/inlines`, `targets`, `entities` | the text of a block to pieces |
| `markdown/headings` | the names of headings |
| `markdown/render`, `html` | blocks and pieces to HTML |
| `site/links`, `names` | where a link leads |
| `site/pages`, `template` | whole pages, the list of pages, the report |

All that a page says goes through `html.text` or `html.url`, so it cannot write a tag, leave an attribute or
start a script. The time is linear in the size of a page, also for hostile ones. `crank.toml` gives `markdown/`
and `site/` nothing of the host.

`oracle.py` is a model that shares nothing with the program. The tests compare the two on `docs/` and on
random and damaged pages.

```sh
python3 -m unittest tests.test_doc_site
./crank test --backend all applications/doc_site/checks.crk
```
