#!/usr/bin/env python3
"""Three-region production database release phase.

Preflight all three local databases first. If migrations are pending, verify local
backups for all regions before the first write, then migrate one region at a time.
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import pathlib
import shlex
import subprocess
import sys

CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
NODE_SCRIPT=CODE/'release_database_node.py'
KNOWN=BASE.parent/'cn-connectivity'/'known_hosts'
REGIONS={'cn':'root@zs-cn-1.tailcd5d68.ts.net','de':'root@zs-de-1','us':'root@zs-us-1'}


def need(ok,msg):
    if not ok: raise RuntimeError(msg)

def ssh_base(region):
    a=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=2']
    if region=='cn':a+=['-o','UserKnownHostsFile='+str(KNOWN)]
    return a+[REGIONS[region]]

def install(region,data,digest):
    remote=r'''import hashlib,os,pathlib,sys,tempfile,json
lib=pathlib.Path('/usr/local/lib/lenshub-production-release');target=lib/'release_database_node.py';expected=sys.argv[1];data=sys.stdin.buffer.read();assert hashlib.sha256(data).hexdigest()==expected;assert lib.is_dir() and not lib.is_symlink() and lib.stat().st_uid==0
changed=False
if target.exists() or target.is_symlink():
 assert target.is_file() and not target.is_symlink() and target.stat().st_uid==0
 if hashlib.sha256(target.read_bytes()).hexdigest()!=expected:
  fd,tmp=tempfile.mkstemp(prefix='.release-db-node-',dir=lib)
  try:
   with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
   os.chmod(tmp,0o755);os.replace(tmp,target);changed=True
  finally:
   if os.path.exists(tmp):os.unlink(tmp)
else:
 fd,tmp=tempfile.mkstemp(prefix='.release-db-node-',dir=lib)
 try:
  with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
  os.chmod(tmp,0o755);os.link(tmp,target);changed=True
 finally:os.unlink(tmp)
assert hashlib.sha256(target.read_bytes()).hexdigest()==expected
print(json.dumps({'status':'INSTALLED','changed':changed,'sha256':expected}))'''
    p=subprocess.run(ssh_base(region)+[shlex.join(['python3','-B','-c',remote,digest])],input=data,capture_output=True,timeout=45)
    need(p.returncode==0,'database node script install failed: '+region);d=json.loads(p.stdout);need(d['sha256']==digest,'database node script readback failed')
    return d

def invoke(region,spec,timeout=120):
    p=subprocess.run(ssh_base(region)+['python3 -B /usr/local/lib/lenshub-production-release/release_database_node.py'],input=json.dumps(spec),capture_output=True,text=True,timeout=timeout)
    try:d=json.loads(p.stdout)
    except ValueError:d={'status':'LOCAL_DATABASE_RELEASE_BLOCKED','reason':'non-JSON remote response'}
    d['exit']=p.returncode
    return region,d

def main():
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--release-id',required=True);ap.add_argument('--expected-sha',required=True);args=ap.parse_args()
    stage=json.loads((BASE/'last-stage.json').read_text());need(stage['release_id']==args.release_id and stage['git_sha']==args.expected_sha and stage['mode']=='release','last staged release mismatch')
    runtime=BASE/'runtime-config-receipts'/(args.release_id+'.json');need(runtime.is_file(),'runtime configuration receipt missing');rr=json.loads(runtime.read_text());need(rr['status']=='SEVEN_NODE_RUNTIME_CONFIGURATION_PREPARED' and rr['git_sha']==args.expected_sha,'runtime configuration not prepared')
    source=NODE_SCRIPT.read_bytes();digest=hashlib.sha256(source).hexdigest()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:installs=dict(ex.map(lambda r:(r,install(r,source,digest)),REGIONS))
    base_specs={r:{'node':'zs-'+r+'-1','release_id':args.release_id,'git_sha':args.expected_sha,'action':'preflight'} for r in REGIONS}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:pre=dict(ex.map(lambda r:invoke(r,base_specs[r],90),REGIONS))
    need(all(x['exit']==0 and x['status']=='LOCAL_DATABASE_PREFLIGHT_PASS' for x in pre.values()),'one or more database preflights failed')
    need(len({x['physical_identity_digest'] for x in pre.values()})==3,'regional databases are not physically isolated')
    pending_sets={tuple(x['pending_versions']) for x in pre.values()};need(len(pending_sets)==1,'regional migration histories are not aligned')
    pending=next(iter(pending_sets))
    results={}
    if not pending:
        results={r:{**pre[r],'status':'LOCAL_DATABASE_ALREADY_CURRENT','database_writes':False} for r in REGIONS}
        status='THREE_REGIONAL_DATABASES_ALREADY_CURRENT'
    else:
        backup_specs={r:{'node':'zs-'+r+'-1','release_id':args.release_id,'git_sha':args.expected_sha,'action':'backup','preflight':pre[r]} for r in REGIONS}
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:backups=dict(ex.map(lambda r:invoke(r,backup_specs[r],360),REGIONS))
        need(all(x['exit']==0 and x['status']=='LOCAL_BACKUP_VERIFIED' for x in backups.values()),'all-region backup gate failed')
        for r in ('cn','de','us'):
            spec={'node':'zs-'+r+'-1','release_id':args.release_id,'git_sha':args.expected_sha,'action':'migrate','preflight':pre[r],'all_backups_verified':True}
            _,x=invoke(r,spec,720);results[r]=x
            need(x['exit']==0 and x['status'] in ('LOCAL_DATABASE_MIGRATION_VERIFIED','LOCAL_DATABASE_ALREADY_CURRENT'),'regional migration failed: '+r)
        status='THREE_REGIONAL_DATABASE_MIGRATIONS_VERIFIED'
    receipt={'status':status,'release_id':args.release_id,'git_sha':args.expected_sha,'node_script_sha256':digest,'preflight':pre,'nodes':results,'pending_versions':list(pending),'cross_region_database_connections':False,'postgresql_sslmode':'disable','schema_down_executed':False,'recorded_at_beijing':datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')}
    out=BASE/'database-release-receipts';out.mkdir(mode=0o700,exist_ok=True);p=out/(args.release_id+'.json');p.write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n');p.chmod(0o600)
    print(json.dumps({'status':status,'release_id':args.release_id,'pending_count':len(pending),'database_writes':any(x.get('database_writes') for x in results.values()),'receipt':str(p)},ensure_ascii=False))

if __name__=='__main__':
    try:main()
    except Exception as e:
        print(json.dumps({'status':'THREE_REGIONAL_DATABASE_RELEASE_BLOCKED','error_type':type(e).__name__,'reason':str(e) if isinstance(e,RuntimeError) else 'validation failed','schema_down_executed':False},ensure_ascii=False));raise SystemExit(2)
