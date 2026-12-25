# Add missing enum arms in the editor

On a non-exhaustive enum `match` (E192), request a quick fix on the
`match` keyword. **Add missing match arms with assert(false) placeholders**
appends a separate arm for each missing variant in declaration order. It
keeps the existing scrutinee, borrow or move mode, and arm bodies intact.
The editor uses the open version of imported declarations, including
unsaved changes.

For example, adding `Count(i32)` to an enum named `Event` can produce
`Event.Count(payload) { assert(false) }`. The binding gets a numeric suffix
if needed. A named-field variant binds its entire record, so the body
can use expressions such as `payload.width`.

**Replace each assertion before running this code.** Entering a generated
arm traps. The action is intentionally omitted from preferred fixes. It
never inserts a wildcard that would hide the next added variant.

The server checks the edited entry in memory, including ownership and
permission checks. It withholds the edit if errors remain, including a
missing return value or an unconsumed `MustConsume` payload. Resolve other
errors first. Literal ranges and missing cases inside nested patterns need
manual arms. An empty match supports a simple named scrutinee when the
enum name resolves directly.

A match on text without its wildcard arm (E702) gets `_ { assert(false) }`: no list of
texts is complete. A match on numbers needs a manual arm.

The existing branch keeps its behavior after the edit.

```crk test
enum Event { Started, Count(i32) }
fn visit(event: Event) {
    match event {
        Event.Started {}
        Event.Count(payload) { assert(false) }
    }
}
test "preserve the existing arm" { visit(Event.Started) }
```
