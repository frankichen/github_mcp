#!/usr/bin/env python3
"""Bounded, single-writer online SQLite backup. Run on the Controller host.

The supervisor owns publication; the disposable child only writes a private
partial file. A lost CLI connection cannot remove the child's own deadline.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


MAX_SNAPSHOT_SECONDS = 600
MAX_TOTAL_SECONDS = 1800


class BackupError(RuntimeError):
    pass


def readonly(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    return db


def ensure_space(source: Path, partial: Path, remaining_bytes: int, reserve: int) -> None:
    if shutil.disk_usage(partial.parent).free < remaining_bytes + reserve:
        raise BackupError("BACKUP_INSUFFICIENT_SPACE")
    if source.stat().st_dev != partial.parent.stat().st_dev and shutil.disk_usage(source.parent).free < reserve:
        raise BackupError("BACKUP_SOURCE_SPACE_LOW")


def verify_snapshot(partial: Path) -> None:
    with closing(readonly(partial)) as check:
        if check.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise BackupError("BACKUP_INTEGRITY_FAILED")
    with partial.open("rb") as handle:
        os.fsync(handle.fileno())


def copy_snapshot(source: Path, partial: Path, *, seconds: float, rate: float,
                  verify: bool = True, min_free_bytes: int = 0) -> dict:
    """Pin a WAL read snapshot so concurrent commits cannot restart the copy."""
    started = time.monotonic()
    inode = partial.stat()
    with closing(readonly(source)) as src, closing(sqlite3.connect(partial)) as dst:
        # BEGIN alone is deferred; force a read before calling backup().
        src.execute("BEGIN")
        src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        pages = src.execute("PRAGMA page_count").fetchone()[0]
        page_size = src.execute("PRAGMA page_size").fetchone()[0]
        previous = pages
        copied = 0
        last_space_check = started
        ensure_space(source, partial, pages * page_size, min_free_bytes)

        def progress(status: int, remaining: int, total: int) -> None:
            nonlocal previous, copied, last_space_check
            if time.monotonic() - started >= seconds:
                raise BackupError("BACKUP_DEADLINE_EXCEEDED")
            try:
                current = partial.stat()
            except FileNotFoundError as exc:
                raise BackupError("BACKUP_TARGET_REMOVED") from exc
            if (current.st_dev, current.st_ino) != (inode.st_dev, inode.st_ino):
                raise BackupError("BACKUP_TARGET_REPLACED")
            if total != pages or remaining > previous:
                raise BackupError("BACKUP_SNAPSHOT_RESTARTED")
            copied += previous - remaining
            previous = remaining
            now = time.monotonic()
            if now - last_space_check >= 2 or remaining == 0:
                ensure_space(source, partial, remaining * page_size, min_free_bytes)
                last_space_check = now
            if copied > pages:
                raise BackupError("BACKUP_COPY_BUDGET_EXCEEDED")
            # Limit logical copy rate even without systemd's physical I/O cap.
            delay = copied * page_size / rate - (time.monotonic() - started)
            if delay > 0:
                time.sleep(min(delay, max(0, seconds - (time.monotonic() - started))))

        dst.execute("PRAGMA journal_mode=DELETE")
        src.backup(dst, pages=256, progress=progress, sleep=0.05)
        src.rollback()  # release the pinned reader before verifying the copy
    if verify:
        verify_snapshot(partial)
    return {"page_count": pages, "page_size": page_size, "copied_pages": copied}


def worker(source: Path, partial: Path, seconds: float, rate: float, parent: int,
           *, verify_only: bool = False, min_free_bytes: int = 0) -> None:
    # Linux safety net if the supervisor itself is killed (including SIGKILL).
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
        raise BackupError("BACKUP_PARENT_LOST")
    def expired(*_):
        raise BackupError("BACKUP_DEADLINE_EXCEEDED")
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    if verify_only:
        verify_snapshot(partial)
        result = {"integrity": "ok"}
    else:
        result = copy_snapshot(source, partial, seconds=seconds, rate=rate,
                               verify=False, min_free_bytes=min_free_bytes)
    print(json.dumps(result), flush=True)


def stop_child(child: subprocess.Popen | None) -> None:
    if child is None or child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        child.wait()
        return
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()


def backup(source: Path, destination: Path, *, seconds: float = 600,
           rate: float = 16 * 1024**2, lock_dir: Path | None = None,
           min_free_bytes: int = 0) -> dict:
    if not math.isfinite(seconds) or not 0 < seconds <= MAX_TOTAL_SECONDS:
        raise BackupError("BACKUP_INVALID_DEADLINE")
    if not math.isfinite(rate) or not 0 < rate <= 32 * 1024**2:
        raise BackupError("BACKUP_INVALID_RATE")
    if not isinstance(min_free_bytes, int) or min_free_bytes < 0:
        raise BackupError("BACKUP_INVALID_SPACE_RESERVE")
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if not source.is_file() or destination.exists() or destination.is_symlink():
        raise BackupError("BACKUP_PATH_CONFLICT")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_dir = lock_dir or Path("/run/mygithub-maintenance")
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = hashlib.sha256(str(source).encode()).hexdigest() + ".lock"
    child = None
    partial = None
    started = time.monotonic()
    with (lock_dir / name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("BACKUP_ALREADY_RUNNING") from exc
        try:
            fd, temp = tempfile.mkstemp(prefix=".backup-", suffix=".partial", dir=destination.parent)
            os.close(fd)
            partial = Path(temp)
            identity = partial.stat()
            def check_identity() -> None:
                current = partial.stat()
                if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                    raise BackupError("BACKUP_TARGET_REPLACED")

            def run_stage(stage: str, limit: float) -> dict:
                nonlocal child
                remaining = seconds - (time.monotonic() - started)
                budget = min(limit, remaining)
                if budget <= 0:
                    raise BackupError("BACKUP_DEADLINE_EXCEEDED: " + stage)
                argv = [sys.executable, str(Path(__file__).resolve()), "--worker", "--source", str(source),
                        "--destination", str(partial), "--seconds", str(budget), "--bytes-per-second", str(rate),
                        "--parent-pid", str(os.getpid()), "--min-free-bytes", str(min_free_bytes)]
                if stage == "verify":
                    argv.append("--verify-only")
                child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         text=True, start_new_session=True)
                try:
                    out, err = child.communicate(timeout=budget)
                except subprocess.TimeoutExpired as exc:
                    raise BackupError("BACKUP_DEADLINE_EXCEEDED: " + stage) from exc
                if child.returncode:
                    raise BackupError("BACKUP_WORKER_FAILED: " + stage + ": " + err[-1500:])
                check_identity()
                return json.loads(out)

            # The pinned WAL reader may never inherit the extended verification budget.
            ensure_space(source, partial, source.stat().st_size, min_free_bytes)
            result = run_stage("copy", MAX_SNAPSHOT_SECONDS)
            copy_elapsed = time.monotonic() - started
            # Copy process has exited and released its source read transaction.
            # Integrity verification gets only the remaining bounded total budget.
            verified = run_stage("verify", MAX_TOTAL_SECONDS)
            if verified.get("integrity") != "ok":
                raise BackupError("BACKUP_INTEGRITY_FAILED")
            verify_elapsed = time.monotonic() - started - copy_elapsed
            # Atomic no-clobber publication only after child exits successfully.
            os.link(partial, destination, follow_symlinks=False)
            partial.unlink()
            directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return {"status": "passed", "source": str(source), "destination": str(destination),
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "copy_seconds": round(copy_elapsed, 3), "verify_seconds": round(verify_elapsed, 3),
                    "integrity": "ok", **result}
        finally:
            stop_child(child)
            if partial is not None:
                for path in (partial, Path(str(partial) + "-journal"), Path(str(partial) + "-wal"), Path(str(partial) + "-shm")):
                    path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--lock-dir", type=Path)
    parser.add_argument("--seconds", type=float, default=600)
    parser.add_argument("--bytes-per-second", type=float, default=16 * 1024**2)
    parser.add_argument("--min-free-bytes", type=int, default=0)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--verify-only", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--parent-pid", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    def cancelled(*_):
        raise BackupError("BACKUP_CANCELLED")
    signal.signal(signal.SIGTERM, cancelled)
    try:
        if args.worker:
            worker(args.source, args.destination, args.seconds, args.bytes_per_second, args.parent_pid,
                   verify_only=args.verify_only, min_free_bytes=args.min_free_bytes)
        else:
            print(json.dumps(backup(args.source, args.destination, seconds=args.seconds,
                                    rate=args.bytes_per_second, lock_dir=args.lock_dir,
                                    min_free_bytes=args.min_free_bytes)))
        return 0
    except (BackupError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
