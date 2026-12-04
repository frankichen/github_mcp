"""XYZL executor must never process other repositories or fabricate release proof."""
from scripts import xyzl_deploy_executor as executor

SHA='a'*40
ID='20261203-190000-'+SHA[:12]
ROW={'repository':'frankichen/xyzl','environment':'xyzl-pm-test','requested_scope':'fullstack',
     'commit_sha':SHA,'private_ci_job_id':'synthetic-ci-job-12345678','deployment_id':'dep_'+'f'*32}
PROOF=(f'release_id={ID} git_sha={SHA} current=/opt/xyzl/releases/{ID} '
       'health=passed checksum=passed manifest=passed')

def test_exact_identity_scope():
    assert executor.approved(ROW)
    for key,value in (('repository','frankichen/sxt'),('environment','gongshi-test'),
                      ('requested_scope','reports'),('commit_sha','short'),('deployment_id','bad')):
        assert not executor.approved({**ROW,key:value})

def test_release_receipt_bound_to_exact_commit_and_health():
    assert executor.release_evidence(PROOF,SHA)==(ID,f'/opt/xyzl/releases/{ID}')
    for value in (PROOF.replace('health=passed','health=failed'),
                  PROOF.replace('git_sha='+SHA,'git_sha='+'b'*40),
                  PROOF.replace('current=/opt/xyzl','current=/opt/wrong'),
                  PROOF+'\n'+PROOF):
        assert executor.release_evidence(value,SHA) is None

def test_unrelated_queue_is_noop(monkeypatch):
    monkeypatch.setattr(executor.base,'_callback',lambda *args:(_ for _ in ()).throw(AssertionError('unexpected callback')))
    executor.execute({**ROW,'repository':'frankichen/sxt'})

def test_no_ci_bundle_is_fail_closed(monkeypatch,tmp_path):
    monkeypatch.setattr(executor,'BUNDLE',str(tmp_path/'missing.bundle'))
    monkeypatch.setattr(executor,'_trusted_bundle',lambda path:False)
    assert executor._bundle_main_sha() is None
