#!/usr/bin/env python3
"""Install the exact, fixed SXT formal release code from controller main.
No network calls, secret provisioning, service restart or release activation.
"""
import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile

FILES = ('production_release.py','production_artifact.py','release_proof.py','dual_gateway_rollout.py','dual_gateway_node.py','prepare_release_runtime.py','runtime_config_node.py','release_gate.py','release_database.py','release_database_node.py','publish.py','stage.py','cn-resource-preflight.py','controller_client.py')
SOURCE = pathlib.Path('services/private-ci-deploy-executor/sxt_production_release')
INSTALL_ROOT = pathlib.Path('/opt/mygithub12-sxt-production-release')
COMMAND = pathlib.Path('/usr/local/bin/sxt-production-release')


def need(ok,msg):
    if not ok: raise RuntimeError(msg)


def sha256(data):return hashlib.sha256(data).hexdigest()


def atomic_file(path,data,mode):
    fd,tmp=tempfile.mkstemp(prefix='.sxt-release-',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,mode);os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def install(repo,commit,root=INSTALL_ROOT,command=COMMAND):
    need(re.fullmatch(r'[0-9a-f]{40}',commit),'exact controller source SHA required')
    need(subprocess.check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True,timeout=10).strip()==commit,'controller build HEAD mismatch')
    payload={}
    for name in FILES:
        path=repo/SOURCE/name;need(path.is_file() and not path.is_symlink(),'missing fixed release tool:'+name)
        content=path.read_bytes();tracked=subprocess.check_output(['git','-C',str(repo),'show',commit+':'+str(SOURCE/name)],timeout=15);need(content==tracked,'controller build source drift:'+name)
        compile(content,name,'exec');payload[name]=content
    manifest={'controller_git_sha':commit,'files':{n:sha256(data) for n,data in payload.items()}}
    root.mkdir(parents=True,exist_ok=True);need(not root.is_symlink() and root.stat().st_uid==os.geteuid() and root.stat().st_mode & 0o022==0,'unsafe fixed executor installation root')
    dest=root/commit
    if not dest.exists():
        with tempfile.TemporaryDirectory(prefix='.install-',dir=root) as tmp:
            staged=pathlib.Path(tmp)/'release';staged.mkdir(mode=0o755)
            for name,data in payload.items():atomic_file(staged/name,data,0o644)
            atomic_file(staged/'install-manifest.json',(json.dumps(manifest,sort_keys=True)+'\n').encode(),0o644)
            os.rename(staged,dest)
    need(dest.is_dir() and not dest.is_symlink() and dest.stat().st_uid==os.geteuid() and dest.stat().st_mode & 0o022==0,'unsafe installed release directory')
    need(json.loads((dest/'install-manifest.json').read_text())==manifest,'installed manifest conflict')
    for name,data in payload.items():
        p=dest/name;need(p.is_file() and not p.is_symlink() and p.stat().st_uid==os.geteuid() and p.stat().st_mode & 0o022==0 and sha256(p.read_bytes())==sha256(data),'installed tool bytes differ:'+name)
    current=root/'current';need(not current.exists() or current.is_symlink(),'current must be version link')
    tmp=root/('.current-'+str(os.getpid()));need(not tmp.exists() and not tmp.is_symlink(),'install link collision');tmp.symlink_to(commit);os.replace(tmp,current)
    command.parent.mkdir(parents=True,exist_ok=True)
    # The wrapper executes only the fixed installed kit, not a caller-provided script.
    data=('#!/bin/sh\nset -eu\nexec /usr/bin/python3 -B '+str(root/'current/production_release.py')+' "$@"\n').encode()
    atomic_file(command,data,0o755)
    need(current.resolve()==dest.resolve() and command.read_bytes()==data,'installation readback mismatch')
    return manifest


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--repo-root',required=True,type=pathlib.Path);p.add_argument('--expected-sha',required=True);a=p.parse_args();print(json.dumps(install(a.repo_root.resolve(),a.expected_sha),sort_keys=True))
if __name__=='__main__':main()
