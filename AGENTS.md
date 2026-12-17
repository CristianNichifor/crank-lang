# Notes for coding agents

Crank syntax is its own: do not carry over Rust, Zig or C forms. Before writing
Crank code, read [docs/reference/agent-quick-reference.md](docs/reference/agent-quick-reference.md);
[SPEC.md](SPEC.md) is the authority.

Check a change with the commands CI runs:

- `./crank fmt --check FILE.crk`
- `./crank test FILE.crk --backend all`
- `./crank test docs --docs` for documentation examples
- `python3 -m unittest discover -s tests -p 'test_*.py'` for the compiler
