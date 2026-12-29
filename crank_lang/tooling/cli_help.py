"""The top-level help of crank: every command once, grouped by task.

The text is plain and wrapped at a fixed width, so it is the same bytes in
any terminal. A command that no group names is listed under "Other commands"
and is never hidden.
"""
USAGE = "crank COMMAND [OPTIONS]"
WIDTH = 80
_NAME_COLUMN = 20

GROUPS = (
    ("Start a project", ("new", "init", "guide")),
    ("Daily workflow", ("check", "run", "test", "fmt", "build")),
    ("Dependencies and workspaces", ("add", "lock", "publish", "sbom", "workspace")),
    ("Understand a program", ("explain", "doc", "api", "effects", "report", "bounds", "fix")),
    ("Editor and interactive use", ("lsp", "playground", "play")),
    ("Measure and compare output", ("snapshot", "bench", "profile")),
    ("Foreign code and special hosts", ("bindgen", "call", "run-wasi-filter", "run-wasm-workers")),
    ("Compiler inspection", ("tokens", "ast", "ir")),
    ("Toolchain", ("env", "version", "verify", "fuzz", "demo")),
)

OPTIONS = (
    ("-h, --help", "Show this list; crank COMMAND --help shows the options of one command"),
    ("--version", "Same as crank version"),
    ("--explain CODE", "Same as crank explain CODE"),
    ("--explain-checks FILE", "Same as crank bounds FILE"),
)


def grouped(names):
    """[(title, names)] covering each of names exactly once, in group order."""
    names = list(names)
    known = set(names)
    seen = set()
    sections = []
    for title, members in GROUPS:
        members = [name for name in members if name in known and name not in seen]
        seen.update(members)
        if members:
            sections.append((title, members))
    rest = [name for name in names if name not in seen]
    if rest:
        sections.append(("Other commands", rest))
    return sections


def _entry(name, summary):
    import textwrap
    indent = " " * (_NAME_COLUMN + 2)
    head = f"  {name:<{_NAME_COLUMN - 2}}"
    if len(head) > _NAME_COLUMN:
        return [head.rstrip()] + textwrap.wrap(summary, WIDTH, initial_indent=indent, subsequent_indent=indent)
    return textwrap.wrap(summary, WIDTH, initial_indent=head + "  ", subsequent_indent=indent) or [head.rstrip()]


def render(summaries, description):
    """The help text for {command: summary}, which keeps registration order."""
    import textwrap
    lines = [f"usage: {USAGE}", ""]
    lines += textwrap.wrap(description, WIDTH) + [""]
    for title, names in grouped(summaries):
        lines.append(f"{title}:")
        for name in names:
            lines += _entry(name, summaries[name] or "")
        lines.append("")
    lines.append("Options:")
    for name, summary in OPTIONS:
        lines += _entry(name, summary)
    return "\n".join(lines) + "\n"
