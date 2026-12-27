"""Check the evidence driver without building or timing anything."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import output_adapter as adapter


class OutputAdapterTests(unittest.TestCase):
    def test_only_the_write_operation_changes(self):
        sources = adapter.sources()
        direct = sources["direct"].splitlines()
        specialized = sources["specialized"].splitlines()
        changed, = [(a, b) for a, b in zip(direct, specialized, strict=True) if a != b]
        self.assertIn("io_sink.Sink.write(mut target, source)", changed[0])
        self.assertIn("io_sink.write_all(mut target, source)", changed[1])

    def test_instruction_sites_are_only_indirect_calls_in_text(self):
        with patch.object(adapter.subprocess, "check_output", side_effect=[
            ".text 2352 8192\n.data 16 22345\n",
            "  101a: call *%rax\n  10bb: callq *0x40(%rbp)\n  10cf: call 1040 <other>\n  10da: jmp *%rax\n",
        ]) as commands:
            self.assertEqual(adapter.code_metrics("program"), {"text_bytes": 2352, "indirect_call_sites": 2})
            self.assertIn(".text", commands.call_args.args[0])

    def test_incomplete_or_incorrect_samples_fail(self):
        with patch.object(adapter.subprocess, "run") as run:
            run.return_value.stderr = ""
            for out in ("", "0 1", f"{adapter.CHECKSUM} 0", f"{adapter.CHECKSUM} 1 1"):
                with self.subTest(out=out), self.assertRaises(ValueError):
                    run.return_value.stdout = out
                    adapter.sample("program")
            run.return_value.stdout = f"{adapter.CHECKSUM} 27"
            self.assertEqual(adapter.sample("program"), 27)

    def test_order_and_profile_runs_are_separate(self):
        samples = []

        def sample(program, *, profile=None):
            samples.append((program, profile is not None))
            if profile:
                profile.write_text("uni-alloc-profile 1 0 0 0 0 0 0 0 0\n")
            return 100 if program == "direct" else 125

        with tempfile.TemporaryDirectory() as work, patch.object(adapter, "code_metrics", side_effect=lambda _: {}), \
                patch.object(adapter, "build", side_effect=lambda source, folder, **kw: source.parent.name), \
                patch.object(adapter, "sample", side_effect=sample):
            result = adapter.measure(Path(work))
        self.assertEqual(samples[:2], [("direct", False), ("specialized", False)])
        self.assertEqual(samples[2:-2], [("direct", False), ("specialized", False),
                                         ("specialized", False), ("direct", False)] * 4)
        self.assertEqual(samples[-2:], [("direct", True), ("specialized", True)])
        self.assertEqual(result["elapsed_ratio"]["median"], 1.25)
        self.assertEqual(len(result["pairs"]), 8)
        self.assertEqual(result["arms"]["direct"]["allocation_profile"]["allocations"], 0)
