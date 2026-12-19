"""Borrowing benchmark proof/protocol guards; no timing samples are executed."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import benchmark_borrowing as b
from crank_lang.frontend.frontend import Node,Token


def ir_fixture():
    token=Token('id','test',0,4,1,1)
    def call(name):return Node('call',token,children=[Node('name',token,name)])
    effect={'checked':True,'allocates_from':[],'constructs':[]}
    helper=Node('fn',token,'helper',children=[call('view'),call('fail')],attrs={'allocator_effects':copy.deepcopy(effect)})
    nested=Node('if',token,attrs={'body':[],'else':[],'arms':[Node('arm',token,children=[call('helper')])]})
    entry=Node('fn',token,'read_phase',children=[nested],attrs={'allocator_effects':copy.deepcopy(effect)})
    return SimpleNamespace(functions={'read_phase':entry,'helper':helper},call_parts=lambda node:(node.children[0].value,node.children[1:])),call


class BorrowingHarnessTests(unittest.TestCase):
    def test_host_snapshot_reads_policy_and_handles_unavailable_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);proc=root/'proc';cpu=root/'cpu'
            proc.mkdir();policy=cpu/'cpufreq/policy0';policy.mkdir(parents=True)
            (proc/'cpuinfo').write_text('model name : Example CPU\nmodel name : Example CPU\n')
            (policy/'scaling_governor').write_text('powersave\n')
            (policy/'scaling_cur_freq').write_text('1234000\n')
            (cpu/'cpufreq/boost').write_text('1\n')
            with patch.object(b.os,'cpu_count',return_value=8), \
                 patch.object(b.os,'sched_getaffinity',create=True,return_value={3,1}), \
                 patch.object(b.os,'getloadavg',create=True,return_value=(0.1,0.2,0.3)):
                result=b.host_snapshot(proc,cpu)
            self.assertEqual(result['cpu_models']['value'],['Example CPU'])
            self.assertEqual(result['logical_cpu_count']['value'],8)
            self.assertEqual(result['allowed_cpus']['value'],[1,3])
            self.assertEqual(result['load_average_1_5_15']['value'],[0.1,0.2,0.3])
            self.assertEqual(result['frequency_policies']['policy0']['scaling_cur_freq']['value'],'1234000')
            self.assertEqual(result['frequency_policies']['policy0']['scaling_governor']['value'],'powersave')
            self.assertEqual(result['cpufreq_boost']['value'],'1')
            self.assertIsNone(result['intel_pstate_no_turbo']['value'])
            self.assertTrue(result['intel_pstate_no_turbo']['unavailable'])
            with patch.object(b.os,'sched_getaffinity',create=True,side_effect=OSError('denied')), \
                 patch.object(b.os,'getloadavg',create=True,side_effect=OSError('unsupported')):
                unavailable=b.host_snapshot(root/'absent',root/'absent')
            with patch.object(b,'os',SimpleNamespace(cpu_count=lambda:8)):
                missing=b.host_snapshot(root/'absent',root/'absent')
            self.assertIsNone(missing['allowed_cpus']['value'])
            self.assertIn('sched_getaffinity',missing['allowed_cpus']['unavailable'])
            self.assertIsNone(unavailable['cpu_models']['value'])
            self.assertEqual(unavailable['frequency_policies'],{})
            self.assertEqual(unavailable['allowed_cpus']['unavailable'],'denied')
            self.assertEqual(unavailable['load_average_1_5_15']['unavailable'],'unsupported')

    def test_effect_proof_traverses_arms_and_rejects_allocation_unknown_and_unchecked(self):
        ir,call=ir_fixture();proof=b.audit_read_kernel(ir)
        self.assertEqual(proof['functions'],['helper','read_phase'])
        self.assertEqual(proof['intrinsics'],['fail','view'])
        for mutation in ('allocator','unchecked','unknown-call','unknown-summary'):
            ir,call=ir_fixture();helper=ir.functions['helper']
            if mutation=='allocator':helper.attrs['allocator_effects']['constructs']=['buffer']
            elif mutation=='unchecked':helper.attrs['allocator_effects']['checked']=False
            elif mutation=='unknown-call':helper.children.append(call('future_builtin'))
            else:helper.attrs['allocator_effects']['future_effect']=[]
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):b.audit_read_kernel(ir)

    def test_native_partial_output_error_sentinel_and_stderr_reject(self):
        def good():return {'call':0,'warmup':False,'timed':False,'value':'17','call_ns':0}
        record='BORROW_RECORD '+json.dumps(good())
        stdout=('BORROW_BEGIN\nBORROW_END\n'+record+'\n').encode()
        self.assertEqual(len(b.checked_output('native',subprocess.CompletedProcess([],0,stdout,b''),0,1,False,17)['records']),1)
        bad=(stdout.replace(b'BORROW_END\n',b''),stdout.replace(b'BORROW_END',b'WRONG'),
             stdout.replace(b'"17"',b'"0"'),stdout+b'unexpected\n')
        for value in bad:
            with self.assertRaises(AssertionError):b.checked_output('native',subprocess.CompletedProcess([],0,value,b''),0,1,False,17)
        for status,stderr in ((1,b''),(0,b'error')):
            with self.assertRaises(RuntimeError):b.checked_output('native',subprocess.CompletedProcess([],status,stdout,stderr),0,1,False,17)

    def test_wasm_clocks_and_markers_are_checked_fail_closed(self):
        meta={'compile_ms':0.1,'instantiate_ms':0.2,'consumed_bytes':0}
        item={'call':0,'warmup':False,'timed':True,'value':'17','guest_ms':0.3,'guest_stdout':b.MARKERS,'consumed_bytes':0}
        def run(m,x):return subprocess.CompletedProcess([],0,('BORROW_META '+json.dumps(m)+'\nBORROW_RECORD '+json.dumps(x)+'\n').encode(),b'')
        b.checked_output('direct',run(meta,item),0,1,True,17)
        for invalid in (-1,True,float('nan'),float('inf'),'bad'):
            with self.subTest(invalid=invalid), self.assertRaises(AssertionError):
                b.checked_output('direct',run(meta,{**item,'guest_ms':invalid}),0,1,True,17)
            with self.assertRaises(AssertionError):b.checked_output('direct',run({**meta,'compile_ms':invalid},item),0,1,True,17)
        for field,value in (('guest_stdout','BORROW_BEGIN\n'),('consumed_bytes',1)):
            with self.assertRaises(AssertionError):b.checked_output('direct',run(meta,{**item,field:value}),0,1,True,17)
        for field,value in (('call',False),('warmup',0),('timed',1),('consumed_bytes',False)):
            with self.subTest(field=field), self.assertRaises(AssertionError):
                b.checked_output('direct',run(meta,{**item,field:value}),0,1,True,17)
        with self.assertRaises(AssertionError):b.checked_output('direct',run({**meta,'consumed_bytes':False},item),0,1,True,17)
        untimed={**item,'timed':False,'guest_ms':None}
        b.checked_output('direct',run({**meta,'compile_ms':None,'instantiate_ms':None},untimed),0,1,False,17)
        with self.assertRaises(AssertionError):b.checked_output('direct',run(meta,untimed),0,1,False,17)

    def test_seeded_groups_pair_functions_and_keep_metrics_separate(self):
        jobs=b.jobs(5);self.assertEqual(jobs,b.jobs(5));self.assertEqual(len(jobs),90)
        for i in range(0,len(jobs),3):
            group=jobs[i:i+3];self.assertEqual(len({row[:3] for row in group}),1)
            self.assertEqual({row[3] for row in group},set(b.FUNCTIONS))

    def test_paired_copy_statistics_use_same_round_and_native_nanoseconds(self):
        samples=[]
        for engine in b.ENGINES:
            for mode in ('first','fourth'):
                for round_id,(borrowed,cloned) in enumerate(zip((1,100,10),(2,110,30))):
                    for function,ms in (('control',0.5),('benchmark',borrowed),('clone_benchmark',cloned)):
                        call={'timed':True,'call_ns':int(ms*1000000),'guest_ms':ms}
                        samples.append({'engine':engine,'mode':mode,'round':round_id,'function':function,'records':[call]})
        summaries=b.paired_copy_summaries(samples)
        self.assertEqual(len(summaries),6)
        for row in summaries:
            self.assertEqual(row['pairs'],3)
            self.assertEqual(row['delta_ms'],{'median':10,'min':1,'max':20})
            self.assertEqual(row['ratio'],{'median':2,'min':1.1,'max':3})

    def test_source_and_artifact_drift_reject(self):
        record={'source_state':{'head':'old'},'snapshot_pins':{},'tools':{},'artifacts':{}}
        with patch.object(b.control,'state',return_value={'head':'new'}):
            with self.assertRaises(AssertionError):b.assert_unchanged(Path('/unused'),record)
        with patch.object(b.control,'state',return_value=record['source_state']), \
             patch.object(b.control,'pins',return_value={}),patch.object(b.control,'tool_pins',return_value={}), \
             patch.object(b,'inventory',return_value={'changed':1}):
            with self.assertRaises(AssertionError):b.assert_unchanged(Path('/unused'),record)

    @unittest.skipUnless(shutil.which('clang') and shutil.which('node') and shutil.which('wasm-ld'), 'Clang/Node required')
    def test_real_native_and_wasm_no_clock_scalar_runners(self):
        from tools.checks.conformance import checked
        from crank_lang.backends.c.backend import build
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        ir=checked(b.PROGRAM);b.audit_read_kernel(ir)
        with tempfile.TemporaryDirectory() as temporary:
            dest=Path(temporary);source=dest/'source';source.mkdir()
            for name in ('tools/bench/borrowing_wasm_runner.mjs','runtime/js/wasm-runtime.mjs'):
                (source/name).parent.mkdir(parents=True);shutil.copy2(b.ROOT/name,source/name)
            build(ir,dest/'native',target='native',optimize=True,native_artifact='shared')
            build(ir,dest/'clang',target='wasm',optimize=True)
            build_direct(ir,dest/'direct')
            subprocess.run([shutil.which('clang'),'-std=c11','-O2','-Wall','-Wextra','-Werror',str(b.ROOT/'tools/bench/borrowing_native_runner.c'),'-ldl','-o',str(dest/'native/runner')],check=True,capture_output=True,timeout=30)
            for engine in b.ENGINES:
                for function in b.FUNCTIONS:
                    with patch.object(b.time,'perf_counter_ns',side_effect=AssertionError('verification clock')):
                        result=b.execute(dest,engine,function,1,1,1,False,{'node':shutil.which('node')})
                    self.assertIsNone(result['process_ms']);self.assertEqual(len(result['records']),2)


if __name__=='__main__':unittest.main()
