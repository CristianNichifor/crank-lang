"""Read a compiler tree from before or after the sources moved into packages.

A/B tools build old base trees with today's scripts. Until the move every
moved file lay in the repository root under its present name.
"""
from pathlib import Path
import re


def in_tree(tree, path):
    """tree/path, or the file of that name in the root of an old tree."""
    found = Path(tree) / path
    return found if found.exists() else Path(tree) / Path(path).name


def for_tree(source, tree):
    """Helper source whose imports resolve in tree."""
    if (Path(tree) / 'tools' / 'bench').is_dir():
        return source
    source = re.sub(r'\bfrom tools\.(?:bench|profiling) import ', 'import ', source)
    return re.sub(r'\bfrom crank_lang(?:\.\w+)*\.(\w+) import ', r'from \1 import ', source)
