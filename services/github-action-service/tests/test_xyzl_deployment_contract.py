"""XYZL must be explicitly onboarded without weakening other repo/CI gates."""
from pathlib import Path
from types import SimpleNamespace
import yaml
from app import ci_repository_config as config
from app import deployment_service as dep

SHA='a'*40
REPO='frankichen/xyzl'

def _policy(monkeypatch):
    p=Path(__file__).parents[1]/'config/ci_repositories.yml'
    monkeypatch.setattr(config,'_config_cache',yaml.safe_load(p.read_text(encoding='utf-8')))

def test_xyzl_exact_repository_environment_scope_and_ci(monkeypatch):
    _policy(monkeypatch)
    assert config.is_test_deploy_enabled(REPO)
    assert not config.is_self_deploy_enabled(REPO)
    assert config.is_private_ci_enabled(REPO)
    assert dep._validate_common(REPO,'xyzl-pm-test','fullstack',SHA) is None
    assert dep._validate_common(REPO,'gongshi-test','fullstack',SHA)=='ENVIRONMENT_NOT_ALLOWED'
    assert dep._validate_common(REPO,'xyzl-pm-test','reports',SHA)=='SCOPE_NOT_ALLOWED'
    assert dep._validate_common('frankichen/unknown','xyzl-pm-test','fullstack',SHA)=='REPOSITORY_NOT_ALLOWED'
    assert config.get_deployment_config('frankichen/sxt')['environment']=='gongshi-test'

def test_missing_reviewed_script_must_block_even_with_passing_ci(monkeypatch):
    _policy(monkeypatch)
    monkeypatch.setattr(dep,'_repo_state',lambda *args:(SHA,[]))
    monkeypatch.setattr(dep,'_ci_gate',lambda *args:(None,{'status':'passed','exit_code':0}))
    monkeypatch.setattr(dep,'_status_snapshot',lambda *args:{})
    monkeypatch.setattr(dep,'_release_snapshot',lambda *args:(None,[]))
    class NoSource:
        def get_contents(self,*args,**kwargs):raise FileNotFoundError('missing exact-main reviewed script')
    monkeypatch.setattr(dep,'_get_gh',lambda:SimpleNamespace(get_repo=lambda *args:NoSource()))
    plan=dep.plan_test_deployment(REPO,'xyzl-pm-test',SHA,'synthetic-ci','fullstack')
    assert not plan['ready']
    assert 'XYZL_DEPLOY_SCRIPT_UNAVAILABLE' in plan['reasons']
    assert plan['backend_components']==['bed-admin-go']
    assert plan['frontend_components']==['bed-admin-frontend']
    assert plan['health_endpoints']==['/readyz','/']
