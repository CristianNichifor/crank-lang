"""Call a native test in an isolated process. Also runs directly under python -I -S."""
import ctypes
import faulthandler
import json
import sys


def invoke(library, symbol, bitmap=None):
    module = ctypes.CDLL(library)
    # Only a build that can tell a stack overflow from another fault has it.
    watch = getattr(module, "crank_watch_stack", None)
    if watch is not None:
        watch.restype = None
        watch()
    if bitmap is not None:
        setter = module.crank_set_test_hits
        setter.argtypes, setter.restype = [ctypes.c_void_p], None
        setter(ctypes.addressof(ctypes.c_ubyte.from_buffer(bitmap)))
    test = getattr(module, symbol)
    test.restype = None
    # The bytes have a reader only under --memory-limit.
    readers = [getattr(module, name, None) for name in ("crank_live_allocations", "crank_live_bytes")]
    for read in readers:
        if read is not None: read.restype = ctypes.c_int64  # a count below zero wraps
    before = [read and read() for read in readers]
    guarded = getattr(module, "crank_run_guarded", None) if sys.platform == "win32" else None
    if guarded is not None:
        guarded.argtypes, guarded.restype = [ctypes.c_void_p], None
    try:
        if guarded is None: test()
        else: guarded(test)
    except OSError:
        # Windows ctypes converts a structured exception in the called function
        # into OSError. Keep its traceback off the end of the guest trap report.
        if sys.platform != "win32": raise
        return None
    return [read and read() - start for read, start in zip(readers, before)]


def main(library, symbol, receipt, coverage=None):
    faulthandler.disable()
    if sys.platform == "win32":
        # No Windows Error Reporting dialog for a fault on a guest worker.
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
    else:
        import resource
        hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
        # As child_process.no_core_dump, which python -I -S cannot import here.
        resource.setrlimit(resource.RLIMIT_CORE, (1 if sys.platform == "linux" and hard != 0 else 0, hard))
    if coverage is None:
        counts = invoke(library, symbol)
    else:
        import mmap
        with open(coverage, "r+b") as stream, mmap.mmap(stream.fileno(), 0) as bitmap:
            counts = invoke(library, symbol, bitmap)
    # A separate channel prevents guest output from masquerading as counts.
    with open(receipt, "w", encoding="ascii") as stream:
        json.dump(counts, stream)
    return 1 if counts is None else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
