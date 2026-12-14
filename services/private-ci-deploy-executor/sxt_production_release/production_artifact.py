#!/usr/bin/env python3
"""Assemble a complete immutable production candidate from a verified exact-main
backend build and locally built, content-addressed frontend assets. No SSH,
production credentials, deployment, or live configuration writes.
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile

CODE = pathlib.Path(__file__).resolve().parent
BASE = pathlib.Path('/home/xiaowu/lenshub-resources/infra-20261204/production-release')
sys.path.insert(0,str(CODE))
import stage
REPO = pathlib.Path('/home/xiaowu/work/private-deploy-cache/frankichen-sxt.git')
STATIC_INPUTS = ('h5','api/openapi','deploy/icon-assets','deploy/nginx/lenshub-test.conf','scripts/deploy_gongshi_test.sh','scripts/build_issue312_icon_catalog.py')
STATIC_PREFIXES = ('frontend/','deploy/icon-assets/','deploy/nginx/lenshub-test.conf')


def need(ok,msg):
    if not ok: raise RuntimeError(msg)


def git(*args):
    return subprocess.check_output(['git','-C',str(REPO),*args],timeout=45)


def source_identity(sha):
    need(stage.SHA.fullmatch(sha),'full SHA required')
    need(git('rev-parse','refs/heads/main').decode().strip()==sha,'source mirror main mismatch')
    return git('rev-parse',sha+'^{tree}').decode().strip()


def static_identity(sha):
    # Conservative: OpenAPI, build scripts, lockfiles, icons and all H5 source
    # are inputs. Do not reuse if any is changed (or build tools changed).
    data={'git_inputs':git('ls-tree',sha,'--',*STATIC_INPUTS).decode().splitlines(),'node':subprocess.check_output(['node','--version'],text=True,timeout=10).strip(),'npm':subprocess.check_output(['npm','--version'],text=True,timeout=10).strip()}
    need(len(data['git_inputs'])==len(STATIC_INPUTS),'static build input missing')
    return hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest(),data


def files(root):
    result={}
    for p in root.rglob('*'):
        need(not p.is_symlink() and (p.is_file() or p.is_dir()),'nonregular artifact entry')
        if p.is_file():
            name=p.relative_to(root).as_posix();stage.permitted(name,'release');result[name]=stage.sha(p)
    return result


def verify_backend(root,sha):
    m=json.loads((root/'release-manifest.json').read_text()); need(m.get('project')=='frankichen/sxt' and m.get('environment')=='public_test' and m.get('git_branch')=='main' and m.get('git_sha')==sha and m.get('dirty_worktree') is False,'backend manifest identity mismatch')
    need(m.get('frontend_included') is False,'backend-only input required; use fullstack artifact directly when already complete')
    actual=files(root); expected={}
    for line in (root/'checksums.sha256').read_text().splitlines():
        h,name=line.split('  ',1); need(name not in expected and stage.HEX.fullmatch(h),'invalid backend checksum manifest'); expected[name]=h
    checksum=actual.pop('checksums.sha256'); need(actual==expected,'backend checksum coverage mismatch'); need(stage.REQUIRED<=actual.keys(),'required backend files missing')
    return m,checksum,actual


def static_files(root):
    actual=files(root)
    need(actual and all(n.startswith(STATIC_PREFIXES) for n in actual),'unexpected static cache file')
    required=['frontend/html/index.html','frontend/html/admin/index.html','frontend/html/newadmin/index.html','frontend/html/newadmin-react/index.html','frontend/html/storage-mall/index.html','frontend/html/openapi/app.yaml','frontend/html/openapi/admin.yaml','frontend/html/icon-assets/lucide/1.53.0/issue312/catalog.json','deploy/nginx/lenshub-test.conf']
    need(all(n in actual for n in required),'incomplete frontend assets');return actual


def verify_export(source,sha):
    # Verify every archived tracked input against the immutable Git object.
    raw=git('ls-tree','-r','-z',sha,'--',*STATIC_INPUTS)
    for record in raw.split(b'\0'):
        if not record: continue
        meta,name=record.split(b'\t',1); mode,kind,blob=meta.split();p=source/name.decode()
        need(kind==b'blob' and mode in (b'100644',b'100755') and p.is_file() and not p.is_symlink(),'unexpected exported input')
        content=p.read_bytes();actual=hashlib.sha1(b'blob '+str(len(content)).encode()+b'\0'+content).hexdigest()
        need(actual==blob.decode(),'source export differs from exact git input:'+name.decode())


def cache_read(cache,key,identity):
    p=cache/key; m=json.loads((p/'receipt.json').read_text()); need(m.get('key')==key and m.get('inputs')==identity,'static cache provenance mismatch'); actual=static_files(p/'assets');need(actual==m.get('files'),'static cache checksum mismatch');return p/'assets',m


def register_verified_build(cache,sha,source,assets):
    # Called only after build_frontend_assets has actually exited successfully.
    verify_export(source,sha); key,identity=static_identity(sha); actual=static_files(assets)
    for n,h in actual.items():
        if n.startswith('frontend/html/openapi/'):
            path='api/'+n.removeprefix('frontend/html/');need(hashlib.sha256(git('show',sha+':'+path)).hexdigest()==h,'OpenAPI build output mismatch')
    cache.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (cache/'cache.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if (cache/key).exists():return cache_read(cache,key,identity)
        with tempfile.TemporaryDirectory(prefix='.cache-build-',dir=cache) as tmp:
            out=pathlib.Path(tmp)/'entry';out.mkdir();shutil.copytree(assets,out/'assets');m={'key':key,'inputs':identity,'built_from_git_sha':sha,'built_from_tree_sha':git('rev-parse',sha+'^{tree}').decode().strip(),'files':actual,'built_at_utc':dt.datetime.now(dt.timezone.utc).isoformat(),'source':'local exact repository build_frontend_assets success'};(out/'receipt.json').write_text(json.dumps(m,sort_keys=True)+'\n');need(static_files(out/'assets')==actual,'cache copy mismatch');os.rename(out,cache/key)
    return cache_read(cache,key,identity)


def build_assets(cache,sha):
    key,identity=static_identity(sha)
    if (cache/key).exists():return cache_read(cache,key,identity)
    cache.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='frontend-build-',dir=cache) as temp:
        w=pathlib.Path(temp);source=w/'source';source.mkdir();out=w/'assets';out.mkdir()
        with (w/'source.tar').open('wb') as fp:subprocess.run(['git','-C',str(REPO),'archive',sha,*STATIC_INPUTS],stdout=fp,check=True,timeout=90)
        with tarfile.open(w/'source.tar') as tf:tf.extractall(source,filter='data')
        verify_export(source,sha);script=(source/'scripts/deploy_gongshi_test.sh').read_bytes();need(script.rstrip().endswith(b'main "$@"'),'unsupported repository build script entrypoint');functions=w/'asset-functions.sh';functions.write_bytes(script.rstrip().rsplit(b'\n',1)[0]+b'\n')
        env=dict(os.environ,ASSET_SOURCE=str(source),ASSET_OUTPUT=str(out),ASSET_FUNCTIONS=str(functions))
        subprocess.run(['bash','-c','set -euo pipefail; source "$ASSET_FUNCTIONS"; ROOT_DIR="$ASSET_SOURCE"; LOCAL_RELEASE_DIR="$ASSET_OUTPUT"; WITH_FRONTEND=1; build_frontend_assets'],env=env,check=True,timeout=1800)
        return register_verified_build(cache,sha,source,out)


def assembled_manifest(backend_manifest, rid, tree, backend_checksum, receipt):
    """Only assembly-owned metadata may differ from the tested backend manifest."""
    result = dict(backend_manifest)
    result.update(
        release_id=rid,
        frontend_included=True,
        frontend_reason='Exact local static input cache; all assets checksum verified',
        staging_environment='production',
        activation_allowed=False,
        restart_services='api worker scheduler web',
        assembly_provenance={
            'git_tree_sha': tree,
            'backend_build_release_id': backend_manifest['release_id'],
            'backend_checksum_manifest_sha256': backend_checksum,
            'static_cache_key': receipt['key'],
            'static_built_from_git_sha': receipt['built_from_git_sha'],
            'static_files_verified': len(receipt['files']),
        },
        operator_note='Fullstack production candidate assembled from exact main backend and local exact static inputs; no runtime configuration included',
    )
    return result


def verify_assembled(backend, assembled, sha, cache, expected_backend_checksum):
    """Read-only validation of an assembled package against independent inputs.

    expected_backend_checksum must come from the verified test release, not
    the candidate's provenance fields. Self-consistent candidate checksums
    alone do not prove that the candidate contains the tested bytes.
    """
    need(backend.is_dir() and not backend.is_symlink(),
         'backend artifact directory invalid')
    need(assembled.is_dir() and not assembled.is_symlink(),
         'assembled artifact directory invalid')
    bm, backend_checksum, backend_files = verify_backend(backend, sha)
    need(backend_checksum == expected_backend_checksum,
         'tested backend checksum identity mismatch')
    key, identity = static_identity(sha)
    _, receipt = cache_read(cache, key, identity)
    m = json.loads((assembled/'release-manifest.json').read_text())
    rid = m.get('release_id', '')
    need(stage.RELEASE.fullmatch(rid) and rid.endswith(sha[:12]),
         'assembled release identity mismatch')
    expected_manifest = assembled_manifest(
        bm, rid, git('rev-parse', sha+'^{tree}').decode().strip(), backend_checksum, receipt)
    need(m.get('assembly_provenance') == expected_manifest['assembly_provenance'],
         'assembled provenance mismatch')
    need(m == expected_manifest, 'assembled release metadata mismatch')
    expected = dict(backend_files)
    expected.pop('release-manifest.json')
    for name, value in receipt['files'].items():
        need(name not in expected, 'static/backend artifact overlap:'+name)
        expected[name] = value
    n = stage.verify_tree(assembled, {'mode':'release','release_id':rid,'git_sha':sha})
    actual = files(assembled)
    actual.pop('release-manifest.json')
    actual.pop('checksums.sha256')
    need(actual == expected, 'assembled content differs from verified inputs')
    return n


def assemble(backend,sha,output,cache):
    tree=source_identity(sha);m,backend_checksum,backend_files=verify_backend(backend,sha);assets,receipt=build_assets(cache,sha)
    # Refresh the source gate just before assembly. A current remote-main check
    # is also mandatory in the caller's MyGithut12-controlled release workflow.
    need(source_identity(sha)==tree,'main changed during build')
    output.mkdir(mode=0o700,parents=True,exist_ok=True); rid=dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d-%H%M%S')+'-'+sha[:12];dest=output/rid
    need(not dest.exists(),'release identity collision')
    with tempfile.TemporaryDirectory(prefix='.assemble-',dir=output) as temp:
        out=pathlib.Path(temp)/rid;shutil.copytree(backend,out);(out/'checksums.sha256').unlink()
        for n,h in receipt['files'].items():
            target=out/n;need(not target.exists(),'static/backend artifact overlap:'+n);target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(assets/n,target);need(stage.sha(target)==h,'static copy mismatch')
        m = assembled_manifest(m, rid, tree, backend_checksum, receipt)
        (out/'release-manifest.json').write_text(json.dumps(m,ensure_ascii=False,indent=2)+'\n')
        actual=files(out);need(all(actual[n]==h for n,h in backend_files.items() if n!='release-manifest.json'),'backend bytes changed during assembly');(out/'checksums.sha256').write_text(''.join(f'{h}  {n}\n' for n,h in sorted(actual.items())))
        n=verify_assembled(backend,out,sha,cache,backend_checksum);os.rename(out,dest)
    return {'status':'FULLSTACK_ARTIFACT_VERIFIED','release_id':rid,'git_sha':sha,'git_tree_sha':tree,'directory':str(dest),'files_verified':n,'static_files_verified':len(receipt['files']),'checksums_sha256':stage.sha(dest/'checksums.sha256'),'static_cache_key':receipt['key']}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--backend-release-dir',type=pathlib.Path,required=True);p.add_argument('--expected-sha',required=True);p.add_argument('--output-root',type=pathlib.Path,default=BASE/'local-artifacts');p.add_argument('--cache-root',type=pathlib.Path,default=BASE/'local-asset-cache');a=p.parse_args();print(json.dumps(assemble(a.backend_release_dir.resolve(),a.expected_sha,a.output_root,a.cache_root),sort_keys=True))
if __name__=='__main__':main()
