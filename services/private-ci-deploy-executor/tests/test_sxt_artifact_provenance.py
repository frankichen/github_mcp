"""Pure artifact verification tests using a synthetic file-tree fixture.
No executable fixture is run; no real release or service is changed.
"""
import json,pathlib,tempfile,unittest,sys
package = pathlib.Path(__file__).resolve().parents[1]/'sxt_production_release'
if package.is_dir():sys.path.insert(0,str(package))
from unittest.mock import patch
import production_artifact as a
import stage
SHA='a'*40; TREE='b'*40; RID='20261214-010101-'+SHA[:12]; TEST_RID='20261214-010000-'+SHA[:12]
STATIC_REQUIRED=('frontend/html/index.html','frontend/html/admin/index.html','frontend/html/newadmin/index.html','frontend/html/newadmin-react/index.html','frontend/html/storage-mall/index.html','frontend/html/openapi/app.yaml','frontend/html/openapi/admin.yaml','frontend/html/icon-assets/lucide/1.53.0/issue312/catalog.json','deploy/nginx/lenshub-test.conf')

def write(root,name,content):
    p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(content)
    if name.startswith('bin/'):p.chmod(0o755)

def seal(root):
    files=a.files(root);files.pop('checksums.sha256',None)
    write(root,'checksums.sha256',''.join(f'{h}  {n}\n' for n,h in sorted(files.items())).encode())
    return stage.sha(root/'checksums.sha256')

class ArtifactProvenance(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=pathlib.Path(self.temp.name);self.backend=self.root/'backend';self.backend.mkdir();self.full=self.root/'assembled';self.full.mkdir();self.cache=self.root/'cache';entry=self.cache/'key';self.assets=entry/'assets';self.assets.mkdir(parents=True)
        m={'project':'frankichen/sxt','environment':'public_test','git_branch':'main','git_sha':SHA,'release_id':TEST_RID,'dirty_worktree':False,'frontend_included':False}
        write(self.backend,'release-manifest.json',json.dumps(m).encode())
        for name in sorted(stage.REQUIRED-{'release-manifest.json','notification-dnd-capability.sha256'}):write(self.backend,name,('fixture '+name).encode())
        write(self.backend,'db/migrations/000001_fixture.sql',b'-- test fixture')
        dnd='NOTIFICATION-PREF-DND-20261010-R3-P1\n'+''.join(stage.sha(self.backend/n)+'  '+n+'\n' for n in ('bin/lenshub-api','bin/lenshub-worker'));write(self.backend,'notification-dnd-capability.sha256',dnd.encode());self.ck=seal(self.backend)
        for name in STATIC_REQUIRED:write(self.assets,name,('static fixture '+name).encode())
        receipt={'key':'key','inputs':{'fixture':True},'files':a.files(self.assets),'built_from_git_sha':SHA};write(entry,'receipt.json',json.dumps(receipt).encode())
        import shutil
        shutil.copytree(self.backend,self.full,dirs_exist_ok=True);shutil.copytree(self.assets,self.full,dirs_exist_ok=True)
        m=a.assembled_manifest(m,RID,TREE,self.ck,receipt);write(self.full,'release-manifest.json',json.dumps(m).encode());seal(self.full)
        self.identity=patch.object(a,'static_identity',return_value=('key',{'fixture':True}));self.identity.start();self.addCleanup(self.identity.stop)
        self.git=patch.object(a,'git',return_value=(TREE+'\n').encode());self.git.start();self.addCleanup(self.git.stop)
    def verify(self,expected=None):return a.verify_assembled(self.backend,self.full,SHA,self.cache,expected or self.ck)
    def test_exact_verified_inputs_pass(self):self.assertGreater(self.verify(),0)
    def test_independent_backend_checksum_mismatch_rejected(self):
        with self.assertRaisesRegex(RuntimeError,'tested backend checksum'):self.verify('0'*64)
    def test_backend_change_rejected_even_with_valid_package_checksums(self):
        write(self.full,'bin/lenshub-scheduler',b'changed fixture');seal(self.full)
        with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):self.verify()
    def test_static_change_rejected_even_with_valid_package_checksums(self):
        write(self.full,'frontend/html/index.html',b'changed static fixture');seal(self.full)
        with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):self.verify()
    def test_unexpected_extra_file_rejected(self):
        write(self.full,'frontend/html/extra-fixture.html',b'extra fixture');seal(self.full)
        with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):self.verify()
    def test_provenance_change_rejected(self):
        p=self.full/'release-manifest.json';m=json.loads(p.read_text());m['assembly_provenance']['static_cache_key']='wrong';p.write_text(json.dumps(m));seal(self.full)
        with self.assertRaisesRegex(RuntimeError,'assembled provenance mismatch'):self.verify()

    def test_metadata_change_rejected_even_with_valid_checksums(self):
        p=self.full/'release-manifest.json';m=json.loads(p.read_text());m['restart_services']='api';p.write_text(json.dumps(m));seal(self.full)
        with self.assertRaisesRegex(RuntimeError,'assembled release metadata mismatch'):self.verify()
    def test_missing_static_file_rejected(self):
        (self.full/'frontend/html/index.html').unlink();seal(self.full)
        with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):self.verify()

if __name__=='__main__':unittest.main(verbosity=2)
