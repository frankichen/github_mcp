from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "private-ci-agent" / "deploy" / "apply-fixes.sh"


def test_controller_switch_uses_github_app_and_drops_pat_mounts():
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'GITHUB_AUTH_MODE=github_app' in source
    assert 'GITHUB_APP_PRIVATE_KEY_FILE=${GITHUB_APP_PRIVATE_KEY_TARGET}' in source
    assert 'mygithub12_github_app_private_key' in source
    assert 'GitHub App ID file is missing' in source
    assert 'GitHub App installation ID file is missing' in source
    assert 'openssl pkey -in "${GITHUB_APP_PRIVATE_KEY_SOURCE}" -check -noout' in source
    assert 'select(.Destination != "/run/secrets/mygithub12_fine_grained_pat")' in source
    assert 'select(.Destination != "/run/secrets/github_classic_pat")' in source
    assert 'GITHUB_TOKEN_FILE|GITHUB_APP_ID|GITHUB_APP_INSTALLATION_ID|GITHUB_APP_PRIVATE_KEY_FILE' in source


def test_controller_switch_keeps_rollback_container_unchanged():
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'docker rename github-action-service "${ROLLBACK_CONTAINER}"' in source
    assert 'docker update --restart=no "${ROLLBACK_CONTAINER}"' in source
    assert 'docker inspect "${ROLLBACK_CONTAINER}"' in source
