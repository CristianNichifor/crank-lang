import datetime,hashlib,json,os,pathlib,random,sys
ROOT=pathlib.Path('/home/cristianvn/Work/Dev/Repos/cnwebify/language-prototype');os.chdir(ROOT);sys.path.insert(0,str(ROOT))
import benchmark_optimizations as b
D=pathlib.Path('/tmp/warm-cli-9978d44');out=pathlib.Path('/tmp/warm-fourth-confirmation-9978d44');out.mkdir(exist_ok=False)
r=json.loads((D/'raw.json').read_text());tools=b.discover_tools()
def check():b.assert_unchanged(D,r['source_state'],r['snapshots'],r['artifacts'],tools,r['tools'],r['oracle_fingerprint'])
assert next(x for x in pathlib.Path('/proc/self/status').read_text().splitlines() if x.startswith('TracerPid:')).split()[1]=='0'
check();raw={'format':'unified.warmed-confirmation.v1','reason':'Follow-up to observed medium fourth-call regression; retain both initial five rounds and this nine-round confirmation','seed':638735,'rounds':9,'source_run':str(D/'raw.json'),'source_run_sha256':b.arena.sha((D/'raw.json').read_bytes()),'harness_sha256':b.arena.sha(pathlib.Path(__file__).read_bytes()),'samples':[],'started_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'load_start':os.getloadavg()}
rng=random.Random(raw['seed'])
for i in range(9):
 sizes=['medium','large'];rng.shuffle(sizes)
 for size in sizes:
  variants=['direct-baseline','direct-candidate'];rng.shuffle(variants)
  for variant in variants:
   wire,expected=b.arena.workloads()[size];parent,engine=b.layout(D,variant)
   metrics=b.arena.execute(parent,engine,tools,wire,expected,3)
   raw['samples'].append({'round':i,'input':size,'mode':'fourth','variant':variant,'metrics':metrics})
check();raw['summaries']={size:b.paired_summary([x for x in raw['samples'] if x['input']==size],'direct-baseline','direct-candidate','guest_ms') for size in ['medium','large']};raw.update(post_hashes_verified=True,load_end=os.getloadavg(),finished_utc=datetime.datetime.now(datetime.timezone.utc).isoformat())
assert b.arena.sha((D/'raw.json').read_bytes())==raw['source_run_sha256'];assert b.arena.sha(pathlib.Path(__file__).read_bytes())==raw['harness_sha256']
(out/'raw.json').write_text(json.dumps(raw,indent=2)+'\n');print(json.dumps(raw['summaries'],indent=2))
