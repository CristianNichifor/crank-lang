"""Call a sequence of scalar exports in one process, then release its DLL."""
import json
from pathlib import Path
import subprocess
import sys


def native_calls(directory, calls):
    # A loaded DLL locks the build directory on Windows. The same child
    # handles every call so tests still observe state held by the module.
    run = subprocess.run([sys.executable, '-I', '-S', __file__, directory],
                         input=json.dumps(calls), capture_output=True, text=True, timeout=60)
    if run.returncode:
        raise AssertionError(f"Native exports exited {run.returncode}: {run.stderr}")
    results = json.loads(run.stdout)
    if len(results) != len(calls):
        raise AssertionError(f"Expected {len(calls)} results, got {len(results)}")
    return results


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from crank_lang.backends.c.backend import native_call

    calls = json.load(sys.stdin)
    json.dump([native_call(sys.argv[1], name, args) for name, args in calls], sys.stdout)
