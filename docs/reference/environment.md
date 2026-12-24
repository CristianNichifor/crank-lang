# Explicit environment grants

Build a [grant](../../core/environment.crk) in the application and pass it
by `ref` to a library that needs configuration. Every entry in that grant
is visible to the library. Give different consumers separate grants when
they should see different values.

```crk test
import "core:environment"

test "select the mode for one consumer" {
    mut heap = system_allocator()
    mut settings = try environment.empty(mut heap)
    try environment.add(mut settings, "MODE", "batch")
    let mode = try environment.get(ref settings, "MODE")
    assert_equal(mode.len, 5)
}
```

Names match `[A-Z_][A-Z_0-9]*` to avoid case aliases across platforms.
Values may be empty and may contain equals signs. Invalid names, repeated
names and embedded zero bytes in values give `InvalidName`, `DuplicateName`
and `InvalidValue`. Failed additions preserve existing entries.
`get` borrows the value and reports `VariableNotSet` for an absent name.
`entries` borrows sorted, zero-terminated `NAME=value` records. These
operations work on all four engines without a host or permissions.

To copy one variable at application startup, call
`try environment.copy_from(mut settings, ref host, mut heap, "MODE")`.
This requires the project's `env` permission and forwards `os.env` errors.
The allocator pays for a temporary query result. The grant owns its copy.
The grant does not restrict a caller that separately holds the host.

## Launch a child

Use `try process.run_env_timeout(host.process, command, settings, mut heap, mut out, mut err, limit, timeout_ms)`.
The call needs the `process` permission. A grant built from literals needs
no `env` permission. The allocator provides scratch space for the command
and entries. A bare executable name fails with `ProcessFailed` before launch.
Supply a path such as `./probe` to avoid a host PATH search.

Only the grant is passed as the child's environment. An empty grant
passes an empty environment. Standard input, working directory, temporary
capture storage, timeout cleanup and return values follow
[`run_timeout`](process.md). The child still runs with the host's OS
privileges. This operation does not sandbox it.

The interpreter and hosted native builds support POSIX and Windows.
On Windows use UTF-8 values and at most 98,301 encoded entry bytes
including separators. Provide any system variables the chosen executable
needs explicitly. Both Wasm backends reject `core:process` with E209.
The [local fixture](../../tests/fixtures/environment-child.crk) exercises
empty and selected environments with the same command.
