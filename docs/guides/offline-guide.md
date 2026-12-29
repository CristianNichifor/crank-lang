# Offline Crank guide

Run `crank guide` from any directory for six rules, ten translations from
Rust or C and a complete example. Copy the Crank block into `main.crk`,
then run `crank check main.crk`, `crank run main.crk` and `crank test main.crk`.
The program prints 42. For more examples, see the
[agent quick reference](../reference/agent-quick-reference.md).

The text ships with the compiler and needs no network access. The revision
comes from the checkout's HEAD or the installed toolchain's `REVISION` file.
A copy without either reports `unknown`. Compare it with `crank version`
when switching checkouts. Local edits do not change the recorded commit.

## Give the guide to an agent

`crank guide skill` prints the same guide with skill metadata. Both forms
fit in 4,000 UTF-8 bytes. To install it for a project, run this from its root.

```sh
crank guide skill --install
```

This creates `.agents/skills/crank/SKILL.md` under the current directory.
The command creates missing directories and refuses linked directories or
an existing skill file. A copy stays pinned until you replace it. To update,
compare `crank guide skill` with the saved file, preserve any local edits,
then move the old file aside before installing again. To uninstall, remove
only that file.
