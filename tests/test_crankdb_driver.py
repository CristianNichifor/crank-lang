"""Small count and result checks for the CrankScope harness. No build or workload."""
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tools.bench import crankdb


class WideScanDriverTests(unittest.TestCase):
    def test_equal_verified_work_and_balanced_order(self):
        programs = {key: Path(key) for key in crankdb.LANGUAGES}
        accepted = []

        def observe(binary, data, answer):
            if answer is not None:
                self.assertEqual(answer, crankdb.expected(int(data)))
                accepted.append((binary.name, int(data)))
            return 25

        with patch.object(crankdb, "invoke", side_effect=observe):
            report = crankdb.compare(programs, 65537, 3)
        self.assertEqual(report["logical_bytes"], 65537 * 1500 * 8)
        self.assertEqual(report["verified_output"][:4], ["65537", "1500", "2", "257"])
        self.assertEqual([next(iter(row)) for row in report["rounds_ns"]], ["crank", "c", "rust"])
        self.assertEqual(report["median_ns"], dict.fromkeys(programs, 25))
        self.assertEqual(len([v for _, v in accepted if v == 65537]), 9)

    def test_wrong_work_and_crashes_fail(self):
        for status, output, answer in ((0, b"wrong", b"right"), (1, b"right", b"right"),
                                       (-11, b"", None), (0, b"", None), (1, b"partial", None)):
            with self.subTest(status=status, output=output), patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], status, output, b"")):
                with self.assertRaises(ValueError):
                    crankdb.invoke(Path("candidate"), b"1\n", answer)
