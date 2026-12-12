from pathlib import Path
from types import SimpleNamespace

import pytest

from private_ci_agent.executor import JobExecutor
from private_ci_agent.podman import LOCAL_ONLY_IMAGE_PREFIXES


@pytest.mark.parametrize("repo,path,version,media", [
    ("watt-robot", "public-poc/account-issuer", "1.26.8", True),
    ("watt-robot", "public-poc/sender", "1.26.8", True),
    ("watt-robot", "public-poc/signal", "1.26.8", False),
    ("watt-robot", "public-poc/sender", "1.26.9", False),
    ("another", "public-poc/sender", "1.26.8", False),
])
def test_media_image_scope(tmp_path, repo, path, version, media, monkeypatch):
    monkeypatch.delenv("PRIVATE_CI_GO_IMAGE_PREFIX", raising=False)
    (tmp_path / "go.mod").write_text(f"module example\ngo {version}\n")
    job = SimpleNamespace(repository=f"frankichen/{repo}", profile="repo-auto-check")
    executor = object.__new__(JobExecutor)
    commands = executor._workspace_commands({"stack": "go", "path": path}, str(tmp_path), job=job)
    image = "localhost/watt-go-media:1.26.8-v1" if media else f"docker.io/library/golang:{version}"
    assert commands["image"] == commands["selected_image"] == image
    assert image.startswith(LOCAL_ONLY_IMAGE_PREFIXES) == media
    assert any("go test " in step["command"] for step in commands["check"])


def test_media_image_ready_before_worker_restart():
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    script = (deploy / "apply-fixes.sh").read_text()
    assert script.count(" --watt-media") == 2
    assert script.index("Dockerfile.watt-go-media") < script.rindex(" --watt-media") < script.index("systemctl restart private-ci-agent.service")
    assert "localhost/watt-go-media:1.26.8-v1" in (deploy / "prepare-node-chromium").read_text()
    image = (deploy / "Dockerfile.watt-go-media").read_text()
    assert "FROM docker.io/library/golang:1.26.8" in image
    assert "libx264" in image and "ffprobe" in image
