import argparse,datetime,hashlib,json,os,pathlib,random,statistics,sys
ROOT=pathlib.Path('/home/cristianvn/Work/Dev/Repos/cnwebify/language-prototype');sys.path.insert(0,str(ROOT));os.chdir(ROOT)
import benchmark_config_resident as resident
import benchmark_optimizations as control

def digest(p):return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
def stats(v):return {'median':statistics.median(v),'min':min(v),'max':max(v)}
def main():
 p=argparse.ArgumentParser();p.add_argument('--none',type=pathlib.Path,required=True);p.add_argument('--full',type=pathlib.Path,required=True);p.add_argument('--output-dir',type=pathlib.Path,required=True);a=p.parse_args()
 assert next(x for x in pathlib.Path('/proc/self/status').read_text().splitlines() if x.startswith('TracerPid:')).split()[1]=='0'
 dirs={'none':a.none.resolve(),'full':a.full.resolve()};reports={m:resident.assert_verified(d) for m,d in dirs.items()}
 assert reports['none']['source_state']==reports['full']['source_state']
 assert reports['none']['wrapper']['sha256']==reports['full']['wrapper']['sha256']
 assert {k:{f:v for f,v in w.items() if f!='path'} for k,w in reports['none']['workloads'].items()}=={k:{f:v for f,v in w.items() if f!='path'} for k,w in reports['full']['workloads'].items()}
 assert reports['none']['snapshots']['baseline']['commit']==reports['full']['snapshots']['baseline']['commit']
 for mode,r in reports.items():assert r['lto']==mode
 out=a.output_dir.resolve();out.mkdir(parents=True,exist_ok=False)
 collector=control.prepare_rss(out)
 raw={'format':'unified.resident-pairs.v1','started_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'harness_sha256':digest(__file__),'verification':{m:{'path':str(d/'verification.json'),'sha256':digest(d/'verification.json'),'record':reports[m]} for m,d in dirs.items()},'rounds':5,'calls_per_job':5,'warmups_per_job':3,'seed':815293,'jobs':[],'load_start':os.getloadavg(),'scope':'C-clock evaluator only: resident input; parse+summary+fresh Arena+cleanup; checks/output/startup outside timer; same-round comparisons use median of five calls per job'}
 rng=random.Random(raw['seed'])
 for round_id in range(5):
  sizes=list(reports['none']['workloads']);rng.shuffle(sizes)
  for size in sizes:
   modes=['none','full'];rng.shuffle(modes)
   for mode in modes:
    variants=['baseline','candidate'];rng.shuffle(variants)
    for variant in variants:
     workload=reports[mode]['workloads'][size]
     cmd=resident.runner_command(dirs[mode]/variant,workload['path'],workload['expected'],calls=5,warmups=3,timed=True)
     records=resident.checked_runner(cmd,timed=True)
     times=[r['elapsed_ns']/1e6 for r in records if r['timed']]
     assert len(times)==5 and all(t>0 for t in times)
     raw['jobs'].append({'round':round_id,'input':size,'mode':mode,'variant':variant,'command':cmd,'records':records,'job_median_ms':statistics.median(times)})
  for d in dirs.values():resident.assert_verified(d)
 raw['rss']={}
 for mode,d in dirs.items():
  for variant in ('baseline','candidate'):
   w=reports[mode]['workloads']['large'];cmd=resident.runner_command(d/variant,w['path'],w['expected'],warmups=0,calls=1,timed=False)
   raw['rss'][mode+'/'+variant]=resident.collect_rss(cmd)
 control.check_rss_collector(collector);raw['rss_collector']=collector
 raw['summaries']={};raw['paired']=[]
 for size in reports['none']['workloads']:
  indexed={(j['round'],j['mode'],j['variant']):j['job_median_ms'] for j in raw['jobs'] if j['input']==size}
  for mode in dirs:
   for variant in ('baseline','candidate'):raw['summaries'][size+'/'+mode+'/'+variant]=stats([indexed[i,mode,variant] for i in range(5)])
  for base,candidate in [(('none','baseline'),('none','candidate')),(('full','baseline'),('full','candidate')),(('none','candidate'),('full','candidate'))]:
   x=[indexed[i,*base] for i in range(5)];y=[indexed[i,*candidate] for i in range(5)]
   raw['paired'].append({'input':size,'baseline':'/'.join(base),'candidate':'/'.join(candidate),'pairs':5,'delta_ms':stats([b-a for a,b in zip(x,y)]),'ratio':stats([b/a for a,b in zip(x,y)])})
 for mode,d in dirs.items():
  resident.assert_verified(d);assert digest(d/'verification.json')==raw['verification'][mode]['sha256']
 assert digest(__file__)==raw['harness_sha256']
 raw.update(post_hashes_verified=True,load_end=os.getloadavg(),finished_utc=datetime.datetime.now(datetime.timezone.utc).isoformat())
 (out/'raw.json').write_text(json.dumps(raw,indent=2)+'\n')
 lines=['# Resident-input paired results','','Each observation is the median of five checked evaluator calls after three checked warmups; five paired rounds. Native C CLOCK_MONOTONIC excludes input acquisition, process startup, report validation and printing. Fresh Arena creation, parsing, summary and cleanup are included.','', '| Input/mode/compiler | Median ms [min–max round medians] |','| --- | ---: |']
 fmt=lambda s:f"{s['median']:.4f} [{s['min']:.4f}–{s['max']:.4f}]"
 for key,s in raw['summaries'].items():lines.append(f'| {key} | {fmt(s)} |')
 lines+=['','| Input | Candidate / baseline | Paired time ratio [min–max] |','| --- | --- | ---: |']
 for row in raw['paired']:lines.append(f"| {row['input']} | {row['candidate']} / {row['baseline']} | {fmt(row['ratio'])} |")
 lines+=['','| Mode/compiler | Whole-process peak RSS KiB |','| --- | ---: |']
 for name,r in raw['rss'].items():lines.append(f"| {name} | {r['peak_rss_kib']} |")
 lines+=['','RSS is one separate first-call whole-process observation, not live parser heap. Ranges are observed bounds, not confidence intervals. Native compiler code is unchanged by the Direct-only optimization, so same-mode baseline/candidate is a control for noise and layout/tool effects. Full/none comparison changes native flags. No CLI-throughput or cross-language claim follows from these resident timings.','']
 (out/'report.md').write_text('\n'.join(lines));print(json.dumps(raw['paired'],indent=2))
if __name__=='__main__':main()
