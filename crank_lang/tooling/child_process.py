"""Child process setup shared by the compiler and test drivers."""
import sys


def no_core_dump():
    """Save no core dumps of this process and its children: tests trap on purpose."""
    try: import resource
    except ImportError: return  # not a Unix system
    hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
    # Linux pipes a core to a collector such as apport even under a limit of 0,
    # and a trap then waits for a copy of all memory. A limit of 1 stops both.
    soft = 1 if sys.platform == "linux" and hard != 0 else 0
    resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))
