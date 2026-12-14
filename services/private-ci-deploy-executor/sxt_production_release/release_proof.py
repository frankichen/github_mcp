#!/usr/bin/env python3
"""Check actual MyGithut12 controller receipts and local three-region migration
receipts before preparing the existing node release_gate evidence. The proof file
must be collected from live controller reads, never manually asserted as passed.
"""
import datetime as dt
import hashlib
import json
import pathlib
import shlex
import subprocess
import sys
import concurrent.futures

CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
sys.path.insert(0,str(CODE))
import prepare_release_runtime as prr
REPO=pathlib.Path('/home/xiaowu/work/private-deploy-cache/frankichen-sxt.git')
CRITICAL={'prepare_cache','version','env','mod_download','migrate','gofmt','govet','gotest','gobuild','ai-integrity'}


def need(ok,msg):
    if not ok:raise RuntimeError(msg)


def verify_controller(p,sha,tree):
    need(p.get('schema')=='mygithub12-exact-main-release-proof-v1' and p.get('repository')=='frankichen/sxt' and p.get('main_sha')==sha,'controller main proof mismatch')
    checked=dt.datetime.fromisoformat(p['observed_at_utc'].replace('Z','+00:00'));age=(dt.datetime.now(dt.timezone.utc)-checked).total_seconds()
    need(0<=age<=1800,'controller proof is stale; refresh exact main and CI')
    c=p['ci'];need(c.get('repository')=='frankichen/sxt' and c.get('branch')=='main' and c.get('commit_sha')==sha and c.get('tree_sha')==tree and c.get('profile')=='repo-auto-check' and c.get('status')=='passed' and c.get('exit_code')==0 and c.get('terminal') is True and c.get('cancel_requested') is False and not c.get('superseded_by_job_id') and c.get('job_id') and c.get('request_id') and c.get('attestation_available') is True and c.get('attestation_id'),'exact main CI proof missing or invalid')
    steps=p['steps'];need(CRITICAL<={s['step_name'].split(':')[-1] for s in steps} and all(s.get('status')=='passed' and s.get('exit_code')==0 for s in steps),'CI critical step missing/failed/skipped')
    need(p['workers'] and all(w.get('online') is True and w.get('current_job') is None and w.get('status')=='idle' for w in p['workers']),'CI workers not verified idle')
    d=p['deployment'];e=p['test_environment'];need(d.get('repository')=='frankichen/sxt' and d.get('environment')=='gongshi-test' and d.get('commit_sha')==sha and d.get('current_git_sha')==sha and d.get('private_ci_job_id')==c['job_id'] and d.get('status')=='passed' and d.get('exit_code')==0 and d.get('rollback_attempted') is False and d.get('deployment_id') and d.get('current_release_id'),'exact test deployment proof invalid')
    need(e.get('source')=='verified_release_registry' and e.get('current_git_sha')==sha and e.get('current_release_id')==d['current_release_id'] and all(e.get(k) is True for k in ('manifest_verified','checksum_verified','health_verified','services_healthy')),'test runtime proof invalid')
    return c,d


def verify_rolling_compatibility(p,prior_sha,target_sha):
    review=p.get('rolling_compatibility',{})
    need(review.get('mode')=='rolling_compatible' and review.get('from_git_sha')==prior_sha and review.get('to_git_sha')==target_sha and isinstance(review.get('evidence'),str) and bool(review['evidence'].strip()),'cross-region rolling compatibility review missing or coordinated cutover required')


def verify_database(d,rid,sha):
    need(d.get('release_id')==rid and d.get('git_sha')==sha and d.get('status') in ('THREE_REGIONAL_DATABASES_ALREADY_CURRENT','THREE_REGIONAL_DATABASE_MIGRATIONS_VERIFIED') and d.get('postgresql_sslmode')=='disable' and d.get('cross_region_database_connections') is False and d.get('schema_down_executed') is False,'database release receipt invalid')
    nodes=d['nodes'];need(set(nodes)=={'cn','de','us'} and set(d['preflight'])=={'cn','de','us'} and len({n['physical_identity_digest'] for n in d['preflight'].values()})==3,'three physical database identities not verified')
    versions={n['target_version'] for n in nodes.values()};need(len(versions)==1,'database target versions differ')
    for r,n in nodes.items():
        need(n.get('node')=='zs-'+r+'-1' and n.get('release_id')==rid and n.get('git_sha')==sha and n.get('exit')==0 and n.get('status') in ('LOCAL_DATABASE_MIGRATION_VERIFIED','LOCAL_DATABASE_ALREADY_CURRENT') and n.get('postgresql_sslmode')=='disable','database verification incomplete:'+r)
        if n['status']=='LOCAL_DATABASE_ALREADY_CURRENT':need(n.get('current_version')==n.get('target_version'),'database version mismatch:'+r)
        else:need(n.get('to_version')==n.get('target_version') and n.get('from_version')==n.get('current_version') and n.get('backup_verified') is True and n.get('schema_down_executed') is False and n.get('business_counts_preserved') is True,'migration verification incomplete:'+r)
    return versions.pop()


REMOTE_WRITE=r'''import hashlib,json,os,pathlib,subprocess,sys,tempfile
root=pathlib.Path('/opt/lenshub-production');lib=pathlib.Path('/usr/local/lib/lenshub-production-release');node=sys.argv[1];rid=sys.argv[2];sha=sys.argv[3];expected=sys.argv[4];data=sys.stdin.buffer.read();assert hashlib.sha256(data).hexdigest()==expected;d=json.loads(data);assert d['release_id']==rid and d['git_sha']==sha
ident=json.loads(pathlib.Path('/etc/lenshub-production-release/node.json').read_text());assert ident['node']==node and ident['environment']=='production'
def gate():return json.loads(subprocess.check_output(['python3','-B',str(lib/'release_gate.py'),'--release-id',rid],timeout=30))
g=gate();assert g['node']==node and g['git_sha']==sha and g['release_id']==rid and g['target_migration_version']==d['database_version'];allowed_missing={'exact_sha_private_ci_verified','database_migration_verified','activation_authorized'};assert all(v is True for k,v in g['checks'].items() if k not in allowed_missing),'non-evidence release gate blocked'
p=root/'state/release-evidence'/(rid+'.json');assert p.parent.is_dir() and not p.parent.is_symlink() and p.parent.stat().st_uid==0
if p.exists():assert p.is_file() and not p.is_symlink() and p.read_bytes()==data,'existing release evidence differs; reconcile'
else:
 fd,tmp=tempfile.mkstemp(prefix='.release-proof-',dir=p.parent)
 try:
  with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
  os.chmod(tmp,0o600);os.link(tmp,p)
 finally:os.unlink(tmp)
assert p.read_bytes()==data;g=gate();assert g['activation_allowed'] is True and all(v is True for v in g['checks'].values());print(json.dumps({'node':node,'release_id':rid,'git_sha':sha,'gate_verified':True,'proof_sha256':expected}))'''


def provision(proof_file,rid,sha,db_file,authorization_scope):
    # This function is called only by an explicitly authorized --activate flow,
    # after real staging and DB phase, never by inventory or dry-run.
    need(bool(authorization_scope.strip()),'explicit authorization scope required')
    tree=subprocess.check_output(['git','-C',str(REPO),'rev-parse',sha+'^{tree}'],text=True,timeout=15).strip();need(subprocess.check_output(['git','-C',str(REPO),'rev-parse','refs/heads/main'],text=True,timeout=15).strip()==sha,'local main drift stop')
    proof=json.loads(proof_file.read_text());c,d=verify_controller(proof,sha,tree);db=json.loads(db_file.read_text());version=verify_database(db,rid,sha)
    out={'release_id':rid,'git_sha':sha,'git_tree_sha':tree,'private_ci_request_id':c['request_id'],'private_ci_job_id':c['job_id'],'private_ci_attestation_id':c['attestation_id'],'test_deployment_id':d['deployment_id'],'test_release_id':d['current_release_id'],'exact_sha_private_ci_verified':True,'database_migration_verified':True,'database_version':version,'postgresql_sslmode':'disable','cross_region_database_connections':False,'activation_authorized':True,'authorization_scope':authorization_scope,'schema_down_authorized':False,'controller_proof_sha256':hashlib.sha256(proof_file.read_bytes()).hexdigest(),'database_receipt_sha256':hashlib.sha256(db_file.read_bytes()).hexdigest()}
    data=(json.dumps(out,sort_keys=True)+'\n').encode();digest=hashlib.sha256(data).hexdigest()
    def one(n):
        args=prr.ssh_base(n)+[shlex.join(['python3','-B','-c',REMOTE_WRITE,n,rid,sha,digest])];p=subprocess.run(args,input=data,capture_output=True,timeout=60)
        need(p.returncode==0,'node evidence provisioning blocked:'+n);x=json.loads(p.stdout);need(x.get('node')==n and x.get('release_id')==rid and x.get('git_sha')==sha and x.get('gate_verified') is True and x.get('proof_sha256')==digest,'node evidence readback mismatch');return n,x
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:results=dict(ex.map(one,prr.NODES))
    need(set(results)==set(prr.NODES),'seven node gate evidence incomplete');return {**out,'nodes':results}
