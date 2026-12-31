"""Generate one independent dispatch exercise. No session data is collected."""

import argparse
from pathlib import Path
import shutil

HERE = Path(__file__).resolve().parent
EDITS = (
    ("count_batches(view(routes))", "count_batches(routes)"),
    ("report(move manifest)", "report(manifest)"),
    (r"route != '\n' and route != '\r'", r"route != '\n'"),
)


def prepare(destination):
    code = (HERE / "reference.crk").read_text(encoding="utf-8")
    for correct, starter in EDITS:
        if code.count(correct) != 1:
            raise ValueError(f"Expected one occurrence of {correct!r}")
        code = code.replace(correct, starter)
    destination.mkdir(mode=0o700)
    (destination / "main.crk").write_text(code, encoding="utf-8")
    shutil.copyfile(HERE / "TASK.md", destination / "TASK.md")
    shutil.copyfile(HERE.parents[2] / "docs/reference/agent-quick-reference.md",
                    destination / "reference.md")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new directory under an existing parent")
    prepare(parser.parse_args().destination)
