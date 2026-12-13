"""Regression: real HTTP responses must not hold interactive GitHub requests."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from github.GithubException import GithubException

from app.github_auth import InteractiveGithubRetry, credential_provider
from app.config import settings
from app import ci_request_dispatch, github_utils


class GithubInteractiveRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.replies = []
        self.requests = 0
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests += 1
                status, headers, body = test.replies.pop(0)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in headers.items():
                    self.send_header(key, str(value))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        with (
            patch.object(credential_provider, "token", return_value="local-test-only"),
            patch.object(settings, "GITHUB_API_URL", f"http://127.0.0.1:{self.server.server_port}"),
            patch.object(settings, "GITHUB_API_TIMEOUT_SECONDS", 2),
            patch.object(settings, "GITHUB_API_RETRY_TOTAL", 1),
        ):
            self.client = credential_provider.github()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.client.close)

    def test_mutation_rate_limits_are_not_retried(self):
        retry = InteractiveGithubRetry(total=1)
        for status in (403, 429):
            self.assertFalse(retry.is_retry("POST", status, has_retry_after=True))
            self.assertFalse(retry.is_retry("PATCH", status, has_retry_after=True))

    def test_missing_repository_still_reports_not_found(self):
        self.replies = [(404, {}, {"message": "Not Found"})]
        with patch.object(github_utils, "_get_gh", return_value=self.client):
            result = github_utils.get_github_repository("owner/repo")
        self.assertEqual(self.requests, 1)
        self.assertEqual(result["error"]["code"], "REPOSITORY_NOT_FOUND")

    def test_primary_403_returns_immediately_with_reset(self):
        reset = int(time.time()) + 3600
        self.replies = [(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "5000", "X-RateLimit-Reset": reset},
                         {"message": "API rate limit exceeded for user ID test."})]
        with patch.object(github_utils, "_get_gh", return_value=self.client):
            started = time.monotonic()
            result = github_utils.get_github_branch("owner/repo", "main")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.requests, 1)
        self.assertEqual(result["error"]["code"], "GITHUB_RATE_LIMITED")
        self.assertEqual(result["error"]["details"]["remaining"], 0)
        self.assertEqual(result["error"]["details"]["reset_epoch"], reset)
        self.assertTrue(result["error"]["retryable"])

    def test_secondary_403_and_429_do_not_sleep(self):
        for status in (403, 429):
            with self.subTest(status=status):
                self.replies = [(status, {"Retry-After": "120"}, {"message": "You have exceeded a secondary rate limit."})]
                before = self.requests
                with patch.object(github_utils, "_get_gh", return_value=self.client):
                    started = time.monotonic()
                    result = github_utils.get_github_pull_request("owner/repo", 1)
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(self.requests, before + 1)
                self.assertEqual(result["error"]["code"], "GITHUB_RATE_LIMITED")
                self.assertEqual(result["error"]["details"]["retry_after_seconds"], 120)

    def test_ordinary_403_is_not_mislabeled(self):
        self.replies = [(403, {}, {"message": "Resource not accessible by personal access token"})]
        with self.assertRaises(GithubException) as ctx:
            self.client.get_repo("owner/repo")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIsNone(github_utils._github_rate_limit_response(ctx.exception))
        self.assertEqual(self.requests, 1)

    def test_app_preflight_classifies_real_github_responses(self):
        cases = [
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1300"}, "API rate limit exceeded", 1301),
            (429, {"Retry-After": "42", "X-RateLimit-Remaining": "123", "X-RateLimit-Reset": "5000"}, "Too many requests", 1042),
            (403, {"Retry-After": "120"}, "You have exceeded a secondary rate limit.", 1120),
            (401, {"Retry-After": "42"}, "Bad credentials", None),
            (403, {"X-RateLimit-Remaining": "125", "X-RateLimit-Reset": "5000"}, "Resource not accessible by integration", None),
            (429, {}, "Unexpected response from proxy", None),
        ]
        with (
            patch.object(settings, "GITHUB_AUTH_MODE", "github_app"),
            patch.object(ci_request_dispatch.ci_database, "now_ts", return_value=1000),
        ):
            for status, headers, message, expected in cases:
                with self.subTest(status=status, message=message):
                    self.replies = [(status, headers, {"message": message})]
                    before = self.requests
                    with self.assertRaises(GithubException) as ctx:
                        self.client.get_repo("owner/repo")
                    self.assertEqual(self.requests, before + 1)
                    self.assertEqual(
                        ci_request_dispatch._github_retry_epoch(ctx.exception, {"revision": 1}),
                        expected,
                    )

    def test_existing_short_500_retry_is_preserved(self):
        self.replies = [
            (500, {}, {"message": "temporary"}),
            (200, {}, {"id": 123, "name": "repo", "full_name": "owner/repo"}),
        ]
        self.assertEqual(self.client.get_repo("owner/repo").full_name, "owner/repo")
        self.assertEqual(self.requests, 2)

    def test_pr_endpoint_rate_limit_not_reported_as_missing(self):
        self.replies = [
            (200, {}, {"id": 123, "name": "repo", "full_name": "owner/repo", "url": f"http://127.0.0.1:{self.server.server_port}/repos/owner/repo"}),
            (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 3600)}, {"message": "API rate limit exceeded for user ID test."}),
        ]
        with patch.object(github_utils, "_get_gh", return_value=self.client):
            result = github_utils.get_github_pull_request("owner/repo", 1)
        self.assertEqual(self.requests, 2)
        self.assertEqual(result["error"]["code"], "GITHUB_RATE_LIMITED")

    def test_rate_limit_status_without_headers(self):
        result = github_utils._github_rate_limit_response(GithubException(429, {"message": "Too many requests"}, {}))
        self.assertEqual(result["error"]["details"], {"status": 429})


if __name__ == "__main__":
    unittest.main()
