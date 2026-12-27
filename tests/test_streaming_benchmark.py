"""Small independent checks for the streaming benchmark driver."""

from contextlib import closing
import gzip
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_streaming as bench


class StreamingBenchmarkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.cases = list(bench.fixtures(self.folder, gzip_blocks=1, rows=2))
        self.output = self.folder / "result"
        self.output.mkdir()

    def test_fixture_scales_and_binary_batch(self):
        gzip_compress, gzip_expand, batch = self.cases[:3]
        larger, _, larger_batch = self.cases[3:]
        self.assertEqual(larger.source.stat().st_size, gzip_compress.source.stat().st_size * 10)
        self.assertEqual(gzip.decompress(gzip_expand.source.read_bytes()), gzip_compress.source.read_bytes())
        self.assertEqual(larger_batch.source.stat().st_size, batch.source.stat().st_size * 10)
        data = batch.source.read_bytes()
        self.assertEqual(data.count(b"\n"), 2)
        self.assertIn(b"put\titems\tkey00000000\t\0\xff\t", data)

    def test_gzip_checks_early_end_different_bytes_and_extra_bytes(self):
        compress, expand = self.cases[:2]
        raw = compress.source.read_bytes()
        output = self.output / "output"
        output.write_bytes(gzip.compress(raw))
        bench.validate(compress, self.output)
        output.write_bytes(raw)
        bench.validate(expand, self.output)
        for changed in (raw[:-1], b"0" + raw[1:], raw + b"0"):
            with self.subTest(size=len(changed)):
                output.write_bytes(gzip.compress(changed))
                with self.assertRaises(ValueError):
                    bench.validate(compress, self.output)
                output.write_bytes(changed)
                with self.assertRaises(ValueError):
                    bench.validate(expand, self.output)
        output.write_bytes(gzip.compress(raw)[:-4])
        with self.assertRaises(EOFError):
            bench.validate(compress, self.output)

    def test_sqlite_query_checks_every_binary_row(self):
        batch = self.cases[2]
        with closing(sqlite3.connect(self.output / "output.db")) as db:
            db.execute("CREATE TABLE entries (name BLOB, key BLOB, value BLOB)")
            rows = list(bench.sqlite_rows(batch.rows))
            db.executemany("INSERT INTO entries VALUES (?, ?, ?)", rows)
            db.commit()
            bench.validate(batch, self.output)

            db.execute("INSERT INTO entries VALUES (?, ?, ?)", (b"items", b"zzz", b""))
            db.commit()
            with self.assertRaisesRegex(ValueError, "extra rows"):
                bench.validate(batch, self.output)

            db.execute("DELETE FROM entries WHERE key != ?", (rows[0][1],))
            db.commit()
            with self.assertRaisesRegex(ValueError, "row 2"):
                bench.validate(batch, self.output)

    def test_profile_build_uses_the_same_crank_project_options_as_release(self):
        tree = self.folder / "base"
        ordinary = self.folder / "ordinary"
        profile = self.folder / "profile"
        with patch.object(bench.subprocess, "run") as invoke:
            self.assertEqual(bench.build(tree, "sqlite_store", ordinary), ordinary / "program")
            self.assertEqual(
                bench.build(tree, "sqlite_store", profile, allocation=True),
                profile / "program",
            )
        first, second = invoke.call_args_list
        self.assertEqual(first.kwargs, second.kwargs)
        self.assertEqual(first.kwargs["cwd"], tree)
        ordinary_args, profile_args = first.args[0], second.args[0]
        self.assertEqual(ordinary_args[1], tree / "crank")
        self.assertIn("backend.NATIVE_ALLOC_PROFILE = True", profile_args[4])
        self.assertEqual(ordinary_args[2:-2], profile_args[5:-2])
        self.assertIn("--strict-unsafe", profile_args)
        self.assertIn("--release", profile_args)

    def test_native_allocation_profile_totals_and_bad_payloads(self):
        fields = "uni-alloc-profile 1 4 200 3 2 100 2 150 20".split()
        self.assertEqual(
            bench.allocation_totals(fields),
            {"allocations": 6, "bytes_allocated": 300, "frees": 5, "peak_live_bytes": 150, "live_bytes_at_exit": 20},
        )
        for bad in ([], fields[:-1], [*fields[:-1], "٢"], [*fields[:-1], "-1"]):
            with self.subTest(fields=bad), self.assertRaises(ValueError):
                bench.allocation_totals(bad)

    def test_timing_and_allocation_use_separate_invocations_with_the_same_limit(self):
        case = self.cases[0]

        def execute(command, *, cwd, stdin, env, **_):
            prefix = command.index("prlimit")
            self.assertEqual(command[prefix + 1], f"--as={bench.ADDRESS_LIMIT}:{bench.ADDRESS_LIMIT}")
            self.assertEqual(command[-5:], ["compress", "--level", "0", case.source, "output"])
            (cwd / "output").write_bytes(gzip.compress(case.raw.read_bytes()))
            if prefix:
                self.assertEqual(command[:prefix], ["/usr/bin/time", "-f", "%M", "-o", "rss"])
                self.assertNotIn("UNI_ALLOC_PROFILE_OUT", env)
                (cwd / "rss").write_text("1234\n")
            else:
                Path(env["UNI_ALLOC_PROFILE_OUT"]).write_text("uni-alloc-profile 1 4 200 3 2 100 2 150 20\n")
            return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

        with patch.object(bench.subprocess, "run", side_effect=execute), patch.object(
            bench, "perf_counter", side_effect=[10, 12, 12, 13]
        ):
            timed = bench.run_case(case, self.folder / "program", self.output)
            allocation = bench.run_case(case, self.folder / "program", self.output, allocation=True)
        self.assertEqual(timed, {"seconds": 2, "input_mib_per_second": 0.03125, "peak_rss_kib": 1234})
        self.assertEqual(allocation["peak_live_bytes"], 150)

    def test_paired_rounds_reverse_order_and_profile_after_timing(self):
        seen = []

        def build(tree, app, folder, *, allocation):
            return tree

        def run(case, arm, folder, *, allocation):
            seen.append((arm, allocation))
            if allocation:
                return {"allocations": 6, "bytes_allocated": 300, "peak_live_bytes": 150}
            return {"seconds": 2, "input_mib_per_second": 0.03125, "peak_rss_kib": 1234}

        trees = {arm: arm for arm in bench.ARMS}
        with patch.object(bench, "build", side_effect=build), patch.object(bench, "fixtures", return_value=self.cases[:1]), patch.object(
            bench, "run_case", side_effect=run
        ):
            result, = bench.run_pairs(trees, self.folder)
        self.assertEqual(seen, [
            ("base", False), ("candidate", False), ("candidate", False), ("base", False),
            ("base", True), ("candidate", True),
        ])
        self.assertEqual([round_["order"] for round_ in result["rounds"]], [list(bench.ARMS), list(reversed(bench.ARMS))])
        report = {"trees": {arm: {"revision": arm} for arm in bench.ARMS}, "results": [result]}
        self.assertIn("| gzip-compress | 1× | candidate | 0.03 (0.03–0.03) | 1234 | 6 | 300 | 150 |", bench.summary(report))


if __name__ == "__main__":
    unittest.main()
