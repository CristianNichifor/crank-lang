import hashlib,json,os,pathlib,shutil,statistics,subprocess,time,sys
root=pathlib.Path('/home/cristianvn/Work/Dev/Repos/cnwebify/language-prototype');os.chdir(root);sys.path.insert(0,str(root))
dest=pathlib.Path('/tmp/native-incremental-3ddf8b8-quiet');dest.mkdir()
assert subprocess.check_output(['git','status','--porcelain'])==b''
assert next(x.split(':')[1].strip() for x in pathlib.Path('/proc/self/status').read_text().splitlines() if x.startswith('TracerPid:'))=='0'
prior=json.loads(pathlib.Path('/tmp/config-arena-3ddf8b8-quiet/raw.json').read_text())
def sha(p):return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
assert all(sha(root/p)==h for p,h in prior['sources'].items())
cmd=prior['commands']['unified-native'].copy();old=cmd.index('-o') if '-o' in cmd else cmd.index('--output');cmd[old+1]=str(dest/'build')
import benchmark_config_arena as bench
wire,expected=bench.workloads()['large']
report={'format':'unified.native-cache-pairs.v1','git_commit':prior['git_commit'],'git_status':'','sources':prior['sources'],'command':cmd,'tools':prior['tools'],'rounds':5,'order':'empty-object-cache then warm-object-cache each round','scope':'complete native build invocation including frontend, compilation/cache validation and link; OS caches unmanaged','samples':[],'started_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),'load_start':os.getloadavg(),'harness_sha256':sha(__file__)}
artifact_hash=None
for i in range(5):
 shutil.rmtree(dest/'build/.native-cache',ignore_errors=True)
 for mode in ('empty-object-cache','warm-object-cache'):
  start=time.perf_counter_ns();p=subprocess.run(cmd,capture_output=True,timeout=300);elapsed=(time.perf_counter_ns()-start)/1e6
  if p.returncode:raise RuntimeError(p.stderr.decode())
  receipt=json.loads((dest/'build/.native-cache/build.json').read_text());units=receipt['units'];hits=sum(x['reused'] for x in units);misses=len(units)-hits
  assert (hits,misses)==((0,len(units)) if mode=='empty-object-cache' else (len(units),0))
  exe=dest/'build/program';digest=sha(exe)
  if artifact_hash is None:artifact_hash=digest
  assert digest==artifact_hash
  checked=subprocess.run([exe],input=wire,capture_output=True,timeout=30)
  assert (checked.returncode,checked.stdout)==expected and checked.stderr==b''
  report['samples'].append({'round':i,'mode':mode,'ms':elapsed,'hits':hits,'misses':misses,'artifact_sha256':digest,'receipt_sha256':sha(dest/'build/.native-cache/build.json')})
 print('pair',i+1,'checked',flush=True)
report['post_hashes_verified']=all(sha(root/p)==h for p,h in report['sources'].items());assert report['post_hashes_verified']
assert subprocess.check_output(['git','status','--porcelain'])==b''
report['load_end']=os.getloadavg();report['finished_utc']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime());report['artifact_sha256']=artifact_hash
report['paired_reduction_percent']=[100*(1-report['samples'][2*i+1]['ms']/report['samples'][2*i]['ms']) for i in range(5)]
(dest/'raw.json').write_text(json.dumps(report,indent=2)+'\n')
for mode in ('empty-object-cache','warm-object-cache'):
 vals=[x['ms'] for x in report['samples'] if x['mode']==mode];print(mode,statistics.median(vals),min(vals),max(vals))
print('paired reduction median',statistics.median(report['paired_reduction_percent']))
