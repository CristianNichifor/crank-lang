"""Synthetic resident measurement checks: never execute benchmark timers."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config_resident as resident


class ResidentMeasurementTests(unittest.TestCase):
    def fixture(self, stack, dest):
        expected=dict.fromkeys(resident.FIELDS,0)
        verification={"source_state":{"dirty":"","head":"commit"},"tools":{"clang":"pin"},
                      "variants":{"baseline":{"artifacts":{"sha256":"old"}},
                                  "candidate":{"artifacts":{"sha256":"new"}}},
                      "timing_scope":"native evaluator only",
                      "workloads":{size:{"path":str(dest/(size+".cfg")),"expected":expected}
                                   for size in ("small","medium","large")}}
        (dest/"verification.json").write_text(json.dumps(verification))
        mocks={}
        mocks["host"]=stack.enter_context(patch.object(resident,"host_snapshot",side_effect=[{"load":"before"},{"load":"after"}]))
        for name,value in (("assert_verified",verification),("verify_library",{"oracle_cases":223}),
                           ("collect_rss",{"peak_rss_kib":42,"scope":"whole process"})):
            mocks[name]=stack.enter_context(patch.object(resident,name,return_value=value))
        for name in ("prepare_rss","check_rss_collector"):
            mocks[name]=stack.enter_context(patch.object(resident.controlled,name,return_value={"collector":"pinned"}))
        mocks["build"]=stack.enter_context(patch.object(resident,"build_variant",side_effect=AssertionError("rebuild")))
        mocks["prepare"]=stack.enter_context(patch.object(resident,"prepare_and_verify",side_effect=AssertionError("reprepare")))
        def runner(command, *, timed=False):
            self.assertTrue(timed)
            baseline=Path(command[0]).parent.name=="baseline"
            return [{**expected,"call":i,"warmup":i<int(command[3]),
                     "timed":i>=int(command[3]),"elapsed_ns":(10 if baseline else 8) if i>=int(command[3]) else 0,
                     "live":0} for i in range(int(command[3])+int(command[4]))]
        mocks["runner"]=stack.enter_context(patch.object(resident,"checked_runner",side_effect=runner))
        return mocks

    def test_paired_raw_summary_hashes_and_separate_rss(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            dest=Path(temporary)
            mocks=self.fixture(stack,dest)
            result=resident.measure(dest,rounds=3,calls=2,warmups=1,workloads=["small"],quiet_clearance=True)
            self.assertEqual(len(result["jobs"]),6)
            self.assertEqual(result["host_before"],{"load":"before"})
            self.assertEqual(result["host_after"],{"load":"after"})
            self.assertIn("not isolation proof",result["host_context_scope"])
            self.assertEqual(result["paired"]["small"]["difference_ns"],{"median":-2,"min":-2,"max":-2})
            self.assertEqual(result["paired"]["small"]["ratio"],{"median":.8,"min":.8,"max":.8})
            self.assertEqual(result["verification_sha256_before"],result["verification_sha256_after"])
            self.assertEqual(json.loads((dest/"raw.json").read_text()),result)
            self.assertIn("not live parser heap",(dest/"report.md").read_text())
            self.assertEqual(mocks["assert_verified"].call_count,2)
            self.assertEqual(mocks["verify_library"].call_count,4)
            self.assertEqual(mocks["collect_rss"].call_count,2)
            for call in mocks["collect_rss"].call_args_list:
                command=call.args[0]
                self.assertEqual(command[5],"0")
                self.assertTrue(command[1].endswith("large.cfg"))
            mocks["build"].assert_not_called()
            mocks["prepare"].assert_not_called()
            with self.assertRaises(ValueError): resident.measure(dest,quiet_clearance=True)

    def test_clearance_bounds_and_existing_output_rejected_before_runner(self):
        for kwargs in ({},{"quiet_clearance":True,"rounds":2},{"quiet_clearance":True,"rounds":31},
                       {"quiet_clearance":True,"seed":True},{"quiet_clearance":True,"seed":1.5},
                       {"quiet_clearance":True,"calls":0},{"quiet_clearance":True,"warmups":21}):
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as temporary:
                with patch.object(resident,"checked_runner") as runner:
                    with self.assertRaises(ValueError): resident.measure(temporary,**kwargs)
                    runner.assert_not_called()
        for filename in ("raw.json","report.md","measurement.started","measurement.partial.json"):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as temporary:
                (Path(temporary)/filename).write_text("existing")
                with patch.object(resident,"assert_verified") as check:
                    with self.assertRaises(ValueError): resident.measure(temporary,quiet_clearance=True)
                    check.assert_not_called()

    def test_dirty_or_drifted_verification_rejects_before_execution(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            dest=Path(temporary)
            mocks=self.fixture(stack,dest)
            mocks["assert_verified"].side_effect=AssertionError("resident source drift")
            with self.assertRaisesRegex(AssertionError,"source drift"):
                resident.measure(dest,quiet_clearance=True)
            mocks["runner"].assert_not_called()
            mocks["collect_rss"].assert_not_called()

    def test_post_drift_or_rss_failure_leaves_no_success_report(self):
        for failure in ("post", "rss", "digest"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                dest=Path(temporary)
                mocks=self.fixture(stack,dest)
                if failure=="post":
                    mocks["assert_verified"].side_effect=[mocks["assert_verified"].return_value,AssertionError("artifact drift")]
                elif failure=="rss":
                    mocks["collect_rss"].side_effect=RuntimeError("RSS unavailable")
                else:
                    def drift(_): (dest/"verification.json").write_text("changed")
                    mocks["check_rss_collector"].side_effect=[None, None]
                    mocks["assert_verified"].side_effect=lambda _: (drift(None) or mocks["assert_verified"].return_value) if mocks["assert_verified"].call_count==2 else mocks["assert_verified"].return_value
                with self.assertRaises((AssertionError,RuntimeError)):
                    resident.measure(dest,rounds=3,calls=1,workloads=["small"],quiet_clearance=True)
                self.assertEqual(json.loads((dest/"raw.json").read_text())["status"],"failed")
                self.assertEqual(len(json.loads((dest/"raw.json").read_text())["jobs"]),6)
                self.assertFalse((dest/"report.md").exists())
                self.assertTrue((dest/"measurement.started").exists())

    def test_invalid_times_fail_and_preserve_completed_jobs(self):
        for elapsed in (-1, 0, float("nan"), float("inf"), 1.5, True):
            with self.subTest(elapsed=elapsed), tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
                dest=Path(temporary)
                mocks=self.fixture(stack,dest)
                original=mocks["runner"].side_effect
                def invalid(command, *, timed=False):
                    records=original(command,timed=timed)
                    if mocks["runner"].call_count==2:
                        records[-1]["elapsed_ns"]=elapsed
                    return records
                mocks["runner"].side_effect=invalid
                with self.assertRaisesRegex(AssertionError,"positive integer"):
                    resident.measure(dest,rounds=3,calls=1,workloads=["small"],quiet_clearance=True)
                raw=json.loads((dest/"raw.json").read_text())
                self.assertEqual(raw["status"],"failed")
                self.assertEqual(len(raw["jobs"]),1)

    def test_marker_race_does_not_claim_or_write_other_attempt(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            dest=Path(temporary)
            mocks=self.fixture(stack,dest)
            # Compete after the existence check, using the verifier's resolved
            # path. A Windows temp directory can have a short-name alias.
            def race(directory):
                with (directory/"measurement.started").open("x") as output:
                    output.write("other attempt")
                return mocks["assert_verified"].return_value
            mocks["assert_verified"].side_effect=race
            with self.assertRaises(FileExistsError):
                resident.measure(dest,quiet_clearance=True)
            mocks["assert_verified"].assert_called_once()
            self.assertEqual((dest/"measurement.started").read_text(),"other attempt")
            for name in ("raw.json", "report.md", "measurement.partial.json"):
                self.assertFalse((dest/name).exists())
            mocks["runner"].assert_not_called()
            mocks["prepare_rss"].assert_not_called()

    def test_checkpoint_replace_failure_preserves_previous_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"measurement.partial.json"
            resident._checkpoint(path,{"jobs":["old"]})
            with patch.object(Path,"replace",side_effect=OSError("interrupted checkpoint")):
                with self.assertRaisesRegex(OSError,"interrupted checkpoint"):
                    resident._checkpoint(path,{"jobs":["old","new"]})
            self.assertEqual(json.loads(path.read_text()),{"jobs":["old"]})
            self.assertEqual(list(path.parent.iterdir()),[path])

    def test_exact_seeded_order_and_varying_same_round_pairs(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            dest=Path(temporary)
            mocks=self.fixture(stack,dest)
            jobs=resident.paired_jobs(3,123)
            expected_jobs=iter(jobs)
            original=mocks["runner"].side_effect
            def varying(command, *, timed=False):
                round_id,size,variant=next(expected_jobs)
                self.assertEqual(Path(command[0]).parent.name,variant)
                self.assertEqual(Path(command[1]).stem,size)
                records=original(command,timed=timed)
                value=100*(round_id+1)+(0 if variant=="baseline" else (round_id+1)**2)
                for record in records:
                    if record["timed"]: record["elapsed_ns"]=value
                return records
            mocks["runner"].side_effect=varying
            result=resident.measure(dest,rounds=3,seed=123,calls=2,quiet_clearance=True)
            self.assertEqual([(job["round"],job["workload"],job["variant"]) for job in result["jobs"]],jobs)
            for size in ("small","medium","large"):
                pairs=result["paired"][size]
                self.assertEqual([pair["difference_ns"] for pair in pairs["rounds"]],[1,4,9])
                self.assertEqual([pair["ratio"] for pair in pairs["rounds"]],[1.01,1.02,1.03])
                self.assertEqual(pairs["difference_ns"],{"median":4,"min":1,"max":9})
                self.assertEqual(pairs["ratio"],{"median":1.02,"min":1.01,"max":1.03})

    def test_cli_measure_requires_clearance_and_preserves_verify_dispatch(self):
        with patch.object(resident,"measure",side_effect=ValueError("quiet-machine clearance")) as measure:
            with self.assertRaises(SystemExit): resident.main(["measure","--output-dir","/unused"])
            self.assertFalse(measure.call_args.kwargs["quiet_clearance"])
        with patch.object(resident,"prepare_and_verify") as verify:
            resident.main(["verify","--output-dir","/unused","--baseline","24d0950"])
            self.assertEqual(verify.call_args.args[2],"24d0950")


if __name__=="__main__": unittest.main()
