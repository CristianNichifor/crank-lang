# Safety review sign-off

Copy this file, fill it in and send it with the findings.

## Review

| | |
|---|---|
| Reviewer | |
| Affiliation, and any tie to the project | |
| Commit reviewed (`git rev-parse HEAD`) | |
| Dates | |
| Hours spent | |
| Host: OS, Clang version, Node version | |

## Areas attacked

One row per area of [attack-ideas.md](attack-ideas.md) or of your own.

| Area | Method (hand programs, generator, reading the checker) | Programs tried | Hours | Findings |
|---|---|---|---|---|
| | | | | |

Areas not attacked, and why:

## Findings

One row per finding; attach the `.crk` file and the command for each.

| # | File | Command | Seen | Expected | Class (stale access, read-only write, drop, backend disagreement, `unsafe` library, rule text) | Severity |
|---|---|---|---|---|---|---|
| | | | | | | |

## After the fixes

| # | Fixing commit | Fixture (`tests/reject/...` or test name) | Checked again by the reviewer on commit |
|---|---|---|---|
| | | | |

## Notes that are not findings

Sound programs that were refused, unclear rules, unclear diagnostics:

## Statement

Mark one.

- [ ] I attacked the areas above on the commit named and found no program that
      breaks the claim in [README.md](README.md).
- [ ] I found the findings above. All are fixed and have a fixture, and I
      checked each fix on the commit named in the table.
- [ ] Findings remain open: numbers ______.

What this review does not cover:

Signature and date:
