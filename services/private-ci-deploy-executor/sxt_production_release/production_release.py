#!/usr/bin/env python3
"""Canonical LensHub three-region / seven-node dual-gateway production release.
Build/assemble exact fullstack artifact -> actual live inventory -> staged runtime
configuration -> existing DB migration and CI proof gates -> rolling dual-gateway
activation. Preparation alone does not migrate or switch live services.
"""
import argparse
import datetime as dt
import fcntl
import json
import pathlib
import subprocess
import sys
import tempfile
import controller_client

CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
import production_artifact as artifact
import release_proof as proof
import stage
ROLLOUT=pathlib.Path(__file__).resolve().parent/'dual_gateway_rollout.py'


def need(ok,msg):
    if not ok:raise RuntimeError(msg)


def run(path,args,timeout):
    p=subprocess.run([sys.executable,str(path),*args],capture_output=True,text=True,timeout=timeout)
    if p.returncode:
        try: d=json.loads(p.stdout.strip().splitlines()[-1]);reason=d.get('reason') or d.get('status')
        except (ValueError,IndexError):reason=None
        raise RuntimeError(path.name+' failed'+(':'+str(reason) if reason else ''))
    try:return json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError,IndexError):return None


def save(rid,out):
    p=BASE/'production-release-receipts';p.mkdir(mode=0o700,exist_ok=True);target=p/(rid+'.json');tmp=p/(rid+'.pending');tmp.write_text(json.dumps(out,indent=2,sort_keys=True)+'\n');tmp.chmod(0o600);tmp.replace(target);return str(target)


def current_proof(path,sha,job,from_sha,compatibility):
    tree=artifact.source_identity(sha)
    d=controller_client.fetch(sha,job)
    d['rolling_compatibility']={'mode':'rolling_compatible','from_git_sha':from_sha,'to_git_sha':sha,'evidence':compatibility}
    proof.verify_controller(d,sha,tree)
    path.write_text(json.dumps(d,sort_keys=True)+'\n');path.chmod(0o600)
    return tree


def verified_test_source(d,sha):
    import re
    import shlex
    dep=d['deployment_id'];rid=d['current_release_id']
    need(re.fullmatch(r'dep_[0-9a-f]{32}',dep) and stage.RELEASE.fullmatch(rid) and rid.endswith(sha[:12]),'invalid verified test artifact identity')
    source=pathlib.Path('/home/xiaowu/work/private-deploy-cache/workspaces')/dep/'dist/gongshi-test'/rid
    need(source.is_dir() and not source.is_symlink(),'verified test build directory unavailable; do not reuse an old package')
    m=json.loads((source/'release-manifest.json').read_text());need(m.get('git_sha')==sha and m.get('release_id')==rid,'verified test artifact identity mismatch')
    # The immutable registry identifies the exact deployed release. Bind the
    # retained local build to its actual read-only test-node checksum manifest.
    remote='/home/dly/releases/'+rid
    result=subprocess.check_output(['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8','root@gongshi-test',shlex.join(['sha256sum',remote+'/checksums.sha256',remote+'/release-manifest.json'])],timeout=30,text=True)
    expected=[stage.sha(source/'checksums.sha256'),stage.sha(source/'release-manifest.json')]
    need([line.split()[0] for line in result.splitlines()]==expected,'retained test artifact does not match verified running test release')
    return source,m,expected[0],expected[1]


def verify_release_provenance(release,expected_rid,sha,tree,test_source,test_manifest,test_checksum,test_manifest_sha):
    """Independently verify any reused, assembled, or staged local artifact."""
    need(release.is_dir() and not release.is_symlink(),'release artifact directory unavailable')
    mp=release/'release-manifest.json'
    need(mp.is_file() and not mp.is_symlink(),'release manifest unavailable')
    m=json.loads(mp.read_text())
    rid=m.get('release_id','')
    need(stage.RELEASE.fullmatch(rid) and rid.endswith(sha[:12]) and m.get('git_sha')==sha,'release manifest SHA mismatch')
    if expected_rid is not None:
        need(rid==expected_rid,'staged release identity mismatch')
    if test_manifest.get('frontend_included') is True:
        need(rid==test_manifest['release_id'] and release.resolve()==test_source.resolve() and not m.get('assembly_provenance'),'full artifact not the verified test build')
        stage.verify_tree(release,{'mode':'release','release_id':rid,'git_sha':sha})
        checksums_sha=stage.sha(release/'checksums.sha256')
        manifest_sha=stage.sha(mp)
        need(checksums_sha==test_checksum and manifest_sha==test_manifest_sha,'full artifact checksum differs from verified test build')
        return rid,checksums_sha,manifest_sha
    need(test_manifest.get('frontend_included') is False,'verified test artifact frontend state invalid')
    ap=m.get('assembly_provenance')
    need(isinstance(ap,dict) and ap.get('git_tree_sha')==tree,'artifact source tree mismatch')
    artifact.verify_assembled(test_source.resolve(),release.resolve(),sha,BASE/'local-asset-cache',test_checksum)
    return rid,stage.sha(release/'checksums.sha256'),stage.sha(mp)


def verify_staged_nodes(report,expected_desc,expected_checksums_sha,expected_manifest_sha):
    expected_nodes={'zs-cn-1'}|{f'zs-{r}-{i}' for r in ('de','us') for i in range(1,4)}
    need(isinstance(report,dict) and report.get('staging_complete') is True and report.get('descriptor')==expected_desc,'seven node staged verification incomplete')
    nodes=report.get('nodes')
    need(isinstance(nodes,list) and {x.get('node') for x in nodes}==expected_nodes,'seven node staged receipt set incomplete')
    for x in nodes:
        need(x.get('status')=='PASS' and x.get('state')=='staged_only' and x.get('descriptor')==expected_desc,'staged node receipt mismatch')
        need(x.get('checksums_sha256')==expected_checksums_sha and x.get('manifest_sha256')==expected_manifest_sha,'staged node artifact differs from independently verified provenance')


def verify_plan_staged_identity(plan_result,expected_checksums_sha,expected_manifest_sha):
    nodes=(plan_result or {}).get('nodes') or {}
    need(len(nodes)==7 and all(n.get('staged_checksums_sha256')==expected_checksums_sha and n.get('staged_manifest_sha256')==expected_manifest_sha for n in nodes.values()),'staged node artifact differs from independently verified provenance')


def main():
    a=argparse.ArgumentParser(description=__doc__);g=a.add_mutually_exclusive_group(required=True);g.add_argument('--release-dir',type=pathlib.Path);g.add_argument('--backend-release-dir',type=pathlib.Path);g.add_argument('--resume-staged',action='store_true');g.add_argument('--inventory',action='store_true');g.add_argument('--from-private-ci',action='store_true');a.add_argument('--expected-sha');a.add_argument('--private-ci-job-id');a.add_argument('--expected-current-production-sha');a.add_argument('--rolling-compatibility-evidence',default='');a.add_argument('--authorization-scope',default='');a.add_argument('--activate',action='store_true');v=a.parse_args()
    if v.inventory:
        need(not v.activate,'inventory cannot activate');return run(ROLLOUT,['inventory'],150)
    sha=v.expected_sha;need(stage.SHA.fullmatch(sha or ''),'exact main SHA required');need(v.private_ci_job_id and stage.SHA.fullmatch(v.expected_current_production_sha or '') and v.rolling_compatibility_evidence.strip(),'exact CI job, expected live SHA and reviewed rolling compatibility required');need(not v.activate or v.authorization_scope.strip(),'explicit production activation authorization scope required')
    with tempfile.TemporaryDirectory(prefix='sxt-controller-proof-',dir=BASE) as td, (BASE/'.production-release.lock').open('a') as lock:
        v.controller_proof=pathlib.Path(td)/'controller.json'
        def refresh():return current_proof(v.controller_proof,sha,v.private_ci_job_id,v.expected_current_production_sha,v.rolling_compatibility_evidence)
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        tree=refresh()
        live=run(ROLLOUT,['inventory'],150);need(live and live.get('status')=='SEVEN_NODE_DUAL_GATEWAY_INVENTORY_VERIFIED','seven live node inventory gate failed')
        # Never construct a release against a stale local source or a mixed/unknown live fleet.
        if live.get('active_git_sha')==sha:
            return {'status':'TARGET_SHA_ALREADY_ACTIVE','git_sha':sha,'active_release_id':live['active_release_id'],'nodes_verified':len(live['nodes'])}
        need(live['active_git_sha']==v.expected_current_production_sha,'current production SHA changed')
        proof.verify_rolling_compatibility(json.loads(v.controller_proof.read_text()),live['active_git_sha'],sha)
        test_source,test_manifest,test_checksum,test_manifest_sha=verified_test_source(json.loads(v.controller_proof.read_text())['deployment'],sha)
        if v.from_private_ci:
            if test_manifest.get('frontend_included') is True:v.release_dir=test_source
            else:v.backend_release_dir=test_source
        if v.backend_release_dir:
            need(v.backend_release_dir.resolve()==test_source.resolve(),'backend artifact not the verified test release')
            out=artifact.assemble(v.backend_release_dir.resolve(),sha,BASE/'local-artifacts',BASE/'local-asset-cache');release=pathlib.Path(out['directory'])
        else:release=v.release_dir
        if release:
            rid,expected_checksums_sha,expected_manifest_sha=verify_release_provenance(release,None,sha,tree,test_source,test_manifest,test_checksum,test_manifest_sha)
            refresh()
            run(CODE/'publish.py',['--release-dir',str(release),'--expected-sha',sha],1200)
        else:
            s=stage.descriptor(json.loads((BASE/'last-stage.json').read_text()));need(s.get('mode')=='release' and s.get('git_sha')==sha,'staged release SHA mismatch');rid=s['release_id']
            local_release=test_source if test_manifest.get('frontend_included') is True else (BASE/'local-artifacts'/rid)
            rid,expected_checksums_sha,expected_manifest_sha=verify_release_provenance(local_release,rid,sha,tree,test_source,test_manifest,test_checksum,test_manifest_sha)
            staged=run(CODE/'publish.py',['--verify-staged'],240)
            verify_staged_nodes(staged,s,expected_checksums_sha,expected_manifest_sha)
            rt=BASE/'runtime-config-receipts'/(rid+'.json')
            if not rt.is_file():run(CODE/'prepare_release_runtime.py',['--release-id',rid,'--expected-sha',sha],500)
        s=json.loads((BASE/'last-stage.json').read_text());need(s.get('release_id')==rid and s.get('git_sha')==sha,'staged release identity changed')
        receipt={'release_id':rid,'git_sha':sha,'git_tree_sha':tree,'architecture':'dual_gateway','prior_release_id':live['active_release_id'],'prior_git_sha':live['active_git_sha'],'activation_requested':v.activate,'schema_down_executed':False,'cross_region_database_connections':False,'recorded_at_beijing':dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')}
        if not v.activate:
            receipt.update(status='RELEASE_PREPARED_PENDING_ACTIVATION',formal_business_services_started=False,database_migration_executed=False);return {'status':receipt['status'],'release_id':rid,'receipt':save(rid,receipt)}
        refresh()
        # All existing non-evidence node gates and independent staged artifact digests
        # must pass before any database migration or gate evidence provisioning.
        pre=run(ROLLOUT,['plan','--release-id',rid,'--expected-sha',sha],180);need(pre and pre.get('status')=='PLAN_VERIFIED','dual gateway node plans unavailable')
        verify_plan_staged_identity(pre,expected_checksums_sha,expected_manifest_sha)
        missing={'exact_sha_private_ci_verified','database_migration_verified','activation_authorized'}
        need(all(all(val is True for key,val in n['gate_checks'].items() if key not in missing) for n in pre['nodes'].values()),'non-evidence release gate blocked')
        db=run(CODE/'release_database.py',['--release-id',rid,'--expected-sha',sha],1800);need(db and db.get('status') in ('THREE_REGIONAL_DATABASES_ALREADY_CURRENT','THREE_REGIONAL_DATABASE_MIGRATIONS_VERIFIED'),'database release phase incomplete')
        receipt['database_status']=db['status']
        receipt['gate_evidence']=proof.provision(v.controller_proof,rid,sha,BASE/'database-release-receipts'/(rid+'.json'),v.authorization_scope)
        plan=run(ROLLOUT,['plan','--release-id',rid,'--expected-sha',sha],180);need(plan and plan.get('status')=='PLAN_VERIFIED' and plan.get('activation_allowed') is True,'seven node release gate blocked')
        verify_plan_staged_identity(plan,expected_checksums_sha,expected_manifest_sha)
        receipt['rollout_plan']=plan;receipt['status']='ROLLOUT_PENDING';save(rid,receipt)
        refresh()
        result=run(ROLLOUT,['apply','--release-id',rid,'--expected-sha',sha],3600);need(result and result.get('status')=='SEVEN_NODE_RELEASE_VERIFIED','seven node runtime verification incomplete')
        receipt.update(status='SEVEN_NODE_PRODUCTION_RELEASE_VERIFIED',rollout=result,formal_business_services_started=True);return {'status':receipt['status'],'release_id':rid,'receipt':save(rid,receipt)}

if __name__=='__main__':
    try:print(json.dumps(main(),sort_keys=True))
    except Exception as e:print(json.dumps({'status':'PRODUCTION_RELEASE_BLOCKED','reason':str(e) if isinstance(e,RuntimeError) else type(e).__name__,'schema_down_executed':False}));sys.exit(2)
