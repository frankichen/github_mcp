"""Read-only evidence for the fixed SXT formal release executor.
No queued deployment, caller-provided evidence, arbitrary host or command.
"""
from datetime import datetime, timezone

from app.attestation_registry import find_reusable_attestation_for_job
from app.ci_database import get_job, get_steps, get_workers
from app.ci_mcp import build_private_ci_job_response
from app.ci_request_store import get_ci_request_by_worker_job_id
from app.deployment_service import get_test_deployment, get_test_environment_status
from app.github_utils import SHA_RE, _get_gh
from app.ci_repository_config import is_private_ci_enabled

REPOSITORY = 'frankichen/sxt'
ENVIRONMENT = 'gongshi-test'
CRITICAL = {'prepare_cache','version','env','mod_download','migrate','gofmt','govet','gotest','gobuild','ai-integrity'}


def _blocked(code):
    return {'ok': False, 'error': {'code': code, 'message': 'SXT production release proof unavailable'}}


def collect_sxt_production_proof(sha, job_id):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or not isinstance(job_id,str) or not job_id or len(job_id)>128:
        return _blocked('INVALID_EXACT_MAIN_OR_JOB')
    if not is_private_ci_enabled(REPOSITORY):
        return _blocked('PRIVATE_CI_NOT_ALLOWED')
    try:
        repo = _get_gh().get_repo(REPOSITORY)
        main = repo.get_branch('main').commit
        if main.sha != sha:
            return _blocked('COMMIT_NOT_CURRENT_MAIN')
        tree = main.commit.tree.sha
        job = get_job(job_id) or {}; req = get_ci_request_by_worker_job_id(job_id) or {}
        if (job.get('repository'), job.get('branch'), job.get('commit_sha'), job.get('profile'), job.get('status'), job.get('exit_code')) != (REPOSITORY,'main',sha,'repo-auto-check','passed',0) or job.get('superseded_by_job_id') or job.get('cancel_requested'):
            return _blocked('EXACT_MAIN_CI_NOT_PASSED')
        if (req.get('repository'),req.get('branch'),req.get('commit_sha'),req.get('tree_sha'),req.get('profile'),req.get('worker_job_id'),req.get('phase'),req.get('status')) != (REPOSITORY,'main',sha,tree,'repo-auto-check',job_id,'terminal','passed'):
            return _blocked('CI_REQUEST_NOT_EXACT_TERMINAL')
        a = find_reusable_attestation_for_job(job_id)
        at = a.get('attestation') or {}
        if not (a.get('ok') and a.get('reusable') and at.get('private_ci_job_id')==job_id and at.get('tested_commit_sha')==sha and at.get('tested_tree_sha')==tree and at.get('attestation_id')):
            return _blocked('CI_ATTESTATION_NOT_REUSABLE')
        response = build_private_ci_job_response(job,get_steps(job_id),'full')
        steps = [{k:s.get(k) for k in ('step_name','status','exit_code')} for s in response.get('steps',[])]
        if not CRITICAL<={str(s['step_name']).split(':')[-1] for s in steps} or not all(s['status']=='passed' and s['exit_code']==0 for s in steps):
            return _blocked('CI_CRITICAL_STEP_NOT_PASSED')
        workers = [{k:w.get(k) for k in ('worker_id','online','status','current_job')} for w in get_workers()]
        if not workers or not all(w['online'] is True and w['status']=='idle' and w['current_job'] is None for w in workers):
            return _blocked('PRIVATE_CI_WORKERS_NOT_IDLE')
        status = get_test_environment_status(REPOSITORY,ENVIRONMENT)
        s = status.get('status') or {}; current = next((r for r in s.get('releases',[]) if r.get('is_current')),None) or {}
        if not (status.get('ok') and s.get('source')=='verified_release_registry' and s.get('current_git_sha')==sha and current.get('git_sha')==sha and current.get('release_id')==s.get('current_release_id') and all(current.get(k) is True for k in ('manifest_verified','checksum_verified','health_verified','services_healthy')) and current.get('deployment_id')):
            return _blocked('EXACT_TEST_RUNTIME_NOT_VERIFIED')
        d = (get_test_deployment(current['deployment_id']).get('deployment') or {})
        if (d.get('repository'),d.get('environment'),d.get('commit_sha'),d.get('current_git_sha'),d.get('current_release_id'),d.get('private_ci_job_id'),d.get('status'),d.get('exit_code'),d.get('rollback_attempted')) != (REPOSITORY,ENVIRONMENT,sha,sha,current['release_id'],job_id,'passed',0,False):
            return _blocked('EXACT_TEST_DEPLOYMENT_NOT_VERIFIED')
        # Verify current main again after all reads; no cached branch or caller JSON may authorize.
        if repo.get_branch('main').commit.sha != sha:
            return _blocked('COMMIT_NOT_CURRENT_MAIN')
        return {'ok': True, 'proof': {'schema':'mygithub12-exact-main-release-proof-v1','repository':REPOSITORY,'main_sha':sha,'observed_at_utc':datetime.now(timezone.utc).isoformat(),'ci':{'request_id':req['request_id'],'job_id':job_id,'repository':REPOSITORY,'branch':'main','commit_sha':sha,'tree_sha':tree,'profile':'repo-auto-check','status':'passed','exit_code':0,'terminal':True,'cancel_requested':False,'superseded_by_job_id':None,'attestation_available':True,'attestation_id':at['attestation_id']},'steps':steps,'workers':workers,'deployment':{k:d.get(k) for k in ('deployment_id','repository','environment','commit_sha','current_git_sha','current_release_id','private_ci_job_id','status','exit_code','rollback_attempted')},'test_environment':{'source':s['source'],'current_git_sha':sha,'current_release_id':current['release_id'],**{k:current[k] for k in ('manifest_verified','checksum_verified','health_verified','services_healthy')}}}}
    except Exception:
        # Never emit GitHub credentials, server exception payload, or internal DB content.
        return _blocked('CONTROLLER_EVIDENCE_UNAVAILABLE')
