"""Exercise the native resource protocol without building or running a port."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling import benchmark_rss as rss
from tools.bench import competitor_resources as resources


USAGE = {"user_cpu_us": 11, "system_cpu_us": 12, "voluntary_context_switches": 13,
         "involuntary_context_switches": 14, "minor_page_faults": 15, "major_page_faults": 0,
         "input_blocks": 0, "output_blocks": 16}


class CompetitorResources(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.input = self.root / "shared input"
        self.input.write_bytes(b"fixture\x00")
        self.command = ["port", "argument"]
        self.output = b"x" * 1000 + b"\x00"
        self.errors = b"message\n"
        self.metadata = {"peak_rss_kib": 0, "usage": dict(USAGE), "timed_out": False, "returncode": 2}
        self.configs = []
        self.enterContext(patch.object(rss.sys, "platform", "linux"))
        self.enterContext(patch.object(rss, "prepare_collector", return_value={"binary": "collector"}))
        self.launch = self.enterContext(patch.object(rss.subprocess, "run", side_effect=self.supervise))

    def supervise(self, command, *, cwd, capture_output):
        self.assertEqual(command[-2], "--supervise")
        config = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        self.configs.append(config)
        self.assertEqual(config["args"], self.command)
        self.assertEqual(Path(config["stdin"]), self.input)
        self.assertEqual(Path(config["stdin"]).read_bytes(), b"fixture\x00")
        self.assertEqual(config["env"]["GOMAXPROCS"], "1")
        self.assertEqual(config["timeout"], 12)
        self.assertEqual(cwd, self.root)
        Path(config["stdout"]).write_bytes(self.output)
        Path(config["stderr"]).write_bytes(self.errors)
        Path(config["result"]).write_text(json.dumps(self.metadata), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    def sample(self):
        return resources.measure(self.command, input_path=self.input, expected_stdout=b"x" * 1000 + b"\x00",
                                 expected_stderr=b"message\n", expected_status=2, cwd=self.root, timeout=12)

    def test_isolated_samples_keep_zero_and_fresh_counters(self):
        self.assertEqual(self.sample(), {"peak_rss_kib": 0, **USAGE})
        self.metadata.update(peak_rss_kib=42, usage={**USAGE, "user_cpu_us": 3})
        self.assertEqual(self.sample(), {"peak_rss_kib": 42, **USAGE, "user_cpu_us": 3})
        first, second = self.configs
        for key in ("stdout", "stderr", "result"):
            self.assertNotEqual(first[key], second[key])
            self.assertFalse(Path(first[key]).exists())
        self.assertEqual(self.input.read_bytes(), b"fixture\x00")

    def test_verify_complete_streams_and_status(self):
        self.output = self.output[:-1] + b"!"
        with self.assertRaisesRegex(ValueError, "stdout"):
            self.sample()
        self.output = self.output[:-1] + b"\x00"
        self.errors += b"\x00"
        with self.assertRaisesRegex(ValueError, "stderr"):
            self.sample()
        self.errors = b"message\n"
        self.metadata["returncode"] = -9
        with self.assertRaisesRegex(ValueError, "status"):
            self.sample()

    def test_invalid_or_missing_counters_fail(self):
        for invalid in (-1, False, None):
            self.metadata["usage"]["major_page_faults"] = invalid
            with self.assertRaisesRegex(ValueError, "wait4"):
                self.sample()
        del self.metadata["usage"]["major_page_faults"]
        with self.assertRaisesRegex(ValueError, "wait4"):
            self.sample()

    def test_timeout_and_unsupported_host_do_not_return_samples(self):
        self.metadata["timed_out"] = True
        with self.assertRaises(subprocess.TimeoutExpired):
            self.sample()
        with patch.object(rss.sys, "platform", "darwin"), self.assertRaisesRegex(RuntimeError, "Linux"):
            self.sample()
        self.launch.assert_called_once()

    def test_inputs_cannot_conflict_or_use_directories(self):
        with self.assertRaises(ValueError):
            rss.run_with_peak_rss(self.command, input=b"", input_path=self.input)
        with self.assertRaises(ValueError):
            rss.run_with_peak_rss(self.command, input_path=self.root)
        self.launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
