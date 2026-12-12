from pathlib import Path
from types import SimpleNamespace
import shutil

import pytest

from private_ci_agent import job_ram as ram
from private_ci_agent.podman import PodmanRunner
from private_ci_agent.services import ServiceManager, MultiDataPlaneServiceManager


@pytest.fixture
def root(tmp_path, monkeypatch):
    path = tmp_path / "worker"
    path.mkdir(mode=0o700)
    monkeypatch.setattr(ram, "ROOT", path)
    monkeypatch.setattr(ram, "_active", {})
    return path


def ready(monkeypatch, free=10, memory=14, total=12):
    monkeypatch.setattr(ram, "_mount_ready", lambda: True)
    monkeypatch.setattr(ram, "_worker_has_headroom", lambda: True)
    monkeypatch.setattr(ram, "_memory_available", lambda: memory * ram.GIB)
    monkeypatch.setattr(ram.shutil, "disk_usage", lambda _: SimpleNamespace(
        free=free * ram.GIB, total=total * ram.GIB))


def test_exact_noswap_mount_and_worker_guard(root, monkeypatch):
    mounts = f"tmpfs {root.parent.parent} tmpfs rw,noswap 0 0"
    assert not ram._dedicated_mount(mounts)
    assert not ram._dedicated_mount(f"disk {root.parent} ext4 rw,noswap 0 0")
    assert not ram._dedicated_mount(f"ram {root.parent} tmpfs rw 0 0")
    assert ram._dedicated_mount(f"ram {root.parent} tmpfs ro,noswap 0 0")
    assert not ram._dedicated_mount(f"ram {root.parent} tmpfs rw,noexec,noswap 0 0")
    assert not ram._dedicated_mount(
        f"ram {root.parent} tmpfs ro,noswap 0 0\nram {root} tmpfs rw,noswap,noexec 0 0")
    monkeypatch.setattr(ram, "_dedicated_mount", lambda _: True)
    assert ram._mount_ready()
    root.chmod(0o755)
    assert not ram._mount_ready()
    root.chmod(0o700)
    with monkeypatch.context() as m:
        m.setattr(ram.os, "geteuid", lambda: root.stat().st_uid + 1)
        assert not ram._mount_ready()
    root.rmdir()
    root.symlink_to(root.parent)
    assert ram.reserve("aa") is None


@pytest.mark.parametrize("kwargs", [{"free": 2}, {"memory": 5}, {"total": 13}])
def test_pressure_falls_back_without_writes(root, monkeypatch, kwargs):
    ready(monkeypatch, **kwargs)
    assert ram.reserve("job1") is None
    assert ram.reserve("../escape") is None
    assert not list(root.iterdir())


def test_go_entrypoints_and_sibling_cleanup(root, monkeypatch):
    ready(monkeypatch)
    first = ram.reserve("j1")
    assert ram.reserve("j2") is None
    second = root / "other-worker"
    second.mkdir()
    runner = PodmanRunner("podman")
    monkeypatch.setattr(runner, "_run_process", lambda cmd, *_: cmd)
    common = ("go", "j1", str(root), {"go": str(second)})
    for command in [runner.run(*common, ["true"], 10),
                    runner.run_command(*common, "true", 10, network_name="ci-svc-test")]:
        assert f"{first}/go:/ci-job-go:rw,z" in command
        assert {"TMPDIR=/ci-job-go/tmp", "GOTMPDIR=/ci-job-go/tmp",
                "GOCACHE=/ci-job-go/build", "GOMODCACHE=/ci-cache/gomod"} <= set(command)
    calls = []

    def remove(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[-1] == str(first)
        shutil.rmtree(first)

    monkeypatch.setattr(ram.subprocess, "run", remove)
    ram.release("podman", "j1", first)
    ram.release("podman", "j1", first)
    assert len(calls) == 1 and second.is_dir() and not first.exists()


@pytest.mark.parametrize("multi", [False, True])
def test_service_mounts_per_instance(root, monkeypatch, multi):
    ready(monkeypatch)
    path = ram.reserve("job")
    manager = (MultiDataPlaneServiceManager if multi else ServiceManager)("podman")
    postgres = ["postgres-global", "postgres-regional-cn", "postgres-regional-de"] if multi else ["postgres"]
    requested = postgres + ["redis", "rabbitmq"]
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ram.subprocess, "run", run)
    manager.prepare("job", str(root), requested)
    mounts = [c[c.index("-v") + 1] for c in commands if c[1] == "run" and "-v" in c]
    assert len(set(mounts)) == len(requested)
    assert all(Path(m.split(":")[0]).parent == path and m.endswith(":Z,U") for m in mounts)
    assert all(c[1:3] != ["volume", "create"] for c in commands)
    ram.release("podman", "job", path, remove=False)


def test_worker_pressure(root, monkeypatch):
    ready(monkeypatch)
    monkeypatch.setattr(ram, "_worker_has_headroom", lambda: False)
    assert ram.reserve("job1") is None
    assert not list(root.iterdir())


def test_lease_routes_checkout_and_cleanup_to_same_private_root(root, monkeypatch, tmp_path):
    from private_ci_agent import main
    from private_ci_agent.workspace import WorkspaceManager
    ready(monkeypatch)
    disk = WorkspaceManager(str(tmp_path / "disk"))
    seen = []

    def execute(job, client, config, manager, *_):
        seen.append(Path(manager.create(job.job_id)))
        raise RuntimeError("cancelled")

    def cleanup(job_id, manager):
        seen.append(Path(manager.workspace_root) / job_id)
        manager.cleanup(job_id)
        ram.release("podman", job_id, manager.workspace_root)

    monkeypatch.setattr(main, "_execute_job", execute)
    monkeypatch.setattr(main, "_cleanup_current_job", cleanup)
    monkeypatch.setattr(ram.subprocess, "run", lambda cmd, **kwargs: shutil.rmtree(cmd[-1]))
    client = SimpleNamespace(finish_job=lambda *args, **kwargs: None)
    main._run_job_lifecycle(SimpleNamespace(job_id="j1"), client, {}, disk, 200, None)
    assert len(seen) == 2 and seen[0] == seen[1] and root in seen[0].parents
    assert not list(root.iterdir()) and not list((tmp_path / "disk").iterdir())


def test_released_lease_cannot_clean_released_or_reissued_job(root, monkeypatch):
    ready(monkeypatch)
    first = ram.reserve("j1")
    ram.release("podman", "j1", first, remove=False)
    current = ram.reserve("j1")
    assert first != current
    monkeypatch.setattr(ram.subprocess, "run", lambda cmd, **kwargs: shutil.rmtree(cmd[-1]))
    ram.release("podman", "j1", first)
    assert first.is_dir() and current.is_dir() and ram.reserve("j2") is None
    ram.release("podman", "j1", current)
    assert not current.exists() and first.is_dir()
