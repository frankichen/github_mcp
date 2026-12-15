#!/usr/bin/env python3
"""Automatically prepare version-specific runtime configuration after seven-node staging.

This is part of production publishing. It prepares immutable snapshots and runtime/
gateway candidates only; it never activates services or public traffic.
"""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import secrets
import pathlib
import shlex
import subprocess
import sys

CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
NODE_SCRIPT = CODE/'runtime_config_node.py'
GATE_SCRIPT = CODE/'release_gate.py'
SOURCE_REPO = pathlib.Path('/home/xiaowu/work/private-deploy-cache/frankichen-sxt.git')
KNOWN = BASE.parent/'cn-connectivity'/'known_hosts'
NODES = ['zs-cn-1'] + [f'zs-{r}-{i}' for r in ('de','us') for i in range(1,4)]
# Production public/private gateways reuse verified live production templates.
# The release's static web container still mounts lenshub-test.conf.
STRUCTURAL_PATHS = ('deploy/compose','deploy/nginx/lenshub-test.conf')


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def ssh_base(node):
    args=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=2']
    if node == 'zs-cn-1':
        args += ['-o','UserKnownHostsFile='+str(KNOWN)]
        target='root@zs-cn-1.tailcd5d68.ts.net'
    else:
        target='root@'+node
    return args+[target]


def run(node, command, data=None, timeout=60):
    p=subprocess.run(ssh_base(node)+[command],input=data,capture_output=True,text=isinstance(data,str) or data is None,timeout=timeout)
    if p.returncode:
        raise RuntimeError('remote command blocked: '+node)
    return p.stdout.decode() if isinstance(p.stdout,bytes) else p.stdout


DISCOVER = r'''import json,pathlib,sys
r=pathlib.Path('/opt/lenshub-production');exclude=sys.argv[1];node=json.loads(pathlib.Path('/etc/lenshub-production-release/node.json').read_text())['node'];rows=[]
for p in sorted((r/'config/runtime-candidates').glob('*'),reverse=True):
 if p.name==exclude or not p.is_dir():continue
 f=p/'receipt.json';g=r/'config/gateway-candidates'/p.name/'receipt.json'
 if not f.is_file() or not g.is_file():continue
 try:a=json.loads(f.read_text());b=json.loads(g.read_text())
 except Exception:continue
 if a.get('node')==node and b.get('node')==node and a.get('release_id')==p.name and b.get('release_id')==p.name and a.get('git_sha')==b.get('git_sha') and a.get('state')=='prepared_only' and b.get('state')=='prepared_only':
  print(json.dumps({'node':node,'release_id':p.name,'git_sha':a['git_sha']}));sys.exit(0)
print(json.dumps({'node':node,'status':'NO_TEMPLATE'}));sys.exit(2)'''


def discover(node, rid):
    node_script = CODE/'dual_gateway_node.py'
    need(node_script.is_file(),'dual gateway inventory script missing')
    p = subprocess.run(ssh_base(node)+[shlex.join(['python3','-B','-','template',node])], input=node_script.read_bytes(), capture_output=True, timeout=150)
    need(p.returncode==0,'actual runtime template discovery blocked: '+node)
    d = json.loads(p.stdout)
    need(d.get('node')==node and d.get('architecture')=='dual_gateway' and d.get('template_equivalence_verified') is True and d.get('active_release_id')!=rid and d.get('active_git_sha'),'verified equivalent runtime template unavailable')
    return {'node':node,'release_id':d['template_release_id'],'git_sha':d['template_git_sha'],'active_release_id':d['active_release_id'],'active_git_sha':d['active_git_sha'],'snapshot_source_sha_matches_active':d['snapshot_source_sha_matches_active']}


def verify_source(old_sha, new_sha):
    need(SOURCE_REPO.is_dir(),'authoritative source mirror unavailable')
    for sha in (old_sha,new_sha):
        p=subprocess.run(['git','-C',str(SOURCE_REPO),'cat-file','-e',sha+'^{commit}'],capture_output=True,timeout=10)
        need(p.returncode==0,'source commit unavailable in authoritative mirror')
    changed=subprocess.check_output(['git','-C',str(SOURCE_REPO),'diff','--name-only',old_sha,new_sha,'--',*STRUCTURAL_PATHS],text=True,timeout=20).splitlines()
    need(not changed,'deployment structure changed; runtime generator update required: '+','.join(changed[:8]))
    return changed


def install(node, data, digest, remote_name):
    remote=r'''import hashlib,os,pathlib,sys,tempfile,json
lib=pathlib.Path('/usr/local/lib/lenshub-production-release');target=lib/sys.argv[2];expected=sys.argv[1];data=sys.stdin.buffer.read();assert hashlib.sha256(data).hexdigest()==expected;assert lib.is_dir() and not lib.is_symlink() and lib.stat().st_uid==0
created=False
if target.exists() or target.is_symlink():
 assert target.is_file() and not target.is_symlink() and target.stat().st_uid==0,'runtime config node script ownership invalid'
 if hashlib.sha256(target.read_bytes()).hexdigest()!=expected:
  fd,tmp=tempfile.mkstemp(prefix='.release-tool-',dir=lib)
  try:
   with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
   os.chmod(tmp,0o755);os.replace(tmp,target);created=True
  finally:
   if os.path.exists(tmp):os.unlink(tmp)
else:
 fd,tmp=tempfile.mkstemp(prefix='.release-tool-',dir=lib)
 try:
  with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
  os.chmod(tmp,0o755);os.link(tmp,target);created=True
 finally:os.unlink(tmp)
assert hashlib.sha256(target.read_bytes()).hexdigest()==expected
print(json.dumps({'status':'INSTALLED','created':created,'sha256':expected}))'''
    p=subprocess.run(ssh_base(node)+[shlex.join(['python3','-B','-c',remote,digest,remote_name])],input=data,capture_output=True,timeout=45)
    need(p.returncode==0,'release tool install failed: '+node+':'+remote_name)
    out=json.loads(p.stdout)
    need(out['status']=='INSTALLED' and out['sha256']==digest,'release tool readback failed')
    return out


def prepare_node(node, spec):
    p=subprocess.run(ssh_base(node)+['python3 -B /usr/local/lib/lenshub-production-release/runtime_config_node.py'],input=json.dumps(spec),capture_output=True,text=True,timeout=120)
    try:d=json.loads(p.stdout)
    except ValueError:d={'node':node,'status':'RUNTIME_CONFIGURATION_BLOCKED','reason':'non-JSON remote response'}
    d['exit']=p.returncode
    return node,d


def region_transport_specs():
    # Reuse the already accepted company WireGuard TLS plan, never Tailscale.
    wg=json.loads((BASE/'b43-region-wireguard/runs/20261208-135117-478891/receipt.json').read_text())
    tls=json.loads((BASE/'b44-region-wireguard-https/runs/20261208-135415-840659/receipt.json').read_text())
    addresses=wg['address_plan']
    need(set(addresses)==set(NODES) and len(set(addresses.values()))==7,'company region address plan mismatch')
    need(tls['status']=='REGION_WIREGUARD_HTTPS_QA_PASS' and set(tls['nodes'])==set(NODES) and all(x['test']['ok'] and x['cleanup']['cert_staged'] and x['cleanup']['qa_removed'] for x in tls['nodes'].values()),'company region TLS evidence missing')
    # Preserve the formal signing material for later releases. Never print it.
    key_path=BASE/'.region-transport-signing.json'
    if not key_path.exists():
        probe=r"""import json,pathlib
r=pathlib.Path('/opt/lenshub-production');b=json.loads((r/'config/baseline.json').read_text());print(json.dumps({'safe':not (r/'state/active-release.json').exists() and not b.get('REGION_TRANSPORT_SIGNING_KEYS_JSON')}))"""
        with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
            fresh=list(ex.map(lambda n:json.loads(run(n,shlex.join(['python3','-B','-c',probe]),timeout=35))['safe'],NODES))
        need(all(fresh),'existing formal signing configuration requires preservation')
        fd=os.open(key_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f:
            json.dump({'region-prod-20261209':secrets.token_hex(32)},f);f.write('\n');f.flush();os.fsync(f.fileno())
    need(key_path.is_file() and not key_path.is_symlink() and key_path.stat().st_mode&0o077==0,'protected signing configuration invalid')
    keys=json.loads(key_path.read_text())
    need(set(keys)=={'region-prod-20261209'} and isinstance(keys['region-prod-20261209'],str) and len(keys['region-prod-20261209'])>=32,'signing material invalid')
    primary={r:'https://'+addresses['zs-'+r+'-1']+':8443' for r in ('cn','de','us')}
    return {n:{'ip':addresses[n],'peer_ips':sorted(addresses.values()),'environment':{
        'REGION_TRANSPORT_LOCAL_REGION':n.split('-')[1],
        'REGION_TRANSPORT_ENDPOINTS_JSON':json.dumps({r:v for r,v in primary.items() if r!=n.split('-')[1]},separators=(',',':')),
        'REGION_TRANSPORT_SIGNING_KEYS_JSON':json.dumps(keys,separators=(',',':')),
        'REGION_TRANSPORT_ACTIVE_KEY_ID':'region-prod-20261209',
    }} for n in NODES}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--release-id',required=True)
    ap.add_argument('--expected-sha',required=True)
    args=ap.parse_args()
    stage=json.loads((BASE/'last-stage.json').read_text())
    need(stage['release_id']==args.release_id and stage['git_sha']==args.expected_sha and stage['mode']=='release','last staged release identity mismatch')
    source=NODE_SCRIPT.read_bytes();digest=hashlib.sha256(source).hexdigest()
    gate_source=GATE_SCRIPT.read_bytes();gate_digest=hashlib.sha256(gate_source).hexdigest()
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        templates=dict(ex.map(lambda n:(n,discover(n,args.release_id)),NODES))
    old_ids={x['release_id'] for x in templates.values()};old_shas={x['git_sha'] for x in templates.values()}
    need(len({(x['active_release_id'],x['active_git_sha']) for x in templates.values()})==1,'seven actual active releases differ; reconcile first')
    need(len(old_ids)==1 and len(old_shas)==1,'seven nodes do not share one runtime template')
    old_rid=old_ids.pop();old_sha=old_shas.pop();verify_source(old_sha,args.expected_sha)
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        installs=dict(ex.map(lambda n:(n,install(n,source,digest,'runtime_config_node.py')),NODES))
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        gate_installs=dict(ex.map(lambda n:(n,install(n,gate_source,gate_digest,'release_gate.py')),NODES))
    transport=region_transport_specs()
    specs={n:{'node':n,'release_id':args.release_id,'git_sha':args.expected_sha,'template_release_id':old_rid,'template_git_sha':old_sha,
        'actual_active_release_id':next(iter(templates.values()))['active_release_id'],'actual_active_git_sha':next(iter(templates.values()))['active_git_sha'],
        'verified_equivalent_template':True,'active_snapshot_source_sha_matches_active':{n:t['snapshot_source_sha_matches_active'] for n,t in templates.items()},'region_transport':transport[n]} for n in NODES}
    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as ex:
        results=dict(ex.map(lambda n:prepare_node(n,specs[n]),NODES))
    prepared=all(x.get('exit')==0 and x.get('status')=='RUNTIME_CONFIGURATION_PREPARED' and x.get('snapshot_prepared') and x.get('baseline_unchanged') for x in results.values())
    need(prepared,'one or more runtime configurations are blocked')
    contract_pass=all(x.get('runtime_contract_preflight_passed') is True for x in results.values())
    receipt={
        'status':'SEVEN_NODE_RUNTIME_CONFIGURATION_PREPARED',
        'release_id':args.release_id,'git_sha':args.expected_sha,
        'template_release_id':old_rid,'template_git_sha':old_sha,
        'node_script_sha256':digest,'release_gate_sha256':gate_digest,'nodes':results,
        'runtime_contract_preflight_passed':contract_pass,
        'activation_allowed':False,'business_services_started':False,'public_routes_changed':False,
        'postgresql_sslmode':'disable','foreign_database_aliases_written':False,
        'recorded_at_beijing':datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S'),
    }
    out=BASE/'runtime-config-receipts';out.mkdir(mode=0o700,exist_ok=True)
    path=out/(args.release_id+'.json');path.write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n');path.chmod(0o600)
    print(json.dumps({'status':receipt['status'],'release_id':args.release_id,'nodes':len(results),'runtime_contract_preflight_passed':contract_pass,'receipt':str(path),'activation_allowed':False},ensure_ascii=False))

if __name__=='__main__':
    try:main()
    except Exception as e:
        print(json.dumps({'status':'RUNTIME_CONFIGURATION_PREPARATION_BLOCKED','error_type':type(e).__name__,'reason':str(e) if isinstance(e,RuntimeError) else 'validation failed','activation_allowed':False},ensure_ascii=False));raise SystemExit(2)
