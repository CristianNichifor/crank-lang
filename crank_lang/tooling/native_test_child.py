"""Call a native test in an isolated process. Also runs directly under python -I -S."""
import ctypes
import faulthandler
import json
import sys


def invoke(library, symbol):
    module = ctypes.CDLL(library)
    # Only a build that can tell a stack overflow from another fault has it.
    watch = getattr(module, "crank_watch_stack", None)
    if watch is not None:
        watch.restype = None
        watch()
    test = getattr(module, symbol)
    test.restype = None
    # The bytes have a reader only under --memory-limit.
    readers = [getattr(module, name, None) for name in ("crank_live_allocations", "crank_live_bytes")]
    for read in readers:
        if read is not None: read.restype = ctypes.c_int64  # a count below zero wraps
    before = [read and read() for read in readers]
    try:
        test()
    except OSError:
        # Windows ctypes converts a structured exception in the called function
        # into OSError. Keep its traceback off the end of the guest trap report.
        if sys.platform != "win32": raise
        return None
    return [read and read() - start for read, start in zip(readers, before)]


def main(library, symbol, receipt):
    faulthandler.disable()
    if sys.platform == "win32":
        # No Windows Error Reporting dialog for a fault on a guest worker.
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
    else:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))
    counts = invoke(library, symbol)
    # A separate channel prevents guest output from masquerading as counts.
    with open(receipt, "w", encoding="ascii") as stream:
        json.dump(counts, stream)
    return 1 if counts is None else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
