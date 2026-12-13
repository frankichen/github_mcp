from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app import github_auth, github_client
from app.exceptions import NotConfiguredError
from app.mygithub12 import _service_repo


class GitHubClientRefreshTests(TestCase):
    def setUp(self):
        self.provider = github_auth.GitHubCredentialProvider()
        self.config = SimpleNamespace(
            GITHUB_AUTH_MODE="github_app",
            GITHUB_APP_ID=7,
            GITHUB_APP_INSTALLATION_ID=9,
            GITHUB_APP_PRIVATE_KEY_FILE="unused",
            GITHUB_API_URL="https://invalid.invalid",
            GITHUB_API_TIMEOUT_SECONDS=5,
            GITHUB_API_RETRY_TOTAL=1,
        )
        self.enterContext(patch.object(github_auth, "settings", self.config))
        self.enterContext(patch.object(github_client, "credential_provider", self.provider))
        self.enterContext(patch.object(self.provider, "_app_auth", return_value=None))
        integration = self.enterContext(patch.object(github_auth, "GithubIntegration"))
        self.issue = integration.return_value.get_access_token
        self.issue.side_effect = [
            SimpleNamespace(token=value, expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
            for value in ("initial", "rotated", "renewed")
        ]
        self.github = self.enterContext(patch.object(github_auth, "Github"))
        self.github.side_effect = lambda auth, **kw: SimpleNamespace(get_repo=lambda name: (name, auth.token))

    def test_long_lived_client_follows_provider_on_both_paths(self):
        client = github_client.GitHubClient()
        service = SimpleNamespace(client=SimpleNamespace(client=client), _check_repository_allowed=Mock())
        repo = "owner/allowed"
        self.assertEqual(_service_repo(service, repo), (repo, "initial"))
        self.assertEqual(client.get_repo(repo), (repo, "initial"))
        self.issue.assert_called_once_with(9)
        self.provider.token(force_refresh=True)
        self.assertEqual(_service_repo(service, repo), (repo, "rotated"))
        self.provider._expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.assertEqual(client.get_repo(repo), (repo, "renewed"))
        self.assertEqual(_service_repo(service, repo), (repo, "renewed"))
        self.assertEqual(self.issue.call_count, 3)
        service._check_repository_allowed.side_effect = PermissionError
        self.github.reset_mock()
        with self.assertRaises(PermissionError):
            _service_repo(service, "owner/denied")
        self.github.assert_not_called()

    def test_pat_and_unconfigured(self):
        self.config.GITHUB_AUTH_MODE = "classic_pat"
        self.config.GITHUB_TOKEN = Mock()
        self.config.GITHUB_TOKEN.get_secret_value.return_value = "test-only"
        self.assertEqual(github_client.GitHubClient().get_repo("demo"), ("demo", "test-only"))
        self.config.GITHUB_TOKEN.get_secret_value.return_value = ""
        with self.assertRaises(NotConfiguredError):
            github_client.GitHubClient().get_repo("demo")
        self.issue.assert_not_called()
