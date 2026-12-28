"""One untimed, verified native run per resource sample.

An isolated native supervisor forks after exec so the Python driver's peak
does not become the child's RSS floor. Linux wait4 includes program startup,
runtime and exit. I/O blocks reflect filesystem activity (including captured
output) and can be zero on a cache hit. They do not measure payload bytes.
"""
import os

from crank_lang.tooling import benchmark_rss

METHOD = benchmark_rss.METHOD
FIELDS = ("peak_rss_kib", "user_cpu_us", "system_cpu_us", "voluntary_context_switches",
          "involuntary_context_switches", "minor_page_faults", "major_page_faults",
          "input_blocks", "output_blocks")


def measure(command, *, input_path, expected_stdout, cwd=None, timeout=120,
            expected_stderr=None, expected_status=0, env=None):
    """Use the driver's staged working directory and matched regular stdin file.

    The caller stages a fresh directory per run and checks any final files.
    As in benchmark_programs, stderr is compared only when the oracle supplies it.
    RuntimeError indicates unavailable supervision. A bad result fails the trial.
    """
    if input_path is None:
        raise ValueError("resource measurements require a staged input file")
    if env is None:
        env = {**os.environ, "GOMAXPROCS": "1"}
    run = benchmark_rss.run_with_peak_rss(command, input_path=input_path, cwd=cwd,
                                          env=env, timeout=timeout)
    if run.returncode != expected_status:
        raise ValueError(f"{command[0]}: expected status {expected_status}, got {run.returncode}")
    if run.stdout != expected_stdout:
        raise ValueError(f"{command[0]}: stdout differs from the oracle")
    if expected_stderr is not None and run.stderr != expected_stderr:
        raise ValueError(f"{command[0]}: stderr differs from the oracle")
    sample = {**run.usage, "peak_rss_kib": run.peak_rss_kib}
    if sample.keys() != set(FIELDS) or any(type(v) is not int or v < 0 for v in sample.values()):
        raise ValueError(f"{command[0]}: incomplete or invalid wait4 counters")
    return sample
