# Choosing a registry release

Use an exact version when you have reviewed a particular release. To
choose from a range, quote the entire constraint in the shell. Crank
compares major, minor and patch numbers in that order. For example,
`1.10.0` is newer than `1.9.9`, regardless of directory order.

| Constraint | Matching stable releases |
| --- | --- |
| `1.2.3` or `=1.2.3` | Only 1.2.3 |
| `>=1.2.3, <2.0.0` | From 1.2.3 inclusive to 2.0.0 exclusive |
| `>1.2.3, <=1.3.0` | From 1.2.4 through 1.3.0 |
| `~1.2.3` | At least 1.2.3 within 1.2 |
| `^1.2.3` | At least 1.2.3 within major version 1 |
| `^0.2.3` | At least 0.2.3 within 0.2 |
| `^0.0.3` | Only 0.0.3 |
| `*` | Any stable release |

Every comma-separated term must hold. Use `*` only on its own. Spaces
and tabs are allowed around terms and after operators. A caret keeps the
first nonzero component fixed, with `^0.0.0` matching only 0.0.0.
These ranges express your choice of acceptable releases. Review API
and permission changes before adopting a new release.

Use three unsigned decimal components written with ASCII digits. Each
must fit in a `u64`. Only zero itself can start with zero. Prefixes,
partial versions, prerelease labels and build metadata are unsupported.
This format applies to registry packages. See [compiler versioning](versioning.md)
for Crank itself.

Selection picks the highest matching version among the supplied releases.
An impossible range such as `>=2.0.0, <2.0.0` is an error even in an empty
registry. A valid range with no available match reports a separate error.
