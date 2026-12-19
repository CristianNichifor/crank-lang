"""core:process for the interpreter: what runtime/c/c_process_runtime.h does, statuses included."""
import os
import subprocess
import tempfile

NOT_FOUND, PERMISSION_DENIED, FAILED = -4, -5, -1


def run(words, handles):
    """Run the program of words (each argument ended by a zero byte) to its end.

    Its stdout and stderr go to unlinked temporary files, whose handles, at their
    start, are written to handles as two little-endian i32. The result is the exit
    status, 128 and the signal for one that a signal ended, or a negative status."""
    if len(handles) < 8 or not words or words[-1] != 0: return FAILED
    argv = words[:-1].split(b"\0")
    if not argv[0]: return NOT_FOUND
    captured = []
    try:
        # Match the native capture directory even when tempfile has cached
        # an earlier choice or would silently fall back to another directory.
        folder = os.environ.get("TMPDIR") or "/tmp"
        with tempfile.TemporaryFile(dir=folder) as out, tempfile.TemporaryFile(dir=folder) as err:
            try: done = subprocess.run(argv, stdout=out, stderr=err, check=False)
            except (FileNotFoundError, NotADirectoryError): return NOT_FOUND
            except PermissionError: return PERMISSION_DENIED
            for stream in (out, err):
                stream.seek(0)
                # If all three standard streams were closed, the temporary
                # files can occupy 0 and 1, leaving 2 as the next free slot.
                if os.name == "posix" and stream.fileno() <= 2:
                    import fcntl
                    captured.append(fcntl.fcntl(stream.fileno(), fcntl.F_DUPFD_CLOEXEC, 3))
                else:
                    captured.append(os.dup(stream.fileno()))
        for at, handle in zip((0, 4), captured):
            for index, byte in enumerate(handle.to_bytes(4, "little", signed=True)):
                handles[at + index] = byte
        # Ownership transfers only once both descriptors are ready.
        captured.clear()
        status = done.returncode
        return 128 - status if status < 0 else status
    except (OSError, ValueError):
        return FAILED
    finally:
        for handle in captured:
            try: os.close(handle)
            except OSError: pass
