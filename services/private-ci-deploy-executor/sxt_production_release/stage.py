#!/usr/bin/env python3
"""Production artifact staging only. Never executes an artifact, runs SQL, or changes a live route."""
import argparse, contextlib, datetime, fcntl, hashlib, json, os, pathlib, re, shutil, stat, sys, tarfile, tempfile, time, urllib.error, urllib.request
os.umask(0o077)
ROOT=pathlib.Path('/opt/lenshub-production')
CACHE=pathlib.Path('/srv/lenshub-production-artifacts')
NODE=pathlib.Path('/etc/lenshub-production-release/node.json')
MAX_ARCHIVE=1024**3
MAX_UNPACKED=3*1024**3
MIN_FREE=20*1024**3
HEX=re.compile(r'[0-9a-f]{64}\Z')
SHA=re.compile(r'[0-9a-f]{40}\Z')
RELEASE=re.compile(r'[0-9]{8}-[0-9]{6}-[0-9a-f]{12}\Z')
QA=re.compile(r'qa-[0-9a-f]{32}\Z')
TOP={'bin','db','i18n','scripts','deploy','frontend','release-manifest.json','notification-dnd-capability.sha256','checksums.sha256'}
REQUIRED={'release-manifest.json','notification-dnd-capability.sha256','bin/lenshub-api','bin/lenshub-worker','bin/lenshub-scheduler','bin/lenshub-regional-migration-preflight','bin/lenshub-share-invite-source-cutover','bin/goose','deploy/compose/docker-compose.bluegreen.override.yml','deploy/nginx/lenshub-gateway-bluegreen.conf'}
OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def sha(p):
 h=hashlib.sha256()
 with p.open('rb') as f:
  for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
 return h.hexdigest()
def atomic(path,data,mode=0o600):
 path.parent.mkdir(parents=True,exist_ok=True)
 fd,tmp=tempfile.mkstemp(prefix='.pending-',dir=path.parent)
 try:
  with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
  os.chmod(tmp,mode);os.replace(tmp,path)
 finally:
  if os.path.exists(tmp):os.unlink(tmp)
def write_json(path,d,mode=0o600):atomic(path,(json.dumps(d,sort_keys=True,indent=2)+'\n').encode(),mode)
def checked_path(s):
 p=pathlib.PurePosixPath(s)
 if not s or s.startswith('/') or '\\' in s or any(x in ('.','..','') for x in s.split('/')) or str(p)!=s:raise ValueError('unsafe package path')
 return p
def permitted(s,mode):
 p=checked_path(s)
 if any(x.lower().endswith('.credentials') for x in p.parts):raise ValueError('private resource file forbidden in artifact')
 if mode=='release':
  if p.parts[0] not in TOP or (s!='db/migrations/.gitkeep' and any(x.startswith('.') or x.endswith(('.env','.pem','.key','.p12','.pfx')) for x in p.parts)):raise ValueError('unexpected or sensitive package path')
 elif p.parts[0] not in {'qa-manifest.json','checksums.sha256','source'}:raise ValueError('QA package path not allowed')
 return p
def descriptor(d):
 if set(d)!={'environment','mode','release_id','git_sha','sha256','size'} or d['environment']!='production':raise ValueError('invalid stage descriptor')
 mode=d['mode'];rid=d['release_id'];git=d['git_sha'];digest=d['sha256'];n=d['size']
 if mode not in ('qa','release') or not isinstance(rid,str) or not (QA if mode=='qa' else RELEASE).fullmatch(rid):raise ValueError('invalid release identity')
 if not isinstance(git,str) or not SHA.fullmatch(git) or (mode=='release' and not rid.endswith(git[:12])):raise ValueError('invalid commit identity')
 if not isinstance(digest,str) or not HEX.fullmatch(digest) or type(n)!=int or not 0<n<=MAX_ARCHIVE:raise ValueError('invalid archive identity')
 return d
def check_space(path,n):
 if shutil.disk_usage(path).free<MIN_FREE+n:raise RuntimeError('insufficient staging disk reserve')
def package_check(p,d):
 if p.is_symlink() or not p.is_file() or p.stat().st_size!=d['size'] or sha(p)!=d['sha256']:raise ValueError('archive checksum or size mismatch')
def verify_tree(root,d):
 mode=d['mode'];files={}
 for p in root.rglob('*'):
  if p.is_symlink() or (not p.is_file() and not p.is_dir()):raise ValueError('nonregular artifact entry')
  if p.is_file():
   rel=p.relative_to(root).as_posix();permitted(rel,mode);files[rel]=p
   if rel=='db/migrations/.gitkeep' and p.stat().st_size!=0:raise ValueError('nonempty migration placeholder')
 c=files.get('checksums.sha256');assert c and c.stat().st_size<=16*1024**2,'missing checksum manifest'
 expected={}
 for line in c.read_text().splitlines():
  m=re.fullmatch(r'([0-9a-f]{64}) [ *](.+)',line)
  if not m:raise ValueError('malformed checksum manifest')
  s=m.group(2);permitted(s,mode)
  if s in expected or s=='checksums.sha256':raise ValueError('duplicate checksum entry')
  expected[s]=m.group(1)
 if set(expected)!=set(files)-{'checksums.sha256'}:raise ValueError('artifact checksum coverage mismatch')
 for name,digest in expected.items():
  if sha(files[name])!=digest:raise ValueError('artifact file checksum mismatch')
 if mode=='release':
  if not REQUIRED<=files.keys():raise ValueError('missing required SXT release files')
  m=json.loads(files['release-manifest.json'].read_text())
  if m.get('project')!='frankichen/sxt' or m.get('environment')!='public_test' or m.get('git_branch')!='main' or m.get('git_sha')!=d['git_sha'] or m.get('release_id')!=d['release_id'] or m.get('dirty_worktree') is not False or m.get('frontend_included') is not True:raise ValueError('release manifest identity mismatch')
  if not any(k.startswith('db/migrations/') and k.endswith('.sql') for k in files) or not any(k.startswith('frontend/html/') for k in files):raise ValueError('missing migrations or frontend')
  for k in REQUIRED:
   if k.startswith('bin/') and not files[k].stat().st_mode&0o111:raise ValueError('binary is not executable')
  lines=files['notification-dnd-capability.sha256'].read_text().splitlines()
  if len(lines)!=3 or lines[0]!='NOTIFICATION-PREF-DND-20261010-R3-P1':raise ValueError('required notification release capability missing')
  for name,line in zip(('bin/lenshub-api','bin/lenshub-worker'),lines[1:]):
   if line!=expected[name]+'  '+name:raise ValueError('notification capability checksum mismatch')
 else:
  m=json.loads(files['qa-manifest.json'].read_text())
  if m!={'purpose':'distribution-only','git_sha':d['git_sha'],'release_id':d['release_id']} or not any(k.startswith('source/') for k in files):raise ValueError('QA provenance mismatch')
 return len(files)
def unpack(p,d,dest):
 package_check(p,d);check_space(dest.parent,MAX_UNPACKED);total=0;names=set()
 with tarfile.open(p,'r:gz') as t:
  for m in t:
   rel=permitted(m.name,d['mode']);name=str(rel)
   if name in names or not m.isfile() or m.size<0 or m.size>MAX_UNPACKED or len(names)>=100000:raise ValueError('invalid archive entry')
   names.add(name);total+=m.size
   if total>MAX_UNPACKED:raise ValueError('archive exceeds unpacked budget')
   out=dest.joinpath(*rel.parts);out.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
   with t.extractfile(m) as src,out.open('xb') as f:shutil.copyfileobj(src,f,1024*1024)
   os.chmod(out,0o555 if m.mode&0o111 else 0o444)
 n=verify_tree(dest,d)
 for p in [dest,*[x for x in dest.rglob("*") if x.is_dir()]]:os.chmod(p,0o755)
 return n
def cachepath(d):return CACHE/d['mode']/'packages'/(d['sha256']+'.tar.gz')
def get_url(url,limit):
 with OPENER.open(url,timeout=8) as f:
  b=f.read(limit+1)
 if len(b)>limit:raise ValueError('descriptor too large')
 return b
def remote_descriptor(url,mode):
 try:d=descriptor(json.loads(get_url(url+'/'+mode+'/candidate.json',8192)))
 except urllib.error.HTTPError as e:
  if e.code==404:return None
  raise
 if d['mode']!=mode:raise ValueError('channel mismatch')
 return d
def fetch(url,d,p):
 p.parent.mkdir(parents=True,exist_ok=True);check_space(p.parent,d['size']);fd,tmp=tempfile.mkstemp(prefix='.download-',dir=p.parent)
 try:
  h=hashlib.sha256();n=0
  with OPENER.open(url+'/'+d['mode']+'/packages/'+d['sha256']+'.tar.gz',timeout=30) as f,os.fdopen(fd,'wb') as out:
   while True:
    b=f.read(1024*1024)
    if not b:break
    n+=len(b)
    if n>d['size']:raise ValueError('download exceeds expected size')
    h.update(b);out.write(b)
   out.flush();os.fsync(out.fileno())
  if n!=d['size'] or h.hexdigest()!=d['sha256']:raise ValueError('download checksum mismatch')
  os.chmod(tmp,0o644 if p.is_relative_to(CACHE) else 0o600);os.replace(tmp,p)
 finally:
  if os.path.exists(tmp):os.unlink(tmp)
def stage(d,p,cfg):
 base=ROOT/('qa' if d['mode']=='qa' else 'releases');base.mkdir(parents=True,exist_ok=True);dest=base/d['release_id'];receipt=ROOT/'state'/d['mode']/(d['release_id']+'.json')
 if dest.exists():
  old=json.loads(receipt.read_text()) if receipt.is_file() else {};assert old.get('descriptor')==d,'immutable release identity collision';n=verify_tree(dest,d)
 else:
  with tempfile.TemporaryDirectory(prefix='.unpack-',dir=base) as td:
   work=pathlib.Path(td)/'content';work.mkdir();n=unpack(p,d,work);os.rename(work,dest)
  write_json(receipt,{'descriptor':d,'node':cfg['node'],'state':'staged_only','files_verified':n,'time':now()})
 return json.loads(receipt.read_text())
def poll(cfg):
 for mode in ('qa','release'):
  d=remote_descriptor(cfg['source'],mode)
  if d is None:continue
  receipt=ROOT/'state'/mode/(d['release_id']+'.json');dest=ROOT/('qa' if mode=='qa' else 'releases')/d['release_id']
  old=json.loads(receipt.read_text()) if receipt.exists() else {}
  if old.get('descriptor')==d and dest.is_dir():
   if cfg['role']=='mirror' and cachepath(d).is_file():
    cp=CACHE/mode/'candidate.json'
    if not cp.is_file() or json.loads(cp.read_text())!=d:write_json(cp,d,0o644)
   continue
  p=cachepath(d) if cfg['role'] in ('source','mirror') else ROOT/'downloads'/(d['sha256']+'.tar.gz')
  if not p.exists():fetch(cfg['source'],d,p)
  package_check(p,d);r=stage(d,p,cfg)
  if cfg['role']=='mirror':write_json(CACHE/mode/'candidate.json',d,0o644)
  if cfg['role']=='node':p.unlink()
  print(json.dumps(r),flush=True)
def publish(cfg,d):
 if cfg['role']!='source':raise ValueError('not the production distribution source')
 p=ROOT/'incoming'/(d['sha256']+'.tar.gz');package_check(p,d);base=ROOT/'state';check_space(base,MAX_UNPACKED)
 receipt=ROOT/'state'/d['mode']/(d['release_id']+'.json')
 if receipt.exists() and json.loads(receipt.read_text()).get('descriptor')!=d:raise ValueError('immutable release identity collision')
 cp=CACHE/d['mode']/'candidate.json'
 if cp.exists():
  prev=descriptor(json.loads(cp.read_text()))
  if prev['release_id']==d['release_id'] and prev!=d:raise ValueError('candidate identity collision')
 with tempfile.TemporaryDirectory(prefix='publish-check-',dir=base) as td:
  content=pathlib.Path(td)/'content';content.mkdir();unpack(p,d,content)
 dest=cachepath(d)
 if dest.exists():package_check(dest,d);p.unlink()
 else:os.chmod(p,0o644);os.replace(p,dest)
 write_json(CACHE/d['mode']/'candidate.json',d,0o644);print('STAGE_CANDIDATE_PUBLISHED',d['mode'],d['release_id'],d['sha256'],flush=True)
def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['poll','publish','verify']);p.add_argument('--archive');p.add_argument('--descriptor');a=p.parse_args()
 if a.action=='verify':
  d=descriptor(json.loads(pathlib.Path(a.descriptor).read_text()));archive=pathlib.Path(a.archive)
  with tempfile.TemporaryDirectory(prefix='lh-prod-verify-') as td:
   work=pathlib.Path(td)/'content';work.mkdir();n=unpack(archive,d,work)
  print('VERIFIED',d['mode'],d['release_id'],n);return
 cfg=json.loads(NODE.read_text());assert cfg['environment']=='production' and re.fullmatch(r'zs-(?:cn-1|(?:de|us)-[123])',cfg['node'])
 with (ROOT/'state/stage.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  if a.action=='poll':poll(cfg)
  else:publish(cfg,descriptor(json.load(sys.stdin)))
if __name__=='__main__':
 try:main()
 except Exception as e:print('STAGE_FAILED',type(e).__name__,str(e)[:160],file=sys.stderr);sys.exit(1)
