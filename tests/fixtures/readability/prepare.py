"""Copy one starter and its prompt to a new directory without including the grading key."""
import argparse
import json
from pathlib import Path
import re
import shutil

ROOT = Path(__file__).resolve().parent
SUITES = {name: json.loads((ROOT / file).read_text(encoding="utf-8"))
          for name, file in (("original", "cases.json"), ("workflows", "workflows.json"))}
PAIRS = {topic: pair for suite in SUITES.values() for topic, pair in suite.items()}
if len(PAIRS) != sum(map(len, SUITES.values())):
    raise ValueError("readability topics must be unique across suites")


def prepare(task, destination, rename=None):
    topic, mode = task.rsplit("-", 1)
    pair = PAIRS[topic]
    source = (ROOT / f"{topic}.crk").read_text(encoding="utf-8")
    if mode not in ("edit", "repair") or source.count(pair["original"]) != 1:
        raise ValueError(f"invalid task or stale starting source for {task}")
    if mode == "repair":
        source = source.replace(pair["original"], pair["broken"])
    if rename:
        if not re.fullmatch(r"trial_[a-z]+", rename) or rename in source:
            raise ValueError("use a fresh trial_ name followed by lowercase letters")
        source = re.sub(r"\b" + pair["identifier"] + r"\b", rename, source)
    destination.mkdir()
    for path in pair.get("support", []):
        shutil.copyfile(ROOT / path, destination / path)
    (destination / "main.crk").write_text(source, encoding="utf-8")
    (destination / "prompt.txt").write_text(pair[mode] + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=[topic + "-" + mode for topic in PAIRS for mode in ("edit", "repair")])
    parser.add_argument("destination", type=Path)
    parser.add_argument("--rename")
    args = parser.parse_args()
    prepare(args.task, args.destination, args.rename)
