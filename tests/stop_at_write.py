"""Stops a native program at one of its writes, syncs and truncates; support/stop-at-write.c says how."""
import os
from pathlib import Path
import subprocess


def build_stopper(folder):
    """The library to load before that of C. Linux only."""
    made = folder / "stop.so"
    subprocess.run(["clang", "-O1", "-Wall", "-Werror", "-shared", "-fPIC", Path(__file__).with_name("support") / "stop-at-write.c", "-ldl", "-o", made],
                   check=True, capture_output=True, timeout=120)
    return made


def stopping(stopper, stop): return {**os.environ, "LD_PRELOAD": str(stopper), "STOP": stop}
