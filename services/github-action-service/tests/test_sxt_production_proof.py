from types import SimpleNamespace
from unittest.mock import patch
import copy
from app import sxt_production_proof as p

SHA='a'*40; TREE='b'*40; JOB='job'; RELEASE='20261214-010101-'+SHA[:12]

def data():
    return dict(job={'repository':p.REPOSITORY,'branch':'main','commit_sha':SHA,'profile':'repo-auto-check','status':'passed','exit_code':0,'cancel_requested':False},req={'repository':p.REPOSITORY,'branch':'main','commit_sha':SHA,'tree_sha':TREE,'profile':'repo-auto-check','worker_job_id':JOB,'phase':'terminal','status':'passed','request_id':'request'},att={'ok':True,'reusable':True,'attestation':{'private_ci_job_id':JOB,'tested_commit_sha':SHA,'tested_tree_sha':TREE,'attestation_id':'a'}},steps={'steps':[{'step_name':'go:.:'+x,'status':'passed','exit_code':0} for x in p.CRITICAL]},workers=[{'worker_id':'w','online':True,'status':'idle','current_job':None}],status={'ok':True,'status':{'source':'verified_release_registry','current_git_sha':SHA,'current_release_id':RELEASE,'releases':[{'is_current':True,'git_sha':SHA,'release_id':RELEASE,'manifest_verified':True,'checksum_verified':True,'health_verified':True,'services_healthy':True,'deployment_id':'deployment'}]}},deployment={'deployment':{'deployment_id':'deployment','repository':p.REPOSITORY,'environment':p.ENVIRONMENT,'commit_sha':SHA,'current_git_sha':SHA,'current_release_id':RELEASE,'private_ci_job_id':JOB,'status':'passed','exit_code':0,'rollback_attempted':False}})

def collect(d,main_sha=SHA):
    main=SimpleNamespace(sha=main_sha,commit=SimpleNamespace(tree=SimpleNamespace(sha=TREE)))
    repo=SimpleNamespace(get_branch=lambda n:SimpleNamespace(commit=main))
    with patch.object(p,'is_private_ci_enabled',return_value=True),patch.object(p,'_get_gh',return_value=SimpleNamespace(get_repo=lambda r:repo)),patch.object(p,'get_job',return_value=d['job']),patch.object(p,'get_ci_request_by_worker_job_id',return_value=d['req']),patch.object(p,'find_reusable_attestation_for_job',return_value=d['att']),patch.object(p,'build_private_ci_job_response',return_value=d['steps']),patch.object(p,'get_steps',return_value=[]),patch.object(p,'get_workers',return_value=d['workers']),patch.object(p,'get_test_environment_status',return_value=d['status']),patch.object(p,'get_test_deployment',return_value=d['deployment']):
        return p.collect_sxt_production_proof(SHA,JOB)

def test_exact_controller_evidence():
    r=collect(data());assert r['ok'];assert r['proof']['ci']['tree_sha']==TREE;assert r['proof']['deployment']['current_release_id']==RELEASE;assert 'rolling_compatibility' not in r['proof']

def test_fail_closed_for_stale_main_and_unverified_dependencies():
    assert collect(data(),'c'*40)['error']['code']=='COMMIT_NOT_CURRENT_MAIN'
    cases=[('job','superseded_by_job_id','other','EXACT_MAIN_CI_NOT_PASSED'),('req','status','running','CI_REQUEST_NOT_EXACT_TERMINAL'),('att','reusable',False,'CI_ATTESTATION_NOT_REUSABLE')]
    for key,field,value,reason in cases:
        d=data();d[key][field]=value;assert collect(d)['error']['code']==reason
    d=data();d['steps']['steps'][0]['status']='skipped';assert collect(d)['error']['code']=='CI_CRITICAL_STEP_NOT_PASSED'
    d=data();d['workers'][0]['current_job']='other';assert collect(d)['error']['code']=='PRIVATE_CI_WORKERS_NOT_IDLE'
    d=data();d['status']['status']['releases'][0]['services_healthy']=False;assert collect(d)['error']['code']=='EXACT_TEST_RUNTIME_NOT_VERIFIED'
    d=data();d['deployment']['deployment']['private_ci_job_id']='other';assert collect(d)['error']['code']=='EXACT_TEST_DEPLOYMENT_NOT_VERIFIED'

def test_authenticated_route_only_accepts_exact_ids():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pydantic import SecretStr
    from app.routers import deployments
    app=FastAPI();app.include_router(deployments.router)
    with patch.object(deployments.settings,'DEPLOY_CALLBACK_API_KEY',SecretStr('fixture-only-callback-key')),patch.object(p,'collect_sxt_production_proof',return_value={'ok':True,'proof':{'fixture':True}}) as get:
        c=TestClient(app);url='/internal/deployments/sxt-production-proof';body={'commit_sha':SHA,'private_ci_job_id':JOB}
        assert c.post(url,json=body).status_code==401;get.assert_not_called()
        headers={'X-Deployment-Callback-Key':'fixture-only-callback-key'}
        assert c.post(url,json={**body,'proof':{}},headers=headers).status_code==422;get.assert_not_called()
        assert c.post(url,json=body,headers=headers).json()=={'ok':True,'proof':{'fixture':True}};get.assert_called_once_with(SHA,JOB)
