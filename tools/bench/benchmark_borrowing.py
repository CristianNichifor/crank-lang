"""Checked borrowed access versus explicit extra-copy work; raw call timings."""
import argparse
from datetime import datetime, timezone
import json
import math
import os
import platform
from pathlib import Path
import random
import shutil
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from crank_lang.backends.c.native_build import COFF, host_target
from crank_lang.semantics.allocator_effects import require_allocation_free_effects
from tools.bench import benchmark_config_arena as arena
from tools.bench import benchmark_optimizations as control

RUNNER='runner.exe' if host_target()==COFF else 'runner'
ROOT=Path(__file__).resolve().parents[2]
PROGRAM=Path('benchmarks/borrowing/main.crk')
ENGINES=('native','direct','clang')
FUNCTIONS=('control','benchmark','clone_benchmark')
MARKERS='BORROW_BEGIN\nBORROW_END\n'
sys.path.insert(0,str(ROOT/'tests'))
from tests.test_borrowing_workload import expected_digest


def host_snapshot(proc=Path('/proc'),cpu=Path('/sys/devices/system/cpu')):
    """Observe host conditions outside timing; unavailable fields stay explicit."""
    def observe(read):
        try:return {'value':read(),'unavailable':None}
        except (OSError,NotImplementedError,AttributeError) as error:
            return {'value':None,'unavailable':str(error) or type(error).__name__}
    def read(path):return observe(lambda:path.read_text().strip())
    def models():
        values=[]
        for line in (proc/'cpuinfo').read_text().splitlines():
            key,separator,value=line.partition(':')
            if separator and key.strip() in {'model name','Hardware'} and value.strip() not in values:
                values.append(value.strip())
        return values
    policies={}
    def policy_paths():return sorted((cpu/'cpufreq').glob('policy*'))
    discovered=observe(policy_paths)
    for path in discovered['value'] or []:
        policies[path.name]={field:read(path/field) for field in
            ('scaling_driver','scaling_governor','scaling_min_freq','scaling_max_freq',
             'scaling_cur_freq','cpuinfo_min_freq','cpuinfo_max_freq','affected_cpus')}
    return {'observed_utc':datetime.now(timezone.utc).isoformat(),
            'cpu_models':observe(models),'logical_cpu_count':observe(os.cpu_count),
            'allowed_cpus':observe(lambda:sorted(os.sched_getaffinity(0))),
            'load_average_1_5_15':observe(lambda:list(os.getloadavg())),
            'frequency_policies':policies,'policy_discovery_unavailable':discovered['unavailable'],
            'intel_pstate_no_turbo':read(cpu/'intel_pstate/no_turbo'),
            'cpufreq_boost':read(cpu/'cpufreq/boost')}


def nodes(value):
    """Visit every structured Node field, including future arms/metadata."""
    from crank_lang.frontend.frontend import Node
    pending=[value];seen=set()
    while pending:
        item=pending.pop()
        if isinstance(item,Node):
            if id(item) in seen:continue
            seen.add(id(item));yield item
            pending.extend(item.children);pending.extend(item.attrs.values())
        elif isinstance(item,dict):pending.extend(item.values())
        elif isinstance(item,(list,tuple)):pending.extend(item)


# Scalar key hashing lowers to these pure, allocation-free integer intrinsics.
READ_KERNEL_INTRINSICS=frozenset({'view','fail','load_little_endian','int.wrapping_add','int.wrapping_mul','int.wrapping_sub'})


def audit_read_kernel(ir,entry='read_phase'):
    pending=[entry];seen=set();intrinsics=set();effects={}
    while pending:
        name=pending.pop()
        if name in seen:continue
        if name not in ir.functions:raise ValueError('Missing read-kernel function '+name)
        seen.add(name);fn=ir.functions[name]
        effect=fn.attrs.get('allocator_effects')
        require_allocation_free_effects(effect,function=name)
        effects[name]=effect
        for node in nodes(fn):
            if node.kind!='call':continue
            callee,_=ir.call_parts(node)
            if callee in ir.functions:pending.append(callee)
            elif callee in READ_KERNEL_INTRINSICS:intrinsics.add(callee)
            else:raise ValueError('Unknown or forbidden read intrinsic: '+callee)
    if not {'view','fail'}<=intrinsics:raise ValueError('Read-kernel intrinsic set drift')
    return {'entry':entry,'functions':sorted(seen),'intrinsics':sorted(intrinsics),'effects':effects,
            'method':'closed transitive lowered-IR allocation proof; not a dynamic request counter'}


def build_commands(dest):
    source=dest/'source';uni=[sys.executable,str(source/'crank'),'build',str(source/PROGRAM)]
    return {'native':[*uni,'--target','native','--release','--native-artifact','shared','-o',str(dest/'native')],
            'direct':[*uni,'--target','wasm','--wasm-backend','direct','-o',str(dest/'direct')],
            'clang':[*uni,'--target','wasm','--release','-o',str(dest/'clang')]}


def build_runner(clang,source,dest):
    target=host_target()
    libs=target.link_options() if target==COFF else ['-ldl']
    return [clang,'-std=c11','-O2','-Wall','-Wextra','-Werror',
            str(source/'tools/bench/borrowing_native_runner.c'),*libs,'-o',str(dest/'native'/RUNNER)]


def inventory(dest):
    result={}
    for engine in ENGINES:
        directory=dest/engine;name='module.so' if engine=='native' else 'module.wasm'
        files=[name,'module.json']+([RUNNER] if engine=='native' else [])
        result[engine]={file:{'sha256':arena.sha((directory/file).read_bytes()),'bytes':(directory/file).stat().st_size}
                        for file in files}
        if engine!='native':result[engine]['memory_limits']=arena.memory_limits((directory/name).read_bytes())
    return result


def expected(function,iterations):
    return 8447 if function=='control' else expected_digest(iterations)


def runner_command(dest,engine,function,iterations,warmups,calls,timed,tools):
    manifest=json.loads((dest/engine/'module.json').read_text());spec=manifest[function]
    if spec['params']!=['usize'] or spec['return']!='u64':raise ValueError('Borrowing scalar ABI drift')
    prefix=([str(dest/'native'/RUNNER),str(dest/'native/module.so')] if engine=='native' else
            [tools['node'],*arena.NODE_FLAGS,str(dest/'source/tools/bench/borrowing_wasm_runner.mjs'),str(dest/engine/'module.wasm')])
    return [*prefix,spec['symbol'],str(iterations),str(warmups),str(calls),str(int(timed)),str(expected(function,iterations))]


def checked_output(engine,run,warmups,calls,timed,value):
    if run.returncode or run.stderr:
        raise RuntimeError(f'Borrowing runner failed ({run.returncode}): '+run.stderr.decode(errors='replace'))
    lines=run.stdout.decode().splitlines();metadata=None;records=[]
    if engine=='native':
        if len(lines)!=(warmups+calls)*3:raise AssertionError('Native marker/call count mismatch')
        for index in range(warmups+calls):
            begin,end,record=lines[index*3:index*3+3]
            if (begin,end)!=('BORROW_BEGIN','BORROW_END') or not record.startswith('BORROW_RECORD '):
                raise AssertionError('Native guest output drift')
            item=json.loads(record.removeprefix('BORROW_RECORD '));item['guest_stdout']=MARKERS
            records.append(item)
    else:
        if not lines or not lines[0].startswith('BORROW_META '):raise AssertionError('Wasm metadata missing')
        metadata=json.loads(lines.pop(0).removeprefix('BORROW_META '))
        if type(metadata['consumed_bytes'])is not int or metadata['consumed_bytes']!=0:
            raise AssertionError('Unexpected Wasm input')
        if not timed and any(metadata[key] is not None for key in ('compile_ms','instantiate_ms')):
            raise AssertionError('Verification consulted Wasm clocks')
        if timed and any(type(metadata[key]) not in (int,float) or not math.isfinite(metadata[key]) or metadata[key]<0
                         for key in ('compile_ms','instantiate_ms')):
            raise AssertionError('Invalid Wasm setup timing')
        for line in lines:
            if not line.startswith('BORROW_RECORD '):raise AssertionError('Unexpected host output')
            records.append(json.loads(line.removeprefix('BORROW_RECORD ')))
    if len(records)!=warmups+calls:raise AssertionError('Checked call count mismatch')
    for index,item in enumerate(records):
        measured=timed and index>=warmups
        if type(item['call'])is not int or type(item['warmup'])is not bool or type(item['timed'])is not bool:
            raise AssertionError('Borrowing call schema mismatch')
        if (item['call'],item['warmup'],item['timed'],item['value'],item['guest_stdout'])!=(index,index<warmups,measured,str(value),MARKERS):
            raise AssertionError('Borrowing call/oracle/output mismatch')
        if engine=='native':
            if type(item['call_ns'])is not int or item['call_ns']<0 or (not measured and item['call_ns']!=0):
                raise AssertionError('Native timing boundary mismatch')
        else:
            if type(item['consumed_bytes'])is not int or item['consumed_bytes']!=0 or (not measured and item['guest_ms'] is not None):
                raise AssertionError('Wasm timing/input mismatch')
            if measured and (type(item['guest_ms']) not in (int,float) or not math.isfinite(item['guest_ms']) or item['guest_ms']<0):
                raise AssertionError('Invalid Wasm call timing')
    return {'metadata':metadata,'records':records}


def execute(dest,engine,function,iterations,warmups,calls,timed,tools):
    command=runner_command(dest,engine,function,iterations,warmups,calls,timed,tools)
    start=time.perf_counter_ns() if timed else None
    run=arena.command(command,check=False)
    elapsed=(time.perf_counter_ns()-start)/1e6 if timed else None
    result=checked_output(engine,run,warmups,calls,timed,expected(function,iterations))
    return {'command':command,'process_ms':elapsed,'returncode':run.returncode,
            'stdout_sha256':arena.sha(run.stdout),'stderr_sha256':arena.sha(run.stderr),**result}


def jobs(samples,seed=arena.SEED):
    rng=random.Random(seed);result=[]
    for round_id in range(samples):
        groups=[(engine,mode) for engine in ENGINES for mode in ('first','fourth')];rng.shuffle(groups)
        for engine,mode in groups:
            functions=list(FUNCTIONS);rng.shuffle(functions)
            result.extend((round_id,engine,mode,function) for function in functions)
    return result


def assert_unchanged(dest,record):
    if control.state()!=record['source_state']:raise AssertionError('Borrowing source/dirty drift')
    if control.pins(dest/'source')!=record['snapshot_pins']:raise AssertionError('Borrowing snapshot drift')
    tools={name:item.get('invocation',item['path']) for name,item in record['tools'].items()}
    if control.tool_pins(tools)!=record['tools']:raise AssertionError('Borrowing tool drift')
    if inventory(dest)!=record['artifacts']:raise AssertionError('Borrowing artifact drift')


def prepare(dest,iterations):
    from tools.checks.conformance import checked
    if (dest/'source').exists():raise ValueError('Choose a fresh borrowing verification directory')
    before=control.state();tools={name:shutil.which(name) for name in ('clang','node','wasm-ld',host_target().system_linker)};tools['python']=sys.executable
    if not all(tools.values()):raise RuntimeError('Clang, native/Wasm linkers and Node are required')
    pinned_tools=control.tool_pins(tools)
    proof=audit_read_kernel(checked(ROOT/PROGRAM))
    source=dest/'source';source.mkdir(parents=True)
    for name in before['sources']:
        target=source/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(ROOT/name,target)
    commands=build_commands(dest)
    for command in commands.values():arena.command(command)
    native_command=build_runner(tools['clang'],source,dest)
    arena.command(native_command)
    record={'format':'unified.borrowing-benchmark.v1','phase':'verify','source_state':before,
            'snapshot_pins':control.pins(source),'tools':pinned_tools,'commands':commands,'native_runner_command':native_command,
            'iterations':iterations,'read_kernel_audit':proof,'artifacts':inventory(dest),
            'zero_allocation_evidence':'closed IR allocation effects plus unchanged live count and Arena remaining assertions; no dynamic request counter',
            'clone_extra_work':{'predicted_allocations':3*iterations+64*((iterations+15)//16),
                                'predicted_copied_bytes':20*iterations+512*((iterations+15)//16),
                                'scope':'explicit payload copies only, not total compiler/runtime copying'},
            'platform':platform.platform(),'machine':platform.machine(),'python':sys.version,'node_flags':arena.NODE_FLAGS,
            'stdin':{'supplied_bytes':0,'native_consumed_bytes':'not observed','wasm_consumed_bytes':0},
            'checks':[],'started_utc':datetime.now(timezone.utc).isoformat()}
    for engine in ENGINES:
        for function in FUNCTIONS:
            for count in dict.fromkeys((0,1,12,17,65,iterations)):
                result=execute(dest,engine,function,count,0,1,False,tools)
                record['checks'].append({'engine':engine,'function':function,'iterations':count,**result})
            result=execute(dest,engine,function,iterations,3,1,False,tools)
            record['checks'].append({'engine':engine,'function':function,'iterations':iterations,**result})
    assert_unchanged(dest,record);record['post_hashes_verified']=True
    (dest/'verification.json').write_text(json.dumps(record,indent=2)+'\n')
    return record,tools


def summaries(samples):
    result=[]
    for engine in ENGINES:
        for mode in ('first','fourth'):
            indexed={}
            for row in samples:
                if (row['engine'],row['mode'])!=(engine,mode):continue
                call=next(item for item in row['records'] if item['timed'])
                indexed[row['round'],row['function']]=call['call_ns']/1e6 if engine=='native' else call['guest_ms']
            for function in FUNCTIONS:
                values=[value for (round_id,name),value in indexed.items() if name==function]
                result.append({'engine':engine,'mode':mode,'function':function,'ms':arena.stats(values)})
    return result


def paired_copy_summaries(samples):
    result=[]
    for engine in ENGINES:
        for mode in ('first','fourth'):
            values=[]
            for row in samples:
                if (row['engine'],row['mode'])!=(engine,mode):continue
                call=next(item for item in row['records'] if item['timed'])
                ms=call['call_ns']/1e6 if engine=='native' else call['guest_ms']
                values.append({'round':row['round'],'variant':row['function'],'ms':ms})
            result.append({'engine':engine,'mode':mode,'comparison':'extra-copy / borrowed',
                           **control.paired_summary(values,'benchmark','clone_benchmark')})
    return result


def render(record):
    lines=['# Borrowed access and explicit copy workload','','Raw combined calls include construction, reads (except control), cleanup, checks and boundary marker costs. Native C-call, Wasm guest, and whole-process times are distinct. No pure-read subtraction or locking-overhead estimate.','',
           '| Engine | Call | Function | Median ms [min–max] |','| --- | --- | --- | ---: |']
    for row in record['summaries']:
        s=row['ms'];lines.append(f"| {row['engine']} | {row['mode']} | {row['function']} | {s['median']:.4f} [{s['min']:.4f}–{s['max']:.4f}] |")
    lines+=['','| Engine | Call | Paired extra-copy minus borrowed ms [min–max] | Paired time ratio [min–max] |',
            '| --- | --- | ---: | ---: |']
    for row in record['paired_copy_summaries']:
        delta=control.interval(row['delta_ms']);ratio=control.interval(row['ratio']) if row['ratio'] is not None else 'undefined (zero baseline)'
        lines.append(f"| {row['engine']} | {row['mode']} | {delta} | {ratio} |")
    lines+=['','| Wasm artifact | Initial pages (64 KiB) | Maximum pages |','| --- | ---: | ---: |']
    for engine in ('direct','clang'):
        limits=record['artifacts'][engine]['memory_limits']
        maximum=limits['maximum_pages'] if limits['maximum_pages'] is not None else 'not declared (growable)'
        lines.append(f"| {engine} | {limits['initial_pages']} | {maximum} |")
    lines+=['','| Engine/function | Whole-process peak RSS KiB |','| --- | ---: |']
    for name,value in record['rss_kib'].items():lines.append(f'| {name} | {value} |')
    lines+=['','Cloning deliberately adds heap allocation and byte copies before the same inspection. It is an extra-work comparison, not evidence that lexical borrow checks or locks cost runtime. Construction control is reported raw; its median is never subtracted.',
            'Native C-call timing excludes scalar-result validation and stdout flushing after invocation; whole-process time includes them. Wasm guest timing includes host marker callbacks. Marker/host overhead is not claimed equivalent across engines.',
            'Five seeded paired rounds by default, warm unmanaged caches; observed ranges are not confidence intervals. First/fourth labels refer to a fresh process/instance with zero/three checked warmups; populated collections are rebuilt once per invocation.',
            'Borrowed reads have a closed transitive IR nonallocation proof and source live-count/Arena-bump assertions; balanced default allocations are excluded by the IR proof, not by live count alone. RSS is one separate first-call whole-process observation of the native dlopen runner or Node host, not live heap.',
            'No universal speedup or cross-engine equivalence of host overhead is established. Exact calls, source/tool/artifact hashes and checks are in raw.json.','']
    if 'host_conditions' in record:
        lines+=['Host conditions immediately before/after timing (full CPU, affinity and readable frequency-policy observations in raw.json):']
        for boundary,snapshot in record['host_conditions'].items():
            lines.append(f"- {boundary}: {snapshot['observed_utc']}; CPU models {snapshot['cpu_models']['value']}; logical CPUs {snapshot['logical_cpu_count']['value']}; load averages {snapshot['load_average_1_5_15']['value']}.")
        lines+=['These boundary observations do not establish constant frequency, isolated CPUs or an idle host. Affinity is the allowed CPU set, not a pinning claim.','']
    return '\n'.join(lines)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=('verify','measure'));parser.add_argument('--output-dir',type=Path,required=True)
    parser.add_argument('--iterations',type=int,default=10000);parser.add_argument('--samples',type=int,default=5)
    args=parser.parse_args(argv);dest=args.output_dir.resolve()
    if not 10000<=args.iterations<2**64 or args.samples<3:parser.error('Require unsigned64 >=10000 read iterations and at least 3 paired rounds')
    if args.phase=='verify':
        record,_=prepare(dest,args.iterations);print('Borrowing verification passed without clocks');return
    if (dest/'raw.json').exists() or (dest/'report.md').exists():parser.error('Measurement output already exists')
    record=json.loads((dest/'verification.json').read_text())
    if record['source_state']['dirty'] or args.iterations!=record['iterations']:parser.error('Require matching clean committed verification')
    if not sys.platform.startswith('linux') or not hasattr(arena.os,'wait4'):parser.error('Mandatory RSS requires Linux wait4')
    assert_unchanged(dest,record)
    tools={name:item.get('invocation',item['path']) for name,item in record['tools'].items()}
    collector=control.prepare_rss(dest)
    record.update(phase='measure',samples=[],seed=arena.SEED,rounds=args.samples,rss_kib={},
                  measurement_started_utc=datetime.now(timezone.utc).isoformat())
    record['host_conditions']={'before_timing':host_snapshot()}
    for round_id,engine,mode,function in jobs(args.samples):
        result=execute(dest,engine,function,args.iterations,3 if mode=='fourth' else 0,1,True,tools)
        record['samples'].append({'round':round_id,'engine':engine,'mode':mode,'function':function,**result})
        if len(record['samples'])%18==0:assert_unchanged(dest,record)
    record['host_conditions']['after_timing']=host_snapshot()
    for engine in ENGINES:
        for function in FUNCTIONS:
            command=runner_command(dest,engine,function,args.iterations,0,1,False,tools)
            result=arena.run_with_peak_rss(command,cwd=ROOT,timeout=300)
            checked_output(engine,result,0,1,False,expected(function,args.iterations))
            if type(result.peak_rss_kib)is not int or result.peak_rss_kib<0:raise RuntimeError('Missing checked RSS')
            record['rss_kib'][engine+'/'+function]=result.peak_rss_kib
    control.check_rss_collector(collector);record['rss_method']={'method':arena.RSS_METHOD,'collector':collector,'observations_per_variant':1,'scope':'whole process, not live heap','separate_from_timing':True}
    assert_unchanged(dest,record);record['post_hashes_verified']=True;record['summaries']=summaries(record['samples'])
    record['paired_copy_summaries']=paired_copy_summaries(record['samples'])
    record['finished_utc']=datetime.now(timezone.utc).isoformat()
    (dest/'raw.json').write_text(json.dumps(record,indent=2)+'\n');(dest/'report.md').write_text(render(record))


if __name__=='__main__':main()
