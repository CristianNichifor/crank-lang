#!/usr/bin/env python3
"""Run the unit tests that every other CI job skips because it lacks their tool.

The unit jobs have no GDB and no Valgrind and do not build the ports of the
config parser. The job `kernel reproducible C (x64)` of correctness.yml installs
the tools and runs this script. A skipped test is a failure here: a missing
tool must not turn the job green.
"""
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
TESTS = (
    'test_debug_inspect.InspectTests.test_inspect_paused_frame',
    'test_debug_lines.DebugLineTests.test_a_debugger_stops_at_a_source_line',
    'test_debug_lines.DebugLineTests.test_source_names_step_and_inspect_caller',
    'test_debug_names.DebugNameTests.test_plain_gdb_shows_source_names',
    'test_debug_names.DebugNameTests.test_the_adapter_shows_values',
    'test_bench_changed.CompilerThroughputTests.test_fallback_counts_a_trivial_command_with_the_real_valgrind',
    'test_config_hashed.HashedConfigTests.test_ports_match_oracle_on_targeted_vectors',
)


def run(names):
    """Whether every named test ran and passed."""
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromNames(names))
    for test, reason in result.skipped:
        print(f'error: {test.id()} must run here, but was skipped: {reason}', file=sys.stderr)
    return result.wasSuccessful() and not result.skipped and result.testsRun == len(names)


if __name__ == '__main__':
    # Read when the test module is imported.
    os.environ['UNIFIED_PORT_TESTS'] = '1'
    sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
    sys.exit(0 if run(TESTS) else 1)
