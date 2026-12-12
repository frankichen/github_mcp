from app.github_auth import GitHubCredentialProvider
from app.config import settings


def test_github_app_auth_casts_numeric_app_id_to_string(tmp_path, monkeypatch):
    key = tmp_path / "app.pem"
    key.write_text("test-private-key", encoding="utf-8")
    monkeypatch.setattr(settings, "GITHUB_AUTH_MODE", "github_app")
    monkeypatch.setattr(settings, "GITHUB_APP_ID", 6179389)
    monkeypatch.setattr(settings, "GITHUB_APP_INSTALLATION_ID", 191944802)
    monkeypatch.setattr(settings, "GITHUB_APP_PRIVATE_KEY_FILE", str(key))

    auth = GitHubCredentialProvider()._app_auth()

    assert auth.app_id == "6179389"
