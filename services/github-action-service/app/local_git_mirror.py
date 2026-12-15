"""Allowlist-bound local bare mirrors for immutable Git object reads."""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app import mygithub12 as core
from app.github_auth import credential_provider

MyGithub12Error=core.MyGithub12Error
_SHA_RE = re.compile(r"[0-9a-f]{40}")
DEFAULT_MIRROR_CLONE_TIMEOUT_SECONDS = 300
DEFAULT_MIRROR_FETCH_TIMEOUT_SECONDS = 180
DEFAULT_MIRROR_READ_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class MirrorTreeEntry:
    path: str
    sha: str
    size: int
    type: str = "blob"
    mode: str = "100644"


def _timeout_seconds(env_name: str, default: int, minimum: int = 10, maximum: int = 1800) -> int:
    raw = os.getenv(env_name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError:
        value = default
    return max(minimum, min(value, maximum))


def _root() -> Path:
    path = Path(os.getenv("MYGITHUB12_MIRROR_ROOT", "/data/mygithub12/mirrors"))
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
    except OSError as exc:
        raise MyGithub12Error(
            "MIRROR_UNAVAILABLE",
            "local Git mirror storage is unavailable",
            {"retryable": True, "error_type": type(exc).__name__},
        ) from exc
    return path


def _repo_slug(repository: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        raise MyGithub12Error("MIRROR_UNAVAILABLE", "invalid allowlisted repository identity")
    owner, name = repository.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise MyGithub12Error("MIRROR_UNAVAILABLE", "invalid allowlisted repository identity")
    return repository.replace("/", "-")


def authoritative_remote(repository: str) -> str:
    # Repository authorization MUST be checked by the caller/service before this
    # function is used. No caller-supplied host or URL is accepted.
    base=os.getenv("MYGITHUB12_MIRROR_GITHUB_BASE","https://github.com").rstrip("/")
    if base != "https://github.com":
        raise MyGithub12Error("MIRROR_ORIGIN_MISMATCH","mirror GitHub base is not authoritative")
    return f"{base}/{repository}.git"


def mirror_path(repository: str) -> Path:
    return _root()/f"{_repo_slug(repository)}.git"


def _git_env() -> dict[str, str]:
    root = _root()
    askpass = root / ".git-askpass"
    if not askpass.exists():
        tmp_askpass = root / f".git-askpass.{os.getpid()}.{time.time_ns()}"
        try:
            tmp_askpass.write_text(
                "#!/bin/sh\ncase \"$1\" in *Username*) printf '%s\\n' x-access-token ;; *) printf '%s\\n' \"$GITHUB_TOKEN\" ;; esac\n",
                encoding="utf-8",
            )
            os.chmod(tmp_askpass, 0o700)
            os.replace(tmp_askpass, askpass)
        finally:
            if tmp_askpass.exists():
                tmp_askpass.unlink(missing_ok=True)
    env = {
        "PATH": os.getenv("PATH", "/usr/bin:/bin"),
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": str(askpass),
        "LC_ALL": "C",
    }
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    ):
        if os.environ.get(name):
            env[name] = os.environ[name]
    try:
        token = credential_provider.token()
    except Exception:
        token = ""
    if token:
        env["GITHUB_TOKEN"] = token
    return env


def _git_stage(args: list[str]) -> str:
    if len(args) > 3 and args[1] == "--git-dir":
        return args[3]
    return args[1] if len(args) > 1 else "git"


def _run(args: list[str], *, timeout: int = 30, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        cp = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=_git_env())
    except subprocess.TimeoutExpired as exc:
        raise MyGithub12Error(
            "MIRROR_FETCH_FAILED",
            "local Git mirror operation timed out",
            {"stage": _git_stage(args), "timeout_seconds": timeout},
        ) from exc
    if check and cp.returncode != 0:
        raise MyGithub12Error(
            "MIRROR_FETCH_FAILED",
            "local Git mirror operation failed",
            {"stage": _git_stage(args), "exit_code": cp.returncode},
        )
    return cp


def _lock(repository: str):
    lock_dir=_root()/".locks"; lock_dir.mkdir(mode=0o700,exist_ok=True); fh=(lock_dir/f"{_repo_slug(repository)}.lock").open("a+"); fcntl.flock(fh.fileno(),fcntl.LOCK_EX); return fh


def _quarantine(path: Path) -> None:
    if not path.exists(): return
    target=path.with_name(path.name+f".corrupt-{int(time.time())}")
    try: os.replace(path,target)
    except OSError: shutil.rmtree(path,ignore_errors=True)


def ensure_mirror(repository: str, *, fetch: bool = True) -> dict[str, Any]:
    path=mirror_path(repository); remote=authoritative_remote(repository); lock=_lock(repository)
    clone_timeout = _timeout_seconds("MYGITHUB12_MIRROR_CLONE_TIMEOUT_SECONDS", DEFAULT_MIRROR_CLONE_TIMEOUT_SECONDS)
    fetch_timeout = _timeout_seconds("MYGITHUB12_MIRROR_FETCH_TIMEOUT_SECONDS", DEFAULT_MIRROR_FETCH_TIMEOUT_SECONDS)
    try:
        if path.exists():
            origin=_run(["git","--git-dir",str(path),"remote","get-url","origin"],check=False)
            if origin.returncode!=0 or origin.stdout.strip()!=remote:
                _quarantine(path); raise MyGithub12Error("MIRROR_ORIGIN_MISMATCH","local mirror origin does not match authoritative repository")
            fsck=_run(["git","--git-dir",str(path),"fsck","--connectivity-only"],timeout=60,check=False)
            if fsck.returncode!=0:
                _quarantine(path)
        cloned = False
        if not path.exists():
            tmp_path = path.with_name(f".{path.name}.cloning-{os.getpid()}-{time.time_ns()}")
            try:
                _run(["git","clone","--mirror","--",remote,str(tmp_path)],timeout=clone_timeout)
                os.replace(tmp_path, path)
                cloned = True
            except Exception:
                shutil.rmtree(tmp_path, ignore_errors=True)
                raise
        if fetch and not cloned:
            _run(["git","--git-dir",str(path),"fetch","--prune","--no-tags","origin","+refs/heads/*:refs/heads/*"],timeout=fetch_timeout)
        generation=hashlib.sha256((repository+str(path.stat().st_mtime_ns)).encode()).hexdigest()[:16]
        return {"path":str(path),"generation":generation,"remote_identity_sha256":hashlib.sha256(remote.encode()).hexdigest(),"fetched":fetch,"cloned":cloned}
    finally:
        fcntl.flock(lock.fileno(),fcntl.LOCK_UN); lock.close()


def _rev_parse_object(git_dir: str, rev: str) -> str:
    cp = _run(
        ["git", "--git-dir", git_dir, "rev-parse", "--verify", "--quiet", rev],
        timeout=30,
        check=False,
    )
    return cp.stdout.strip() if cp.returncode == 0 else ""


def sync_commit_snapshot(
    repository: str,
    commit_sha: str,
    *,
    expected_tree_sha: str = "",
) -> dict[str, Any]:
    """Ensure local bare mirror is synced via git clone/fetch and verify exact commit + tree SHA."""
    if not _SHA_RE.fullmatch(commit_sha or ""):
        raise MyGithub12Error(
            "MIRROR_IDENTITY_MISMATCH",
            "exact lowercase 40-character commit SHA is required",
            {"commit_sha": commit_sha},
        )
    if expected_tree_sha and not _SHA_RE.fullmatch(expected_tree_sha):
        raise MyGithub12Error(
            "MIRROR_IDENTITY_MISMATCH",
            "exact lowercase 40-character tree SHA is required",
            {"expected_tree_sha": expected_tree_sha},
        )
    meta = ensure_mirror(repository, fetch=True)
    path = str(meta["path"])
    resolved_commit = _rev_parse_object(path, f"{commit_sha}^{{commit}}")
    if resolved_commit != commit_sha:
        fetch_timeout = _timeout_seconds(
            "MYGITHUB12_MIRROR_FETCH_TIMEOUT_SECONDS",
            DEFAULT_MIRROR_FETCH_TIMEOUT_SECONDS,
        )
        lock = _lock(repository)
        try:
            resolved_commit = _rev_parse_object(path, f"{commit_sha}^{{commit}}")
            if resolved_commit != commit_sha:
                _run(
                    ["git", "--git-dir", path, "fetch", "--no-tags", "origin", commit_sha],
                    timeout=fetch_timeout,
                    check=False,
                )
                resolved_commit = _rev_parse_object(path, f"{commit_sha}^{{commit}}")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
    if resolved_commit != commit_sha:
        raise MyGithub12Error(
            "MIRROR_OBJECT_MISSING",
            "commit object is unavailable from authoritative mirror",
            {"commit_sha": commit_sha},
        )
    resolved_tree = _rev_parse_object(path, f"{commit_sha}^{{tree}}")
    if not _SHA_RE.fullmatch(resolved_tree):
        raise MyGithub12Error(
            "MIRROR_OBJECT_MISSING",
            "commit tree object is unavailable from authoritative mirror",
            {"commit_sha": commit_sha},
        )
    if expected_tree_sha and resolved_tree != expected_tree_sha:
        raise MyGithub12Error(
            "MIRROR_IDENTITY_MISMATCH",
            "mirror commit tree SHA does not match authoritative GitHub tree SHA",
            {
                "commit_sha": commit_sha,
                "expected_tree_sha": expected_tree_sha,
                "actual_tree_sha": resolved_tree,
            },
        )
    return {
        "path": path,
        "repository": repository,
        "commit_sha": resolved_commit,
        "tree_sha": resolved_tree,
        "mirror_generation": meta["generation"],
        "fetched": bool(meta.get("fetched", True)),
        "cloned": bool(meta.get("cloned", False)),
        "source": "mirror",
    }


def list_tree_blobs(git_dir: str, tree_sha: str) -> list[MirrorTreeEntry]:
    """List all blob entries recursively from a verified local Git tree object."""
    if not _SHA_RE.fullmatch(tree_sha or ""):
        raise MyGithub12Error(
            "MIRROR_IDENTITY_MISMATCH",
            "exact lowercase 40-character tree SHA is required",
            {"tree_sha": tree_sha},
        )
    timeout = _timeout_seconds("MYGITHUB12_MIRROR_READ_TIMEOUT_SECONDS", DEFAULT_MIRROR_READ_TIMEOUT_SECONDS)
    try:
        cp = subprocess.run(
            ["git", "--git-dir", git_dir, "ls-tree", "-r", "-l", "-z", tree_sha],
            capture_output=True,
            timeout=timeout,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise MyGithub12Error(
            "MIRROR_FETCH_FAILED",
            "local Git tree listing timed out",
            {"stage": "ls-tree", "timeout_seconds": timeout},
        ) from exc
    if cp.returncode != 0:
        raise MyGithub12Error(
            "MIRROR_OBJECT_MISSING",
            "tree object could not be listed from authoritative mirror",
            {"stage": "ls-tree", "tree_sha": tree_sha, "exit_code": cp.returncode},
        )
    entries: list[MirrorTreeEntry] = []
    for raw_entry in cp.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        meta_bytes, sep, path_bytes = raw_entry.partition(b"\t")
        if not sep:
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "malformed git ls-tree output",
                {"stage": "ls-tree"},
            )
        parts = meta_bytes.decode("ascii", errors="replace").split()
        if len(parts) != 4:
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "malformed git ls-tree metadata",
                {"stage": "ls-tree"},
            )
        mode, obj_type, obj_sha, size_text = parts
        if obj_type != "blob":
            continue
        if not _SHA_RE.fullmatch(obj_sha):
            raise MyGithub12Error(
                "MIRROR_IDENTITY_MISMATCH",
                "invalid blob SHA in local Git tree",
                {"blob_sha": obj_sha},
            )
        try:
            path = path_bytes.decode("utf-8")
            size = int(size_text)
        except (UnicodeDecodeError, ValueError):
            continue
        entries.append(MirrorTreeEntry(path=path, sha=obj_sha, size=size, type="blob", mode=mode))
    return entries


class MirrorBlobReader:
    """Stream exact blob objects from a local bare Git object store via cat-file --batch."""

    def __init__(self, git_dir: str):
        self._git_dir = git_dir
        self._proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> "MirrorBlobReader":
        self._proc = subprocess.Popen(
            ["git", "--git-dir", self._git_dir, "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(),
        )
        return self

    def read_blob(self, blob_sha: str) -> bytes:
        if not _SHA_RE.fullmatch(blob_sha or ""):
            raise MyGithub12Error(
                "MIRROR_IDENTITY_MISMATCH",
                "exact lowercase 40-character blob SHA is required",
                {"blob_sha": blob_sha},
            )
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise MyGithub12Error("MIRROR_UNAVAILABLE", "local Git blob reader is not open")
        try:
            self._proc.stdin.write(f"{blob_sha}\n".encode("ascii"))
            self._proc.stdin.flush()
            header = self._proc.stdout.readline()
        except OSError as exc:
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "local Git blob reader failed",
                {"stage": "cat-file", "error_type": type(exc).__name__},
            ) from exc
        if not header:
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "local Git blob reader closed unexpectedly",
                {"stage": "cat-file", "blob_sha": blob_sha},
            )
        parts = header.decode("ascii", errors="replace").strip().split()
        if len(parts) >= 2 and parts[1] == "missing":
            raise MyGithub12Error(
                "MIRROR_OBJECT_MISSING",
                "blob object is unavailable from authoritative mirror",
                {"blob_sha": blob_sha},
            )
        if len(parts) != 3:
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "malformed git cat-file --batch header",
                {"stage": "cat-file", "blob_sha": blob_sha},
            )
        actual_sha, obj_type, size_text = parts
        if actual_sha != blob_sha or obj_type != "blob":
            raise MyGithub12Error(
                "MIRROR_IDENTITY_MISMATCH",
                "local Git object does not match expected blob identity",
                {"expected_blob_sha": blob_sha, "actual_sha": actual_sha, "type": obj_type},
            )
        try:
            size = int(size_text)
        except ValueError as exc:
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "invalid blob size from local Git object store",
                {"stage": "cat-file", "blob_sha": blob_sha},
            ) from exc
        data = self._read_exact(size)
        trailing = self._read_exact(1)
        if trailing != b"\n":
            raise MyGithub12Error(
                "MIRROR_FETCH_FAILED",
                "malformed git cat-file --batch record terminator",
                {"stage": "cat-file", "blob_sha": blob_sha},
            )
        return data

    def _read_exact(self, length: int) -> bytes:
        assert self._proc is not None and self._proc.stdout is not None
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self._proc.stdout.read(remaining)
            if not chunk:
                raise MyGithub12Error(
                    "MIRROR_FETCH_FAILED",
                    "unexpected EOF from local Git blob reader",
                    {"stage": "cat-file"},
                )
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def open_blob_reader(git_dir: str) -> MirrorBlobReader:
    return MirrorBlobReader(git_dir)


def _cat(repository: str, commit_sha: str, spec: str) -> tuple[bytes, dict[str, Any]]:
    if not __import__("re").fullmatch(r"[0-9a-f]{40}",commit_sha):
        raise MyGithub12Error("MIRROR_IDENTITY_MISMATCH","exact lowercase 40-character commit SHA is required")
    meta=ensure_mirror(repository,fetch=False); path=meta["path"]
    exists=_run(["git","--git-dir",path,"cat-file","-e",f"{commit_sha}^{{commit}}"],check=False)
    if exists.returncode!=0:
        meta=ensure_mirror(repository,fetch=True); path=meta["path"]
        if _run(["git","--git-dir",path,"cat-file","-e",f"{commit_sha}^{{commit}}"],check=False).returncode!=0:
            raise MyGithub12Error("MIRROR_OBJECT_MISSING","commit object is unavailable from authoritative mirror",{"commit_sha":commit_sha})
    cp=subprocess.run(["git","--git-dir",path,"show",f"{commit_sha}:{spec}"],capture_output=True,timeout=30)
    if cp.returncode!=0:
        raise MyGithub12Error("MIRROR_OBJECT_MISSING","file object is unavailable from exact commit",{"commit_sha":commit_sha,"path":spec})
    return cp.stdout,{"source":"mirror","mirror_generation":meta["generation"],"commit_sha":commit_sha}


def read_blob(repository: str, commit_sha: str, path: str) -> tuple[bytes, dict[str, Any]]:
    path = core._safe_path(path)
    data, evidence = _cat(repository, commit_sha, path)
    blob = _run(
        ["git", "--git-dir", str(mirror_path(repository)), "rev-parse", f"{commit_sha}:{path}"]
    ).stdout.strip()
    return data, {
        "repository": repository,
        "path": path,
        "blob_sha": blob,
        "size_bytes": len(data),
        **evidence,
    }


def read_file(repository: str, commit_sha: str, path: str) -> dict[str, Any]:
    data, evidence = read_blob(repository, commit_sha, path)
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MyGithub12Error(
            "BINARY_FILE_UNSUPPORTED", "mirror file is not UTF-8 text", {"path": path}
        ) from exc
    return {"ok": True, **evidence, "content": content}


def diff_names(repository: str, base_sha: str, head_sha: str) -> dict[str, Any]:
    meta=ensure_mirror(repository,fetch=True); path=meta["path"]
    for sha in (base_sha,head_sha):
        if not __import__("re").fullmatch(r"[0-9a-f]{40}",sha): raise MyGithub12Error("MIRROR_IDENTITY_MISMATCH","exact commit SHA required")
    cp=_run(["git","--git-dir",path,"diff","--name-status",base_sha,head_sha,"--"])
    items=[]
    for line in cp.stdout.splitlines():
        parts=line.split("\t"); items.append({"status":parts[0],"path":parts[-1]})
    return {"ok":True,"repository":repository,"base_commit_sha":base_sha,"head_commit_sha":head_sha,"files":items,"source":"mirror","mirror_generation":meta["generation"]}
