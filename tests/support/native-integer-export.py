"""One call in a fresh process, with integer types supplied by the compiler's ABI table."""
import ctypes
import faulthandler
import json
import sys


def main(library, symbol, signature, *arguments):
    faulthandler.disable()
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)
    else:
        import resource
        hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
        # As child_process.no_core_dump, which python -I -S cannot import here.
        resource.setrlimit(resource.RLIMIT_CORE, (1 if sys.platform == "linux" and hard != 0 else 0, hard))
    function = getattr(ctypes.CDLL(library), symbol)
    result, *parameters = json.loads(signature)
    function.restype = getattr(ctypes, result)
    function.argtypes = [getattr(ctypes, name) for name in parameters]
    try:
        value = function(*map(int, arguments))
    except OSError:
        # Windows ctypes converts a structured exception in the guest to
        # OSError. The caller also requires the runtime's final trap report.
        if sys.platform != "win32": raise
        return 86
    print(value)
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
