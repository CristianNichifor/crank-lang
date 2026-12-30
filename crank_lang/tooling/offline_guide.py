"""Small offline reference shipped in the same Python module as its renderer."""
import os
from pathlib import Path
import sys

from crank_lang.tooling.version_info import revision


ROOT = Path(__file__).resolve().parents[2]
SKILL_PATH = Path(".agents/skills/crank/SKILL.md")
FRONT_MATTER = """---
name: crank
description: Use when writing, checking or testing Crank source files (.crk).
---

"""
GUIDE = '''# Crank quick guide

Toolchain revision `{revision}`. For another checkout run `crank guide` there.

## Six golden rules

1. Save code in a `.crk` file. Use `//` for comments and `///` for docs.
   Import a bundled module whole, or select project names with `import shapes.{Point}`.
2. Bind once with `let` or change a binding with `mut`. Use `if` and `match`
   as statements. Assign or return inside the branches.
3. Call a function by name, module or trait. Write `Trait.method(ref value)`
   for a trait method taking `ref Self`. Keep the receiver explicit.
4. Write `ref`, `mut` or `move` at the call when required. A read-only
   `[]T` parameter borrows storage directly. Finish a loan before changing
   its backing storage. A move consumes the old value.
5. Supply storage explicitly. `buffer.reserve` starts with length zero.
   Push elements before indexing. Keep the allocator alive through last use.
6. Declare error variants. Propagate with `try`, handle with `catch` or
   leave with `fail E.Variant`. Use `defer` for cleanup on every block exit.

## Translate Rust or C

| Rust or C habit | Crank |
| --- | --- |
| `use std::...` | `import "base:mem"` |
| `struct Point { int x; };` | `type Point { x: i32 }` |
| `let mut n = 0;` | `mut n: i32 = 0` |
| `int a[2] = {1, 2};` | `let a = [2]i32 { 1, 2 }` |
| `&[u8]` | `[]u8` |
| `resize(&mut items)` | `resize(mut items)` |
| `Vec<u8>` | `Buffer(u8)` |
| `items.push(7)?` | `try buffer.push(mut items, 7)` |
| `Result<u32, E>` | `E!u32` |
| `return Err(E::Empty);` | `fail E.Empty` |

## Avoid common mistakes

- A generic `[]T` parameter infers `T` only from a slice. Write
  `first(view(table))` or `first(i32, table)`. A `mut []T` takes `mut x`.
- A `str` variable is not a slice. Write `bytes.starts_with(view(word), "a")`.
  Match a `Buffer(u8)` with `match view(b)`.
- Move an owner once. Write `return move out` and `field: move value`.
  Borrow with `ref` when the caller still needs the value.
- Name the error type. Write `E!T`, never a bare `!T` or `fail "text"`.
  Translate a cause with `catch fail E.Variant`. Every allocation needs `try`.
- `bytes.split_once(line, ':')` gives `Some` at the first separator. Its
  `left` and `right` borrow the input, and `None` means no separator.

## Try a complete file

Save this as `main.crk`. It prints 42.

```crk
import "base:mem"

type Counter { total: i32 }

fn add(counter: mut Counter, values: []i32) {
    for value in values { counter.total += value }
}

fn pair(heap: mut Allocator) -> mem.Error!Buffer(i32) {
    mut items = try buffer.reserve(i32, mut heap, 2)
    try buffer.push(mut items, 19)
    try buffer.push(mut items, 23)
    return move items
}

fn answer() -> mem.Error!i32 {
    mut heap = system_allocator()
    let items = try pair(mut heap)
    mut counter = Counter { total: 0 }
    add(mut counter, items)
    return counter.total
}

fn main() -> mem.Error!void {
    print(try answer())
}

test "sum" {
    assert_equal(try answer(), 42)
}
```

Run `crank check main.crk --json`, `crank run main.crk` and `crank test main.crk`.
Use `crank --explain CODE` for diagnostics and `crank api core:bytes --declared`
to look up signatures. Check formatting with `crank fmt --check main.crk`.
'''


def render(*, skill=False):
    commit, _ = revision(ROOT)
    return (FRONT_MATTER if skill else "") + GUIDE.replace("{revision}", commit or "unknown")


def install(text):
    """Create just the local skill, with the directory rules used by crank new."""
    from crank_lang.tooling.project_init import _directory

    folder = Path.cwd()
    for part in SKILL_PATH.parent.parts:
        folder /= part
        try:
            with _directory(folder, new=True):
                pass
        except FileExistsError:
            # The next descent, or the final open, validates this component.
            pass
    with _directory(folder, new=False) as (base, fd):
        entry = base / SKILL_PATH.name
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        try:
            handle = os.open(entry, flags, 0o666, dir_fd=fd)
        except FileExistsError:
            raise ValueError(f"{SKILL_PATH} already exists. Review it before replacing it.") from None
        original = os.fstat(handle)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(text.encode("utf-8"))
        except (OSError, KeyboardInterrupt):
            # Do not leave a partial skill behind or remove a replacement.
            try:
                current = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                if os.path.samestat(original, current):
                    os.unlink(entry, dir_fd=fd)
            except OSError:
                pass
            raise


def run(args):
    text = render(skill=args.topic == "skill")
    if not args.install:
        sys.stdout.write(text)
        return 0
    try:
        install(text)
    except (OSError, ValueError) as error:
        print(f"crank guide: {error}", file=sys.stderr)
        return 1
    print(SKILL_PATH)
    return 0
