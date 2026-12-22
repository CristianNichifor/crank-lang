"""Find the entry used when a Crank command omits its source path."""
from pathlib import Path

from crank_lang.frontend.modules import nearest_config


def project_entry(directory):
    """Select the nearest project's main file without crossing a manifest boundary."""
    # nearest_config starts in the source file's parent and checks spelling
    # and file type at every level, including the invocation directory.
    config = nearest_config(Path(directory) / "main.crk")
    if config is None:
        raise ValueError(f"No crank.toml at or above {directory}. Pass a source file explicitly.")
    entry = config.parent / "main.crk"
    if entry.is_symlink() or not entry.is_file():
        raise ValueError(f"Expected a regular file at {entry} for {config}. Pass a source file explicitly.")
    return entry
