#!/usr/bin/env python3
"""Export only the trusted, exact private-CI XYZL main as a credential-free Git bundle.

This root-owned process has no GitHub networking or credentials. The origin
identity is an audit of an existing CI mirror, never a request to fetch it.
"""

import fcntl
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

SOURCE=Path('/srv/private-ci/cache/git/frankichen-xyzl.git')
DESTINATION=Path('/var/lib/mygithub12-xyzl-source')
BUNDLE=DESTINATION/'main.bundle'
AUTHORITATIVE_URL='https://github.com/frankichen/xyzl.git'
SHA=re.compile(r'[a-f0-9]{40}\Z')


def _git(*args,timeout=75):
    p=subprocess.run(['git','-c','safe.directory='+str(SOURCE),*map(str,args)],
                     capture_output=True,text=True,timeout=timeout,check=False)
    if p.returncode:
        raise RuntimeError('XYZL_VERIFIED_SOURCE_OPERATION_FAILED')
    return p.stdout.strip()


def source_main_sha(source=SOURCE):
    if source.is_symlink() or not source.is_dir() or not (source/'objects').is_dir():
        raise ValueError('XYZL_VERIFIED_SOURCE_UNAVAILABLE')
    if _git('--git-dir='+str(source),'remote','get-url','origin')!=AUTHORITATIVE_URL:
        raise ValueError('XYZL_SOURCE_ORIGIN_MISMATCH')
    sha=_git('--git-dir='+str(source),'rev-parse','--verify','refs/heads/main')
    if SHA.fullmatch(sha) is None:
        raise ValueError('XYZL_SOURCE_MAIN_SHA_INVALID')
    if _git('--git-dir='+str(source),'cat-file','-t',sha)!='commit':
        raise ValueError('XYZL_SOURCE_MAIN_NOT_COMMIT')
    return sha


def bundle_main_sha(path):
    if path.is_symlink() or not path.is_file():
        return None
    try:lines=_git('bundle','list-heads',str(path),timeout=15).splitlines()
    except (RuntimeError,subprocess.TimeoutExpired):return None
    if len(lines)!=1:return None
    parts=lines[0].split()
    return parts[0] if len(parts)==2 and parts[1]=='refs/heads/main' and SHA.fullmatch(parts[0]) else None


def create_checked_bundle(source,destination):
    expected=source_main_sha(source)
    _git('--git-dir='+str(source),'bundle','create',str(destination),'refs/heads/main',timeout=90)
    if bundle_main_sha(destination)!=expected:
        raise ValueError('XYZL_BUNDLE_MAIN_SHA_MISMATCH')
    return expected


def main():
    if os.geteuid()!=0:
        raise SystemExit('XYZL_EXPORT_ROOT_REQUIRED')
    group=pwd.getpwnam('xiaowu').pw_gid
    DESTINATION.mkdir(mode=0o750,parents=True,exist_ok=True)
    if DESTINATION.is_symlink() or not stat.S_ISDIR(DESTINATION.lstat().st_mode):
        raise SystemExit('XYZL_EXPORT_DESTINATION_UNSAFE')
    os.chown(DESTINATION,0,group)
    os.chmod(DESTINATION,0o750)
    with (DESTINATION/'.export.lock').open('a+b') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX)
        sha=source_main_sha()
        if bundle_main_sha(BUNDLE)==sha and BUNDLE.stat().st_uid==0 and BUNDLE.stat().st_gid==group:
            print('XYZL_CI_BUNDLE=already_current')
            return
        scratch=Path(tempfile.mkdtemp(prefix='.xyzl-source-',dir=DESTINATION))
        try:
            candidate=scratch/'main.bundle'
            if create_checked_bundle(SOURCE,candidate)!=sha:
                raise ValueError('XYZL_SOURCE_CHANGED_DURING_BUNDLE_EXPORT')
            os.chown(candidate,0,group)
            os.chmod(candidate,0o640)
            os.replace(candidate,BUNDLE)
        finally:
            shutil.rmtree(scratch,ignore_errors=True)
        print('XYZL_CI_BUNDLE=verified')

if __name__=='__main__':main()
