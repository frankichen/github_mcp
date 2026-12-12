"""One admission decision per leased job; keep durable stores outside scratch."""
import fcntl
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

ROOT = Path("/run/privateci/ram/worker")
GIB = 1024**3
log = logging.getLogger(__name__)
# One worker process owns each lease. Only its lifecycle can register a path.
_active: dict[str, tuple[Path, int]] = {}


def _mount_ready():
    info = ROOT.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or ROOT.resolve() != ROOT
            or info.st_dev != ROOT.parent.stat().st_dev):
        return False
    return _dedicated_mount(Path("/proc/self/mounts").read_text()) and os.access(ROOT, os.W_OK | os.X_OK)


def _dedicated_mount(mounts):
    dedicated = False
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[1] not in (str(ROOT), str(ROOT.parent)):
            continue
        flags = fields[3].split(",")
        if fields[2] != "tmpfs" or "noexec" in flags or "noswap" not in flags:
            return False
        # A strict service can see the parent ro and a writable worker bind.
        if fields[1] == str(ROOT.parent):
            dedicated = True
        elif "rw" not in flags:
            return False
    return dedicated


def _memory_available():
    return next(int(line.split()[1]) * 1024 for line in
                Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:"))


def _worker_has_headroom():
    # The second Worker is capped at 3 GiB; global free RAM is not its budget.
    for entry in Path("/proc/self/cgroup").read_text().splitlines():
        if entry.startswith("0::/"):
            group = Path("/sys/fs/cgroup") / entry[4:]
            if ".." in group.parts:
                return False
            limit = (group / "memory.max").read_text().strip()
            return limit == "max" or int(limit) - int((group / "memory.current").read_text()) >= GIB
    return False


def reserve(job_id):
    """Do not reuse a stale lease or switch paths halfway through a build."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", job_id):
        return None
    if job_id in _active:
        raise RuntimeError("CI_RAM_DUPLICATE_LEASE")
    fd = None
    try:
        if not _mount_ready() or not _worker_has_headroom():
            return None
        # Both service namespaces see the same worker directory inode. Never
        # queue behind another lease: use the normal disk path on contention.
        fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        disk = shutil.disk_usage(ROOT)
        available = _memory_available()
        if available < 10 * GIB or disk.free < 3 * GIB or disk.total > 12 * GIB:
            return None
        path = Path(tempfile.mkdtemp(prefix=f"job-{job_id}-", dir=ROOT))
        _active[job_id] = path, fd
        fd = None
        log.info("CI RAM job directory allocated: job=%s", job_id)
        return path
    except (OSError, StopIteration, ValueError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _path(job_id):
    return _active[job_id][0] if job_id in _active else None


def service_dir(job_id, service):
    path = _path(job_id)
    if path is None:
        return None
    if not re.fullmatch(r"[a-z0-9-]+", service):
        raise ValueError("CI_RAM_INVALID_SERVICE")
    # Fresh even when a test suite recreates the same service within one job.
    return tempfile.mkdtemp(prefix=f"db-{service}-", dir=path)


def add_go_scratch(job_id, go_cache, cmd, env):
    path = _path(job_id)
    if path is None or not go_cache:
        return
    scratch = path / "go"
    scratch.mkdir(mode=0o700, exist_ok=True)
    for name in ("tmp", "build"):
        (scratch / name).mkdir(mode=0o700, exist_ok=True)
    # Keep module downloads and preheated tools on their original cache mount.
    i = cmd.index("--entrypoint")
    cmd[i:i] = ["-v", f"{scratch}:/ci-job-go:rw,z"]
    env.update(TMPDIR="/ci-job-go/tmp", GOTMPDIR="/ci-job-go/tmp", GOCACHE="/ci-job-go/build")


def release(podman_binary, job_id, workspace_root, *, remove=True):
    path = _path(job_id)
    if path is None or str(path) != str(workspace_root):
        return  # repeated cleanup or a different lease
    _, fd = _active.pop(job_id)
    try:
        if not remove:
            log.error("CI RAM retained after incomplete resource cleanup: job=%s", job_id)
            return
        if not _mount_ready() or path.parent != ROOT or path.is_symlink() or not path.name.startswith(f"job-{job_id}-"):
            raise RuntimeError("CI_RAM_CLEANUP_UNSAFE_PATH")
        # Service containers may have written files under mapped UIDs.
        subprocess.run([podman_binary, "unshare", "/usr/bin/rm", "-rf", "--one-file-system", "--", str(path)],
                       check=True, timeout=30)
        if os.path.lexists(path):
            raise RuntimeError("CI_RAM_CLEANUP_INCOMPLETE")
        log.info("CI RAM job directory released: job=%s", job_id)
    finally:
        os.close(fd)
