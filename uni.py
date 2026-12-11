#!/usr/bin/env python3
"""Deprecated name of the Crank command line; use ./crank (crank.py) instead."""
import sys
from pathlib import Path

if __name__ == "__main__":
    print("warning: uni.py is deprecated; run ./crank instead", file=sys.stderr)
    if sys.argv[1:2] == ["build"]:
        import gc
        gc.disable()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import crank
    crank.run()
else:
    # import uni keeps working for existing callers and yields the crank module.
    import crank
    sys.modules[__name__] = crank
