import copy
import datetime as dt
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'sxt_production_release'))
import dual_gateway_node as n
import dual_gateway_rollout as o
import release_proof as p
import production_artifact as a
import production_release as r
import stage
import prepare_release_runtime as runtime

SHA='a'*40; TREE='b'*40; RID='20261214-010101-'+SHA[:12]

def controller():
    return {'schema':'mygithub12-exact-main-release-proof-v1','repository':'frankichen/sxt','main_sha':SHA,'observed_at_utc':dt.datetime.now(dt.timezone.utc).isoformat(),'ci':{'repository':'frankichen/sxt','branch':'main','commit_sha':SHA,'tree_sha':TREE,'profile':'repo-auto-check','status':'passed','exit_code':0,'terminal':True,'cancel_requested':False,'job_id':'job','request_id':'request','attestation_available':True,'attestation_id':'attestation'},'steps':[{'step_name':'go:.:'+x,'status':'passed','exit_code':0} for x in p.CRITICAL],'workers':[{'online':True,'status':'idle','current_job':None}],'deployment':{'repository':'frankichen/sxt','environment':'gongshi-test','commit_sha':SHA,'current_git_sha':SHA,'private_ci_job_id':'job','status':'passed','exit_code':0,'rollback_attempted':False,'deployment_id':'deployment','current_release_id':'test-release'},'test_environment':{'source':'verified_release_registry','current_git_sha':SHA,'current_release_id':'test-release','manifest_verified':True,'checksum_verified':True,'health_verified':True,'services_healthy':True}}

class ReleaseChecks(unittest.TestCase):
    def test_test_gateway_changes_do_not_block_production_runtime(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            repo=pathlib.Path(d)
            def git(*args):
                return subprocess.check_output(['git','-C',str(repo),*args],stderr=subprocess.DEVNULL,text=True).strip()
            def commit(path,content):
                file=repo/path;file.parent.mkdir(parents=True,exist_ok=True);file.write_text(content)
                git('add',path);git('-c','user.name=QA','-c','user.email=qa@example.invalid','commit','-m',path)
                return git('rev-parse','HEAD')
            git('init','-b','main')
            gateway='deploy/nginx/lenshub-gateway-bluegreen.conf'
            web='deploy/nginx/lenshub-test.conf'
            compose='deploy/compose/lenshub.yml'
            commit(gateway,'test gateway v1');commit(web,'static web v1');base=commit(compose,'compose v1')
            gateway_changed=commit(gateway,'test gateway forwards legacy requests to production')
            web_changed=commit(web,'static web v2')
            compose_changed=commit(compose,'compose v2')
            with patch.object(runtime,'SOURCE_REPO',repo):
                self.assertEqual(runtime.verify_source(base,gateway_changed),[])
                with self.assertRaisesRegex(RuntimeError,'deploy/nginx/lenshub-test.conf'):
                    runtime.verify_source(gateway_changed,web_changed)
                with self.assertRaisesRegex(RuntimeError,'deploy/compose/lenshub.yml'):
                    runtime.verify_source(web_changed,compose_changed)
    def test_route_parsing_requires_paired_ports(self):
        for s in n.PORTS:self.assertEqual(n.parse_route(n.route_bytes(s)),s)
        with self.assertRaises(RuntimeError):n.parse_route(n.route_bytes('blue').replace(b'28081',b'28082'))
    def test_route_cas(self):
        with tempfile.TemporaryDirectory() as d:
            path=pathlib.Path(d)/'active.conf';path.write_bytes(n.route_bytes('green'))
            with self.assertRaisesRegex(RuntimeError,'route_changed'):n.switch_pair(path,n.route_bytes('blue'),'green',lambda:None,lambda:None,lambda s:True)
            self.assertEqual(path.read_bytes(),n.route_bytes('green'))
    def test_gate_blocks_before_any_mutation(self):
        with tempfile.TemporaryDirectory() as d:
            root=pathlib.Path(d);(root/'state').mkdir(); plan={'current':{'fingerprint':'f'},'target_slot':'blue','gate_allowed':False,'gate_checks':{'ci':False}}
            with patch.object(n,'ROOT',root),patch.object(n,'plan',return_value=plan),patch.object(n,'run') as command:
                with self.assertRaisesRegex(RuntimeError,'RELEASE_GATE_BLOCKED'):n.apply('zs-cn-1',RID,SHA,'f')
                command.assert_not_called();self.assertFalse((root/'state/dual-gateway-pending.json').exists())
    def test_mixed_active_versions_block(self):
        states={x:{'architecture':'dual_gateway','active_release_id':RID,'active_git_sha':SHA,'public_health':True,'private_health':True,'leader_jobs':x.endswith('-1')} for x in o.ORDER};self.assertEqual(o.baseline(states),(RID,SHA));states['zs-cn-1']['active_git_sha']='c'*40
        with self.assertRaisesRegex(RuntimeError,'mixed_active'):o.baseline(states)
    def test_actual_controller_contract_shape_and_negative_cases(self):
        valid=controller();p.verify_controller(valid,SHA,TREE)
        for path,value in [(('main_sha',),'c'*40),(('ci','tree_sha'),'c'*40),(('ci','superseded_by_job_id'),'other'),(('deployment','current_git_sha'),'c'*40),(('test_environment','health_verified'),False),(('ci','attestation_available'),False),(('ci','status'),'running')]:
            q=copy.deepcopy(valid);d=q
            for key in path[:-1]:d=d[key]
            d[path[-1]]=value
            with self.subTest(path=path),self.assertRaises(RuntimeError):p.verify_controller(q,SHA,TREE)
        q=copy.deepcopy(valid);q['steps'][0]['status']='skipped'
        with self.assertRaises(RuntimeError):p.verify_controller(q,SHA,TREE)
        q=copy.deepcopy(valid);q['observed_at_utc']=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=1)).isoformat()
        with self.assertRaises(RuntimeError):p.verify_controller(q,SHA,TREE)
    def test_rolling_compatibility_is_exact_and_fail_closed(self):
        q=controller();q['rolling_compatibility']={'mode':'rolling_compatible','from_git_sha':'c'*40,'to_git_sha':SHA,'evidence':'fixture: compatible contract'};p.verify_rolling_compatibility(q,'c'*40,SHA)
        with self.assertRaises(RuntimeError):p.verify_rolling_compatibility(q,'d'*40,SHA)
        q['rolling_compatibility']['mode']='coordinated_cutover_required'
        with self.assertRaises(RuntimeError):p.verify_rolling_compatibility(q,'c'*40,SHA)
    def test_database_noop_and_applied_migration(self):
        nodes={r:{'node':'zs-'+r+'-1','region':r,'release_id':RID,'git_sha':SHA,'current_version':1313,'target_version':1313,'exit':0,'status':'LOCAL_DATABASE_ALREADY_CURRENT','postgresql_sslmode':'disable','physical_identity_digest':r} for r in ('cn','de','us')};d={'release_id':RID,'git_sha':SHA,'status':'THREE_REGIONAL_DATABASES_ALREADY_CURRENT','postgresql_sslmode':'disable','cross_region_database_connections':False,'schema_down_executed':False,'nodes':nodes,'preflight':copy.deepcopy(nodes)}
        self.assertEqual(p.verify_database(d,RID,SHA),1313)
        d['status']='THREE_REGIONAL_DATABASE_MIGRATIONS_VERIFIED';v=d['nodes']['cn'];v.update(status='LOCAL_DATABASE_MIGRATION_VERIFIED',current_version=1312,from_version=1312,to_version=1313,backup_verified=True,schema_down_executed=False,business_counts_preserved=True);self.assertEqual(p.verify_database(d,RID,SHA),1313)
        v['backup_verified']=False
        with self.assertRaises(RuntimeError):p.verify_database(d,RID,SHA)
    def test_no_proof_without_actual_main(self):
        with patch.object(a,'git',return_value=b'c'*40+b'\n'):
            with self.assertRaisesRegex(RuntimeError,'main mismatch'):a.source_identity(SHA)
    def test_static_cache_rejects_mutated_content(self):
        with tempfile.TemporaryDirectory() as d:
            cache=pathlib.Path(d);x=cache/'k';x.mkdir();(x/'assets').mkdir();(x/'receipt.json').write_text(json.dumps({'key':'k','inputs':{},'files':{'f':'old'}}))
            with patch.object(a,'static_files',return_value={'f':'new'}):
                with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):a.cache_read(cache,'k',{})


class OrchestratorProvenanceChecks(unittest.TestCase):
    STATIC_REQUIRED=('frontend/html/index.html','frontend/html/admin/index.html','frontend/html/newadmin/index.html','frontend/html/newadmin-react/index.html','frontend/html/storage-mall/index.html','frontend/html/openapi/app.yaml','frontend/html/openapi/admin.yaml','frontend/html/icon-assets/lucide/1.53.0/issue312/catalog.json','deploy/nginx/lenshub-test.conf')
    TEST_RID='20261214-010000-'+SHA[:12]

    def _write(self,root,name,content):
        fp=root/name;fp.parent.mkdir(parents=True,exist_ok=True);fp.write_bytes(content)
        if name.startswith('bin/'):fp.chmod(0o755)

    def _seal(self,root):
        items=a.files(root);items.pop('checksums.sha256',None)
        self._write(root,'checksums.sha256',''.join(f'{h}  {name}\n' for name,h in sorted(items.items())).encode())
        return stage.sha(root/'checksums.sha256')

    def _make_assembled_fixture(self,base):
        backend=base/'test-backend';backend.mkdir()
        assembled=base/'local-artifacts'/RID;assembled.mkdir(parents=True)
        cache=base/'local-asset-cache';entry=cache/'key';assets=entry/'assets';assets.mkdir(parents=True)
        bm={'project':'frankichen/sxt','environment':'public_test','git_branch':'main','git_sha':SHA,'release_id':self.TEST_RID,'dirty_worktree':False,'frontend_included':False}
        self._write(backend,'release-manifest.json',json.dumps(bm).encode())
        for name in sorted(stage.REQUIRED-{'release-manifest.json','notification-dnd-capability.sha256'}):
            self._write(backend,name,('fixture '+name).encode())
        self._write(backend,'db/migrations/000001_fixture.sql',b'-- test fixture')
        dnd='NOTIFICATION-PREF-DND-20261010-R3-P1\n'+''.join(stage.sha(backend/name)+'  '+name+'\n' for name in ('bin/lenshub-api','bin/lenshub-worker'))
        self._write(backend,'notification-dnd-capability.sha256',dnd.encode())
        backend_ck=self._seal(backend)
        backend_manifest_sha=stage.sha(backend/'release-manifest.json')
        for name in self.STATIC_REQUIRED:
            self._write(assets,name,('static fixture '+name).encode())
        receipt={'key':'key','inputs':{'fixture':True},'files':a.files(assets),'built_from_git_sha':SHA}
        self._write(entry,'receipt.json',json.dumps(receipt).encode())
        import shutil
        shutil.copytree(backend,assembled,dirs_exist_ok=True);shutil.copytree(assets,assembled,dirs_exist_ok=True)
        am=a.assembled_manifest(bm,RID,TREE,backend_ck,receipt)
        self._write(assembled,'release-manifest.json',json.dumps(am).encode())
        self._seal(assembled)
        return backend,bm,backend_ck,backend_manifest_sha,assembled

    def test_reused_assembled_release_requires_independent_provenance(self):
        with tempfile.TemporaryDirectory() as d:
            base=pathlib.Path(d)
            backend,bm,backend_ck,backend_manifest_sha,assembled=self._make_assembled_fixture(base)
            with patch.object(r,'BASE',base),patch.object(a,'static_identity',return_value=('key',{'fixture':True})),patch.object(a,'git',return_value=(TREE+'\n').encode()):
                rid,ck,ms=r.verify_release_provenance(assembled,None,SHA,TREE,backend,bm,backend_ck,backend_manifest_sha)
                self.assertEqual(rid,RID);self.assertEqual(ck,stage.sha(assembled/'checksums.sha256'));self.assertEqual(ms,stage.sha(assembled/'release-manifest.json'))
                # Mutate a backend binary and re-seal self-contained checksums; provenance must still fail.
                self._write(assembled,'bin/lenshub-scheduler',b'tampered');self._seal(assembled)
                with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):
                    r.verify_release_provenance(assembled,None,SHA,TREE,backend,bm,backend_ck,backend_manifest_sha)

    def test_resume_staged_verifies_local_provenance_and_seven_node_digests(self):
        with tempfile.TemporaryDirectory() as d:
            base=pathlib.Path(d)
            backend,bm,backend_ck,backend_manifest_sha,assembled=self._make_assembled_fixture(base)
            ck=stage.sha(assembled/'checksums.sha256');ms=stage.sha(assembled/'release-manifest.json')
            desc={'environment':'production','mode':'release','release_id':RID,'git_sha':SHA,'sha256':'1'*64,'size':123}
            (base/'last-stage.json').write_text(json.dumps(desc))
            (base/'runtime-config-receipts').mkdir()
            (base/'runtime-config-receipts'/(RID+'.json')).write_text('{}')
            live={'status':'SEVEN_NODE_DUAL_GATEWAY_INVENTORY_VERIFIED','active_git_sha':'c'*40,'active_release_id':'20261214-000000-'+'c'*12,'nodes':{x:{} for x in o.ORDER}}
            def staged_report(bad_node=None):
                return {'staging_complete':True,'descriptor':desc,'nodes':[{'node':x,'status':'PASS','state':'staged_only','descriptor':desc,'files_verified':20,'checksums_sha256':('0'*64 if x==bad_node else ck),'manifest_sha256':ms} for x in o.ORDER]}
            argv=['production_release.py','--resume-staged','--expected-sha',SHA,'--private-ci-job-id','job','--expected-current-production-sha','c'*40,'--rolling-compatibility-evidence','reviewed']
            def fake_proof(path,sha,job,from_sha,compat):
                q=controller();q['rolling_compatibility']={'mode':'rolling_compatible','from_git_sha':from_sha,'to_git_sha':sha,'evidence':compat}
                path.write_text(json.dumps(q));return TREE
            with patch.object(r,'BASE',base),patch.object(a,'static_identity',return_value=('key',{'fixture':True})),patch.object(a,'git',return_value=(TREE+'\n').encode()),patch.object(r,'current_proof',side_effect=fake_proof),patch.object(r,'verified_test_source',return_value=(backend,bm,backend_ck,backend_manifest_sha)),patch.object(sys,'argv',argv):
                with patch.object(r,'run',side_effect=[live,staged_report()]) as runner:
                    out=r.main()
                    self.assertEqual(out['status'],'RELEASE_PREPARED_PENDING_ACTIVATION')
                    self.assertEqual(runner.call_args_list[1].args[1],['--verify-staged'])
                with patch.object(r,'run',side_effect=[live,staged_report('zs-cn-1')]):
                    with self.assertRaisesRegex(RuntimeError,'independently verified provenance'):
                        r.main()
                # If local assembled artifact is tampered, resume-staged must fail before --verify-staged.
                self._write(assembled,'frontend/html/index.html',b'tampered static');self._seal(assembled)
                with patch.object(r,'run',return_value=live) as runner:
                    with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):
                        r.main()
                    self.assertEqual(runner.call_count,1)

    def test_release_dir_reuse_blocks_before_publish_when_tampered(self):
        with tempfile.TemporaryDirectory() as d:
            base=pathlib.Path(d)
            backend,bm,backend_ck,backend_manifest_sha,assembled=self._make_assembled_fixture(base)
            live={'status':'SEVEN_NODE_DUAL_GATEWAY_INVENTORY_VERIFIED','active_git_sha':'c'*40,'active_release_id':'20261214-000000-'+'c'*12,'nodes':{x:{} for x in o.ORDER}}
            argv=['production_release.py','--release-dir',str(assembled),'--expected-sha',SHA,'--private-ci-job-id','job','--expected-current-production-sha','c'*40,'--rolling-compatibility-evidence','reviewed']
            def fake_proof(path,sha,job,from_sha,compat):
                q=controller();q['rolling_compatibility']={'mode':'rolling_compatible','from_git_sha':from_sha,'to_git_sha':sha,'evidence':compat}
                path.write_text(json.dumps(q));return TREE
            # Tamper backend inside reused assembled directory and re-seal its self-contained checksums.
            self._write(assembled,'bin/lenshub-scheduler',b'tampered scheduler');self._seal(assembled)
            with patch.object(r,'BASE',base),patch.object(a,'static_identity',return_value=('key',{'fixture':True})),patch.object(a,'git',return_value=(TREE+'\n').encode()),patch.object(r,'current_proof',side_effect=fake_proof),patch.object(r,'verified_test_source',return_value=(backend,bm,backend_ck,backend_manifest_sha)),patch.object(sys,'argv',argv):
                with patch.object(r,'run',return_value=live) as runner:
                    with self.assertRaisesRegex(RuntimeError,'differs from verified inputs'):
                        r.main()
                    # Only inventory ran; publish.py was never called.
                    self.assertEqual(runner.call_count,1)

    def test_plan_staged_identity_rejects_mismatched_node_digest(self):
        ck='2'*64;ms='3'*64
        plan={'nodes':{x:{'staged_checksums_sha256':ck,'staged_manifest_sha256':ms} for x in o.ORDER}}
        r.verify_plan_staged_identity(plan,ck,ms)
        plan['nodes']['zs-de-1']['staged_manifest_sha256']='4'*64
        with self.assertRaisesRegex(RuntimeError,'independently verified provenance'):
            r.verify_plan_staged_identity(plan,ck,ms)


class FixedExecutorInstallation(unittest.TestCase):
    def test_exact_repo_install_and_tamper_rejected(self):
        import importlib.util,subprocess,shutil
        base=pathlib.Path(__file__).resolve().parents[1]
        spec=importlib.util.spec_from_file_location('install_sxt',base/'scripts/install_sxt_production_runtime.py');inst=importlib.util.module_from_spec(spec);spec.loader.exec_module(inst)
        with tempfile.TemporaryDirectory() as d:
            r=pathlib.Path(d);repo=r/'repo';repo.mkdir();target=repo/inst.SOURCE;target.mkdir(parents=True)
            for name in inst.FILES:shutil.copy2(base/'sxt_production_release'/name,target/name)
            def git(*args):return subprocess.check_output(['git','-C',str(repo),*args],stderr=subprocess.DEVNULL,text=True).strip()
            git('init','-b','main');git('add','.');git('-c','user.name=QA','-c','user.email=qa@example.invalid','commit','-m','fixture')
            sha=git('rev-parse','HEAD');dest=r/'install';cmd=r/'bin'/'sxt-production-release';result=inst.install(repo,sha,dest,cmd)
            self.assertEqual(result['controller_git_sha'],sha);self.assertEqual((dest/'current').resolve(),dest/sha);self.assertTrue(cmd.is_file());self.assertEqual(inst.install(repo,sha,dest,cmd),result)
            (target/'production_release.py').write_text('# mutated')
            with self.assertRaisesRegex(RuntimeError,'source drift'):inst.install(repo,sha,dest,cmd)
            self.assertEqual((dest/'current').resolve(),dest/sha)
    def test_runner_help_has_fixed_ci_no_caller_proof(self):
        import subprocess
        path=pathlib.Path(__file__).resolve().parents[1]/'sxt_production_release'/'production_release.py'
        output=subprocess.check_output([sys.executable,str(path),'--help'],text=True)
        self.assertIn('--from-private-ci',output);self.assertIn('--private-ci-job-id',output);self.assertNotIn('--controller-proof',output)


if __name__=='__main__':unittest.main(verbosity=2)
