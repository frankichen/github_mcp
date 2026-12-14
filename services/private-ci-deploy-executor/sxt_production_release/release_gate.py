#!/usr/bin/env python3
"""Version-independent read-only production activation gate."""
import argparse,hashlib,json,pathlib,re,sys
ROOT=pathlib.Path('/opt/lenshub-production');NODE=pathlib.Path('/etc/lenshub-production-release/node.json');RID=re.compile(r'^[0-9]{8}-[0-9]{6}-[0-9a-f]{12}$')
def read(p):return json.loads(pathlib.Path(p).read_text())
def sha(p):return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
def health(body):return isinstance(body,dict) and body.get('code')=='success' and isinstance(body.get('data'),dict) and body['data'].get('status')=='ok' and isinstance(body['data'].get('checks'),dict) and all(body['data']['checks'].get(k)=='ok' for k in ('api','postgres','redis','rabbitmq'))
def main():
 a=argparse.ArgumentParser(description=__doc__);a.add_argument('--release-id',required=True);v=a.parse_args();rid=v.release_id
 if not RID.fullmatch(rid):raise ValueError('invalid release ID')
 node=read(NODE);region=node['node'].split('-')[1];stage=ROOT/'state/release'/(rid+'.json');release=ROOT/'releases'/rid;snap=ROOT/'config/snapshots'/rid;rt=ROOT/'config/runtime-candidates'/rid;gw=ROOT/'config/gateway-candidates'/rid
 checks={'production_node':node.get('environment')=='production','staged_release':False,'config_snapshot':False,'runtime_candidate':False,'gateway_candidate':False,'local_only_database_policy':False,'runtime_contract_preflight':False,'exact_sha_private_ci_verified':False,'database_migration_verified':False,'activation_authorized':False}
 git_sha=None;target_version=None;private_start_authorized=False
 if stage.is_file() and (release/'release-manifest.json').is_file():
  s=read(stage);m=read(release/'release-manifest.json');git_sha=s.get('descriptor',{}).get('git_sha');checks['staged_release']=s.get('state')=='staged_only' and s.get('node')==node['node'] and s.get('descriptor',{}).get('release_id')==rid and m.get('release_id')==rid and m.get('git_sha')==git_sha and m.get('dirty_worktree') is False
  versions=[int(p.name.split('_')[0]) for p in (release/'db/migrations').glob('*.sql')];target_version=max(versions) if versions else None
 if checks['staged_release'] and (snap/'receipt.json').is_file() and (snap/'runtime.env').is_file():
  s=read(snap/'receipt.json');checks['config_snapshot']=s.get('release_id')==rid and s.get('git_sha')==git_sha and s.get('region')==region and s.get('environment')=='production' and s.get('state')=='prepared_only' and s.get('postgresql_sslmode')=='disable' and s.get('foreign_database_aliases_written') is False
  checks['local_only_database_policy']=checks['config_snapshot']
 if (rt/'receipt.json').is_file() and (rt/'compose.json').is_file():
  x=read(rt/'receipt.json');checks['runtime_candidate']=x.get('release_id')==rid and x.get('git_sha')==git_sha and x.get('node')==node['node'] and x.get('state')=='prepared_only' and x.get('activation_allowed') is False and x.get('compose_sha256')==sha(rt/'compose.json')
 if (gw/'receipt.json').is_file() and (gw/'brand-vhosts.conf').is_file():
  x=read(gw/'receipt.json');checks['gateway_candidate']=x.get('release_id')==rid and x.get('git_sha')==git_sha and x.get('node')==node['node'] and x.get('state')=='prepared_only' and x.get('candidate_sha256')==sha(gw/'brand-vhosts.conf')
 if (rt/'runtime-preflight.json').is_file():
  x=read(rt/'runtime-preflight.json');checks['runtime_contract_preflight']=x.get('release_id')==rid and x.get('git_sha')==git_sha and x.get('node')==node['node'] and x.get('passed') is True and x.get('postgresql_sslmode')=='disable' and x.get('foreign_database_aliases_written') is False
 evidence=ROOT/'state/release-evidence'/(rid+'.json')
 if evidence.is_file():
  x=read(evidence);same=x.get('release_id')==rid and x.get('git_sha')==git_sha
  checks['exact_sha_private_ci_verified']=same and x.get('exact_sha_private_ci_verified') is True
  checks['database_migration_verified']=same and x.get('database_migration_verified') is True and x.get('database_version')==target_version and x.get('postgresql_sslmode')=='disable' and x.get('cross_region_database_connections') is False
  checks['activation_authorized']=same and x.get('activation_authorized') is True
  private_start_authorized=same and x.get('private_start_authorized') is True and x.get('public_origin_tls_deferred') is True and x.get('public_routes_changed') is False
 allowed=all(checks.values())
 private_allowed=private_start_authorized and not checks['activation_authorized'] and all(v for k,v in checks.items() if k!='activation_authorized')
 print(json.dumps({'node':node['node'],'release_id':rid,'git_sha':git_sha,'target_migration_version':target_version,'checks':checks,'activation_allowed':allowed,'private_start_allowed':private_allowed,'state':'READY' if allowed else 'PRIVATE_START_READY' if private_allowed else 'BLOCKED_PENDING_RELEASE_ACCEPTANCE'},ensure_ascii=False))
if __name__=='__main__':
 try:main()
 except Exception as e:print(json.dumps({'status':'GATE_BLOCKED','error_type':type(e).__name__,'activation_allowed':False}));raise SystemExit(2)
