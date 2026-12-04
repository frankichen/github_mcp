"""XYZL releases are permanently delegated to the isolated WSL executor."""
from app import deploy_worker

def test_xyzl_cannot_execute_on_controller_even_if_mode_is_execute(monkeypatch):
    monkeypatch.setenv('DEPLOY_EXECUTION_MODE','execute')
    assert deploy_worker._should_delegate_to_wsl('frankichen/xyzl') is True
    assert deploy_worker._should_delegate_to_wsl('frankichen/auto_gupiao') is False
    monkeypatch.setenv('DEPLOY_EXECUTION_MODE','claim_only')
    assert deploy_worker._should_delegate_to_wsl('frankichen/xyzl') is True

def test_worker_contract_has_exact_script_and_environment():
    c=deploy_worker.CONTRACTS['frankichen/xyzl']
    assert c['script']=='scripts/deploy_xyzl_pm_test.sh'
    assert c['environment']=='xyzl-pm-test'
    assert c['scope']=='fullstack'
