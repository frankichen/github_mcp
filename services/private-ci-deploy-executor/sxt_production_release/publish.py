#!/usr/bin/env python3
"""Upload a checked immutable artifact once. Production staging is NOT activation."""
import argparse,concurrent.futures,hashlib,json,os,pathlib,re,shlex,subprocess,tarfile,tempfile,time,uuid,sys
import stage as st
os.umask(0o077)
CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
SSH=['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=10','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=6','root@zs-de-3']
REPO='/home/xiaowu/work/sxt-ai-code'
CN_SSH=['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8','-o','UserKnownHostsFile='+str(BASE.parent/'cn-connectivity'/'known_hosts'),'root@zs-cn-1.tailcd5d68.ts.net']
NODES=['zs-cn-1']+[f'zs-{r}-{i}' for r in ('de','us') for i in range(1,4)]
QA_FILES=['deploy/compose/docker-compose.bluegreen.override.yml','deploy/nginx/lenshub-gateway-bluegreen.conf','scripts/compress_release_binaries.sh']
def cn_preflight(release=None):
 # This is a node-local preflight only. Staging remains possible while CN dependencies are unavailable.
 try:
  r=subprocess.run(CN_SSH+['/usr/bin/python3 -'],input=(CODE/'cn-resource-preflight.py').read_bytes(),capture_output=True,check=True,timeout=35)
  report=json.loads(r.stdout)
  if report.get('node')!='zs-cn-1' or report.get('environment')!='production' or report.get('scope')!='staging_only' or report.get('activation_enabled') is not False:raise ValueError('invalid CN preflight identity')
 except (OSError,ValueError,subprocess.SubprocessError):
  report={'node':'zs-cn-1','environment':'production','scope':'staging_only','activation_enabled':False,'status':'BLOCKED_CN_PREFLIGHT_UNAVAILABLE'}
 report['checked_at']=st.now()
 report['middleware_mode']='aliyun_managed_direct'
 report['provision_local_middleware']=False
 report['profile']='cn-managed-resource-profile.json'
 if release is not None:report['release']={k:release[k] for k in ('release_id','git_sha','sha256')}
 dest=BASE/'b12-release-resources'/('cn-preflight-'+release['release_id']+'.json' if release else 'cn-preflight-latest.json')
 st.write_json(dest,report)
 print(json.dumps(report),flush=True)
 return report

RECEIPT_CHECK = r"""
import importlib.util,json,pathlib,sys
wanted=json.loads(sys.argv[1]);node=sys.argv[2];root=pathlib.Path('/opt/lenshub-production')
spec=importlib.util.spec_from_file_location('deployed_stage','/usr/local/lib/lenshub-production-release/stage.py');st=importlib.util.module_from_spec(spec);spec.loader.exec_module(st)
st.descriptor(wanted)
cfg=json.loads(pathlib.Path('/etc/lenshub-production-release/node.json').read_text())
if cfg['node']!=node or cfg['environment']!='production':raise ValueError('node identity mismatch')
p=root/'state'/wanted['mode']/(wanted['release_id']+'.json')
if not p.is_file():print(json.dumps({'node':node,'status':'PENDING'}));sys.exit(0)
r=json.loads(p.read_text());dest=root/('qa' if wanted['mode']=='qa' else 'releases')/wanted['release_id']
if r.get('node')!=node or r.get('descriptor')!=wanted or r.get('state')!='staged_only':raise ValueError('receipt mismatch')
n=st.verify_tree(dest,wanted)
if n!=r.get('files_verified'):raise ValueError('file count mismatch')
out={'node':node,'status':'PASS','files_verified':n,'descriptor':wanted,'state':'staged_only'}
if wanted['mode']=='release':
 out['checksums_sha256']=st.sha(dest/'checksums.sha256')
 out['manifest_sha256']=st.sha(dest/'release-manifest.json')
print(json.dumps(out))
"""

def receipt_for(node,d):
 ssh=CN_SSH if node=='zs-cn-1' else SSH[:-1]+['root@'+node]
 try:
  cmd='python3 -c '+shlex.quote(RECEIPT_CHECK)+' '+shlex.quote(json.dumps(d))+' '+shlex.quote(node)
  r=subprocess.run(ssh+[cmd],capture_output=True,check=True,timeout=45)
  x=json.loads(r.stdout)
  if x.get('node')!=node or x.get('status') not in ('PASS','PENDING'):raise ValueError('invalid receipt result')
  if x['status']=='PASS' and (x.get('descriptor')!=d or x.get('state')!='staged_only' or type(x.get('files_verified'))!=int or x['files_verified']<1):raise ValueError('invalid receipt identity')
  if x['status']=='PASS' and d['mode']=='release' and (not st.HEX.fullmatch(x.get('checksums_sha256','')) or not st.HEX.fullmatch(x.get('manifest_sha256',''))):raise ValueError('invalid release digest identity')
  return x
 except (OSError,ValueError,subprocess.SubprocessError):
  return {'node':node,'status':'CHECK_FAILED'}

def wait_staged(d,timeout=150):
 st.descriptor(d)
 deadline=time.monotonic()+timeout; results={}
 with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
  while True:
   todo=[n for n in NODES if results.get(n,{}).get('status')!='PASS']
   for x in pool.map(lambda n:receipt_for(n,d),todo):results[x['node']]=x
   if all(results[n]['status']=='PASS' for n in NODES) or time.monotonic()>=deadline:break
   time.sleep(3)
 ready=all(results[n]['status']=='PASS' for n in NODES)
 report={'descriptor':d,'nodes':[results[n] for n in NODES],'staging_complete':ready,'activation_enabled':False,'checked_at':st.now(),'cn_middleware_mode':'aliyun_managed_direct'}
 st.write_json(BASE/'b12-release-resources'/('seven-node-'+d['release_id']+'.json'),report)
 print(json.dumps(report),flush=True)
 if not ready:raise SystemExit(2)
 return report

def pack(root,mode,rid,git,tmp):
 p=tmp/'release.tar.gz';files=[x for x in root.rglob('*') if x.is_file()];assert files
 with tarfile.open(p,'w:gz',compresslevel=3) as t:
  for f in sorted(files):
   assert not f.is_symlink();name=f.relative_to(root).as_posix();st.permitted(name,mode)
   if any(x.lower().endswith('.credentials') for x in pathlib.PurePosixPath(name).parts):raise ValueError('private resource file forbidden in release archive')
   t.add(f,arcname=name,recursive=False)
 d=st.descriptor({'environment':'production','mode':mode,'release_id':rid,'git_sha':git,'sha256':st.sha(p),'size':p.stat().st_size});st.verify_tree(root,d)
 return p,d
def publish(p,d):
 name=d['sha256']+'.tar.gz';remote='/opt/lenshub-production/incoming/'+name;part=remote+'.'+uuid.uuid4().hex+'.part'
 # One archive upload. The source server independently verifies all files before advertising it.
 cmd='set -eu; umask 077; cat > '+part+'; mv -f '+part+' '+remote
 with p.open('rb') as f:subprocess.run(SSH+[cmd],stdin=f,check=True,timeout=600)
 subprocess.run(SSH+['/usr/bin/python3 /usr/local/lib/lenshub-production-release/stage.py publish'],input=json.dumps(d).encode(),check=True,timeout=120)
 print(json.dumps(d),flush=True);st.write_json(BASE/'last-stage.json',d)
def main():
 p=argparse.ArgumentParser(description=__doc__);g=p.add_mutually_exclusive_group(required=True);g.add_argument('--qa',action='store_true');g.add_argument('--release-dir',type=pathlib.Path);g.add_argument('--check-cn-resources',action='store_true');g.add_argument('--verify-staged',action='store_true');g.add_argument('--public-assets',action='store_true');g.add_argument('--verify-public-assets',action='store_true');p.add_argument('--expected-sha');a=p.parse_args();git=a.expected_sha
 if a.public_assets or a.verify_public_assets:
  subprocess.run([sys.executable,str(BASE/'b17-public-assets/distribute.py')]+(['--verify-only'] if a.verify_public_assets else []),check=True);return
 if a.check_cn_resources:
  report=cn_preflight();raise SystemExit(0 if report.get('status')=='NETWORK_READY_AUTH_AND_RELEASE_GATES_PENDING' else 2)
 if a.verify_staged:
  wait_staged(st.descriptor(json.loads((BASE/'last-stage.json').read_text())));return
 if not git or not st.SHA.fullmatch(git):p.error('full SHA required')
 with tempfile.TemporaryDirectory(prefix='pack-',dir=BASE) as td:
  tmp=pathlib.Path(td)
  if a.qa:
   root=tmp/'source-tree';root.mkdir();rid='qa-'+uuid.uuid4().hex
   for name in QA_FILES:
    f=root/'source'/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes(subprocess.check_output(['git','-C',REPO,'show',git+':'+name],timeout=10))
   st.write_json(root/'qa-manifest.json',{'purpose':'distribution-only','git_sha':git,'release_id':rid})
   (root/'checksums.sha256').write_text(''.join(st.sha(f)+'  '+f.relative_to(root).as_posix()+'\n' for f in sorted(root.rglob('*')) if f.is_file() and f.name!='checksums.sha256'))
   mode='qa'
  else:
   root=a.release_dir.resolve();m=json.loads((root/'release-manifest.json').read_text());rid=m['release_id'];mode='release';assert m['git_sha']==git,'manifest SHA mismatch'
  archive,d=pack(root,mode,rid,git,tmp)
  if mode=='release':cn_preflight(d)
  publish(archive,d)
  wait_staged(d)
  if mode=='release':
   subprocess.run([sys.executable,str(CODE/'prepare_release_runtime.py'),'--release-id',rid,'--expected-sha',git],check=True,timeout=240)
if __name__=='__main__':main()
