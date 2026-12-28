"""Linux per-child peak RSS via an isolated wait4 supervisor.

The measurement is the kernel's whole-child ru_maxrss in KiB. It includes the
process runtime (Node/Go/Python as applicable), not just guest/parser storage.
A tiny native supervisor forks after its own exec, avoiding the Python
driver/supervisor resident-memory high-water floor. The native launcher itself
still supplies a small pre-exec baseline; valid zero kernel readings are retained.
"""
import json
import os
import sys


METHOD = "linux-wait4-native-fork-supervisor"


def _supervise(config_path):
    import subprocess
    with open(config_path, encoding="utf-8") as source:
        config = json.load(source)
    timeout = "-1" if config["timeout"] is None else str(config["timeout"])
    command = [config["collector"], config["stdin"], config["stdout"], config["stderr"],
               config["result"], timeout, *config["args"]]
    result = subprocess.run(command, env=config["env"])
    return result.returncode


# Keep the child supervisor small: it does not import the driver-facing helpers.
if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--supervise":
    raise SystemExit(_supervise(sys.argv[2]))


from dataclasses import dataclass, field
from pathlib import Path
import subprocess
import tempfile
import hashlib
import shutil


_COLLECTOR = None
_COLLECTOR_DIRECTORY = None


def prepare_collector():
    """Compile/cache the pinned tiny native collector before benchmark timers."""
    global _COLLECTOR, _COLLECTOR_DIRECTORY
    if not sys.platform.startswith("linux"):
        raise RuntimeError("peak RSS measurement requires Linux wait4")
    if _COLLECTOR is not None:
        return dict(_COLLECTOR)
    compiler = shutil.which("clang")
    if compiler is None:
        raise RuntimeError("peak RSS collector requires clang")
    compiler = str(Path(compiler).resolve())
    source = Path(__file__).with_suffix(".c").resolve()
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    version = subprocess.run([compiler, "--version"], capture_output=True, check=True).stdout.decode().strip()
    key = hashlib.sha256((source_hash + compiler + version).encode()).hexdigest()[:16]
    _COLLECTOR_DIRECTORY = tempfile.TemporaryDirectory(prefix=f"benchmark-rss-{key}-")
    binary = Path(_COLLECTOR_DIRECTORY.name) / "collector"
    command = [compiler, "-std=c11", "-O2", "-Wall", "-Wextra", str(source), "-o", str(binary)]
    subprocess.run(command, capture_output=True, check=True)
    _COLLECTOR = {"method": METHOD, "source": str(source), "source_sha256": source_hash,
                  "binary": str(binary), "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                  "compiler": compiler, "compiler_version": version, "compiler_command": command}
    return dict(_COLLECTOR)


@dataclass(frozen=True)
class RssResult:
    args: list[str]
    returncode: int
    stdout: bytes
    stderr: bytes
    peak_rss_kib: int
    method: str = METHOD
    usage: dict[str, int] = field(default_factory=dict, hash=False)

    def check_returncode(self):
        if self.returncode:
            raise subprocess.CalledProcessError(self.returncode, self.args, self.stdout, self.stderr)


def run_with_peak_rss(args, *, input=None, input_path=None, cwd=None, env=None, timeout=None):
    """Run one target and return its exact wait4 status, bytes and peak RSS.

    Pass either input bytes or an existing stdin file, opened anew on each run.
    Linux with fork/wait4 and pidfd support is required. Output streams use
    temporary files, so arbitrarily large target output cannot fill a pipe.
    Timeout kills the target process group and raises subprocess.TimeoutExpired
    with captured stdout/stderr. No aggregate RUSAGE_CHILDREN counter is read.
    """
    if not sys.platform.startswith("linux"):
        raise RuntimeError("peak RSS measurement requires Linux wait4")
    collector = prepare_collector()
    command = [os.fsdecode(os.fspath(argument)) for argument in args]
    if not command:
        raise ValueError("args must not be empty")
    if input_path is not None and input is not None:
        raise ValueError("specify only one of input and input_path")
    if input is None:
        input = b""
    if not isinstance(input, bytes):
        raise TypeError("input must be bytes")
    if timeout is not None and timeout < 0:
        raise ValueError("timeout must be nonnegative")
    with tempfile.TemporaryDirectory(prefix="benchmark-rss-") as temporary:
        directory = Path(temporary)
        stdin, stdout, stderr, result = [directory / name for name in ("stdin", "stdout", "stderr", "result.json")]
        if input_path is None:
            stdin.write_bytes(input)
        else:
            stdin = Path(input_path).resolve(strict=True)
            if not stdin.is_file():
                raise ValueError("stdin must be a regular file")
        config = {"args": command, "env": env, "timeout": timeout, "collector": collector["binary"],
                  "stdin": str(stdin), "stdout": str(stdout), "stderr": str(stderr), "result": str(result)}
        configuration = directory / "config.json"
        configuration.write_text(json.dumps(config), encoding="utf-8")
        supervisor = subprocess.run([sys.executable, "-I", "-S", str(Path(__file__).resolve()),
                                     "--supervise", str(configuration)], cwd=cwd,
                                    capture_output=True)
        if supervisor.returncode:
            raise RuntimeError(f"RSS supervisor failed: {supervisor.stderr.decode(errors='replace')}")
        metadata = json.loads(result.read_text(encoding="utf-8"))
        output, errors = stdout.read_bytes(), stderr.read_bytes()
        if "launch_error" in metadata:
            raise OSError(metadata["launch_error"], os.strerror(metadata["launch_error"]), command[0])
        if metadata["timed_out"]:
            raise subprocess.TimeoutExpired(command, timeout, output=output, stderr=errors)
        return RssResult(command, metadata["returncode"], output, errors, metadata["peak_rss_kib"],
                         usage=metadata["usage"])
