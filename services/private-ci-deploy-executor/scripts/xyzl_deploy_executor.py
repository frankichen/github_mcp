#!/usr/bin/env python3
"""Dedicated XYZL PM test deploy executor. Authenticated callback-driven, exact-main only.

Consumes only the XYZL fixed-contract queue. Source is a root-owned credential-free
CI bundle; no runtime GitHub auth, user-supplied host, arbitrary shell or branch.
"""

import os
import re
import stat
import subprocess
import time

import requests
from scripts import deploy_executor as base

REPOSITORY = 'frankichen/xyzl'
ENVIRONMENT = 'xyzl-pm-test'
SCOPE = 'fullstack'
SCRIPT = 'scripts/deploy_xyzl_pm_test.sh'
RELEASE_ROOT = '/opt/xyzl/releases'
BUNDLE = '/var/lib/mygithub12-xyzl-source/main.bundle'
WORKSPACES = '/home/xiaowu/work/private-deploy-cache/xyzl-workspaces'


def approved(row):
    return (row.get('repository') == REPOSITORY
            and row.get('environment') == ENVIRONMENT
            and row.get('requested_scope') == SCOPE
            and re.fullmatch(r'[0-9a-f]{40}', str(row.get('commit_sha', ''))) is not None
            and re.fullmatch(r'[A-Za-z0-9_-]{8,128}', str(row.get('private_ci_job_id', ''))) is not None
            and re.fullmatch(r'dep_[0-9a-f]{32}', str(row.get('deployment_id', ''))) is not None)


def _git(*args, cwd=None, timeout=60):
    proc=subprocess.run(['git',*map(str,args)], cwd=cwd,
                        capture_output=True,text=True,timeout=timeout,check=False)
    if proc.returncode:
        raise base.DeploymentSourceError('XYZL_BUNDLE_CHECKOUT_FAILED','CI source checkout failed')
    return proc.stdout.strip()


def _trusted_bundle(path):
    try:
        info=os.lstat(path)
        return stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not (info.st_mode & 0o022)
    except OSError:
        return False


def _bundle_main_sha():
    if not _trusted_bundle(BUNDLE):
        return None
    try: refs=_git('bundle','list-heads',BUNDLE,timeout=12).splitlines()
    except (base.DeploymentSourceError,subprocess.TimeoutExpired):return None
    if len(refs)!=1:
        return None
    parts=refs[0].split()
    if len(parts)!=2 or parts[1]!='refs/heads/main':
        return None
    return parts[0] if re.fullmatch('[a-f0-9]{40}',parts[0]) else None


def prepare_workspace(row, timeout=120):
    if not approved(row):
        raise base.DeploymentSourceError('XYZL_DEPLOY_IDENTITY_MISMATCH','fixed contract identity mismatch')
    sha=row['commit_sha']
    deadline=time.monotonic()+timeout
    while _bundle_main_sha()!=sha:
        if time.monotonic()>=deadline:
            raise base.DeploymentSourceError('XYZL_MAIN_BUNDLE_UNAVAILABLE',
                                             'trusted exact-main source is unavailable')
        time.sleep(2)
    os.makedirs(WORKSPACES,mode=0o700,exist_ok=True)
    workspace=os.path.join(WORKSPACES,row['deployment_id'])
    if os.path.lexists(workspace):
        raise base.DeploymentSourceError('XYZL_WORKSPACE_EXISTS','isolated workspace exists')
    _git('clone','--no-hardlinks','--branch','main','--',BUNDLE,workspace,timeout=90)
    head=_git('-C',workspace,'rev-parse','HEAD')
    branch=_git('-C',workspace,'branch','--show-current')
    dirty=_git('-C',workspace,'status','--porcelain')
    origin=_git('-C',workspace,'remote','get-url','origin')
    if head!=sha or branch!='main' or dirty or origin!=BUNDLE:
        raise base.DeploymentSourceError('XYZL_SOURCE_IDENTITY_MISMATCH',
                                         'main checkout identity does not match approval')
    return workspace


def release_evidence(text,expected_sha):
    lines=[line.strip() for line in text.splitlines() if line.startswith('release_id=')]
    if len(lines)!=1:
        return None
    values={}
    for item in lines[0].split():
        key,sep,value=item.partition('=')
        if not sep or key in values:return None
        values[key]=value
    if set(values)!={'release_id','git_sha','current','health','checksum','manifest'}:
        return None
    release_id=values['release_id']
    if not re.fullmatch(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{12}',release_id):
        return None
    if values['git_sha']!=expected_sha or not release_id.endswith(expected_sha[:12]):
        return None
    if values['current']!=RELEASE_ROOT+'/'+release_id:
        return None
    if any(values[key]!='passed' for key in ('health','checksum','manifest')):
        return None
    return release_id,values['current']


def execute(row):
    if not approved(row):return
    endpoint='/internal/deployments/'+row['deployment_id']
    base._callback(endpoint+'/progress',{'current_step':'preparing_workspace',
                                        'status':'running','message':'XYZL verified main bundle'})
    try:
        workspace=prepare_workspace(row)
        script=os.path.join(workspace,SCRIPT)
        if not os.path.isfile(script) or os.path.islink(script):
            raise base.DeploymentSourceError('XYZL_DEPLOY_SCRIPT_UNAVAILABLE',
                                             'reviewed exact-main script missing')
        base._callback(endpoint+'/progress',{'current_step':'building',
                                            'status':'running','message':'XYZL Go/Vue immutable artifacts'})
        proc=subprocess.run(['bash',script,'--yes','--expected-sha',row['commit_sha']],
                            cwd=workspace,
                            env={**os.environ,'XYZL_DEPLOY_FIXED_EXECUTOR':'registered',
                                 'XYZL_RELEASE_APPROVED_SHA':row['commit_sha'],
                                 'XYZL_RELEASE_APPROVED_CI_JOB':str(row.get('private_ci_job_id','')),
                                 'DEPLOYMENT_ID':row['deployment_id']},
                            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,
                            timeout=base.TIMEOUT_SECONDS,check=False)
        if proc.returncode:
            base._callback(endpoint+'/fail',{'exit_code':proc.returncode,
                                             'error_code':'XYZL_RELEASE_SCRIPT_FAILED',
                                             'error_message':'XYZL fixed release script failed'})
            return
        proof=release_evidence(proc.stdout[-32768:],row['commit_sha'])
        if proof is None:
            base._callback(endpoint+'/fail',{'exit_code':1,
                                             'error_code':'XYZL_RELEASE_EVIDENCE_INVALID',
                                             'error_message':'release checksum, SHA or health not certified'})
            return
        release_id,current=proof
        release={'release_id':release_id,'repository':REPOSITORY,
                 'environment':ENVIRONMENT,'git_sha':row['commit_sha'],
                 'current_git_sha':row['commit_sha'],'current_release_path':current,
                 'frontend_included':True,'manifest_verified':True,'checksum_verified':True,
                 'health_verified':True,'services_healthy':True,
                 'deployment_id':row['deployment_id'],'status':'passed'}
        base._callback(endpoint+'/complete',{'exit_code':0,
             'message':'XYZL PM test released and TLS health verified','release':release})
    except base.DeploymentSourceError as exc:
        base._callback(endpoint+'/fail',{'exit_code':1,'error_code':exc.code,
                                         'error_message':'exact source or contract validation failed'})
    except subprocess.TimeoutExpired:
        base._callback(endpoint+'/fail',{'exit_code':124,
                                         'error_code':'XYZL_RELEASE_TIMEOUT','error_message':'bounded release timed out'})
    except Exception as exc:
        base._callback(endpoint+'/fail',{'exit_code':1,
                                         'error_code':'XYZL_EXECUTOR_ERROR',
                                         'error_message':type(exc).__name__})


def main():
    while True:
        response=requests.get(base.CONTROLLER_URL+'/internal/deployments/assigned',
             headers={'X-Deployment-Callback-Key':base._key()},timeout=15)
        response.raise_for_status()
        for row in response.json().get('items',[]):
            if approved(row):execute(row)
        time.sleep(2)

if __name__=='__main__':
    main()
