"""受控 gongshi-test 部署编排。

这里只保存部署意图和状态；远程执行由独立 deploy worker 负责，Controller 不接受任意 SSH、Shell、主机或脚本路径。
"""

import json
import os
import re
import sqlite3
import threading
import time
import uuid
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from app.ci_database import get_job
from app.github_utils import (
    SHA_RE,
    _error_response,
    _get_gh,
    _github_commit_tree_sha,
    _private_ci_tree_sha,
)
from app.ci_repository_config import get_deployment_config, is_private_ci_enabled, get_allowed_repositories

REPOSITORY = "frankichen/sxt"
P2P_REPOSITORY = "frankichen/p2p-server"
XYZL_REPOSITORY = "frankichen/xyzl"
ENVIRONMENT = "gongshi-test"
SCOPE = "fullstack"
PROFILE = "repo-auto-check"
STATUSES = ("queued", "claimed", "running", "preparing", "validating_main", "testing", "building", "packaging", "checksum_verification", "uploading", "migrating", "switching", "restarting_services", "health_checking", "completed", "passed", "failed", "cancel_requested", "cancelled", "rolling_back", "rollback_failed", "rolled_back")
INFRA_FILES = ("scripts/deploy_gongshi_test.sh", "deploy/", "scripts/sync_test_env.sh")
FRONTEND_PATH_PREFIXES = ("h5/", "deploy/nginx/", "deploy/icon-assets/")
# Bluegreen Compose changes are infrastructure-sensitive but do not themselves
# change frontend assets. Keep them under the separate infrastructure approval gate.
FRONTEND_PATHS = {
    "deploy/compose/docker-compose.https.override.yml",
    "deploy/compose/docker-compose.test.yml",
    "scripts/build_issue312_icon_catalog.py",
}
APP_ICON_PATH_PREFIXES = ("deploy/icon-assets/", "internal/modules/appicons/")
APP_ICON_PATHS = {
    "scripts/build_issue312_icon_catalog.py",
    "scripts/smoke-app-icon-api.sh",
    "scripts/smoke-three-brand-icon-api.sh",
    "scripts/smoke-issue312-icon-compat.sh",
}
MAX_DEPLOYMENT_COMPARE_COMMITS = 250
MAX_DEPLOYMENT_COMPARE_FILES = 300
CANCEL_ACK_GRACE_SECONDS = 60
DELEGATED_CLAIM_MARKER = "execution delegated to WSL"
_lock = threading.Lock()
_local = threading.local()


def _deployment_spec(repository: str) -> dict:
    configured = get_deployment_config(repository)
    if not configured.get("enabled") and repository != REPOSITORY:
        return {}
    return {
        "environment": configured.get("environment", ENVIRONMENT),
        "scope": configured.get("scope", SCOPE),
        "private_ci": configured.get("private_ci", is_private_ci_enabled(repository)) is True,
        "profile": configured.get("profile", PROFILE),
        "script": configured.get("script", "scripts/deploy_gongshi_test.sh"),
        "status_file_env": configured.get("status_file_env", "DEPLOY_STATUS_FILE"),
    }


def _deployable_repositories() -> list[str]:
    """Return repositories with fixed deployment contracts."""
    return [repo for repo in get_allowed_repositories() if _deployment_spec(repo)]


def _deployment_status_path(repository: str) -> str:
    spec = _deployment_spec(repository)
    status_env = spec.get("status_file_env") or ""
    if status_env and os.environ.get(status_env):
        return os.environ[status_env]
    if repository == REPOSITORY:
        return os.environ.get("DEPLOY_STATUS_FILE", "/data/gongshi-test-status.json")
    environment = spec.get("environment") or repository.replace("/", "-")
    return f"/data/{environment}-status.json"


def _get_deploy_db():
    """部署状态使用独立 SQLite 文件，避免与 private CI 队列互相锁表或混淆 ID。"""
    if not hasattr(_local, "db") or _local.db is None:
        path = os.environ.get("DEPLOYMENT_DB_PATH", "/data/deployments.db")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        db = sqlite3.connect(path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA busy_timeout=15000")
        _local.db = db
    return _local.db


def _now() -> float:
    return time.time()


def _iso(value):
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat() if value else None


def init_deployment_db():
    db = _get_deploy_db()
    db.executescript("""
    CREATE TABLE IF NOT EXISTS deployments (
      deployment_id TEXT PRIMARY KEY, repository TEXT NOT NULL, environment TEXT NOT NULL,
      commit_sha TEXT NOT NULL, private_ci_job_id TEXT NOT NULL, requested_scope TEXT NOT NULL,
      current_release_before TEXT, target_release TEXT, requested_by TEXT NOT NULL DEFAULT 'mcp',
      status TEXT NOT NULL, current_step TEXT, exit_code INTEGER, error_code TEXT,
      error_message TEXT, rollback_attempted INTEGER NOT NULL DEFAULT 0,
      rollback_succeeded INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
      frontend_included INTEGER NOT NULL DEFAULT 1, icon_checks_required INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
      started_at REAL, finished_at REAL, updated_at REAL, log_revision INTEGER NOT NULL DEFAULT 0,
      current_release_path TEXT, current_git_sha TEXT, lease_token TEXT,
      artifact_id TEXT,
      performance_json TEXT NOT NULL DEFAULT '{}',
      log_text TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_deployments_filter ON deployments(repository, environment, commit_sha, status, created_at);
    """)
    db.commit()
    columns = {row[1] for row in db.execute("PRAGMA table_info(deployments)").fetchall()}
    additions = {
        "updated_at": "REAL",
        "log_revision": "INTEGER NOT NULL DEFAULT 0",
        "current_release_path": "TEXT",
        "current_git_sha": "TEXT",
        "lease_token": "TEXT",
        "performance_json": "TEXT NOT NULL DEFAULT '{}'",
        "artifact_id": "TEXT",
        "icon_checks_required": "INTEGER NOT NULL DEFAULT 0",
        "cancel_requested_at": "REAL",
        "reconciled_at": "REAL",
        "reconciliation_reason": "TEXT",
    }
    for name, definition in additions.items():
        if name not in columns:
            db.execute(f"ALTER TABLE deployments ADD COLUMN {name} {definition}")
    db.execute("UPDATE deployments SET updated_at=COALESCE(updated_at, created_at), log_revision=COALESCE(log_revision, 0)")
    db.execute("""CREATE TABLE IF NOT EXISTS deployment_log_batches (
        deployment_id TEXT NOT NULL, batch_id TEXT NOT NULL, created_at REAL NOT NULL,
        PRIMARY KEY (deployment_id, batch_id)
    )""")
    db.commit()


def _row(row):
    if not row: return None
    data = dict(row)
    for key in ("created_at", "started_at", "finished_at", "updated_at"):
        data[key] = _iso(data[key])
    data["frontend_included"] = bool(data["frontend_included"])
    data["icon_checks_required"] = bool(data.get("icon_checks_required", 0))
    data["rollback_attempted"] = bool(data["rollback_attempted"])
    data["rollback_succeeded"] = bool(data["rollback_succeeded"])
    data["cancel_requested"] = bool(data["cancel_requested"])
    data["log_revision"] = int(data.get("log_revision") or 0)
    try:
        data["performance"] = json.loads(data.get("performance_json") or "{}")
    except (TypeError, ValueError):
        data["performance"] = {}
    data.pop("performance_json", None)
    data.pop("lease_token", None)
    data.pop("log_text", None)
    return data


def _validate_common(repository, environment, scope, commit_sha):
    spec = _deployment_spec(repository)
    if not spec: return "REPOSITORY_NOT_ALLOWED"
    if environment != spec["environment"]: return "ENVIRONMENT_NOT_ALLOWED"
    if scope != spec["scope"]: return "SCOPE_NOT_ALLOWED"
    if not SHA_RE.fullmatch(commit_sha): return "INVALID_COMMIT_SHA"
    return None


def _append_deployment_log(db, row, message: str) -> tuple[str, int]:
    safe = str(message or "")[:4000]
    current = row["log_text"] or ""
    joined = (current + ("\n" if current else "") + safe)[-200000:]
    return joined, int(row["log_revision"] or 0) + 1


def _deployment_callback_update(deployment_id: str, current_step: str, message: str = "", status: str | None = None,
                                exit_code: int | None = None, error_code: str | None = None,
                                error_message: str | None = None, release: dict | None = None) -> dict:
    init_deployment_db(); db = _get_deploy_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        db.rollback()
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    terminal = row["status"] in ("passed", "failed", "cancelled", "rollback_failed", "rolled_back")
    if terminal:
        db.rollback()
        return {"ok": True, "idempotent": True, "deployment": _row(row)}
    if row["status"] == "cancel_requested" and row["current_step"] == "claimed":
        db.rollback()
        return _error_response("DEPLOYMENT_CANCEL_PENDING", "unstarted cancellation requires WSL acknowledgement")
    now = _now()
    next_status = status or ("running" if row["status"] in ("queued", "claimed", "preparing") else row["status"])
    if next_status not in STATUSES:
        db.rollback()
        return _error_response("DEPLOYMENT_STATUS_INVALID", "invalid deployment status")
    if row["status"] == "cancel_requested" and next_status in ("running", "claimed", "preparing"):
        next_status = "cancel_requested"
    log_text, revision = _append_deployment_log(db, row, message)
    values = [next_status, current_step, now, revision, log_text]
    assignments = "status=?,current_step=?,updated_at=?,log_revision=?,log_text=?"
    if next_status in ("claimed", "running") and not row["started_at"]:
        assignments += ",started_at=?"; values.append(now)
    if exit_code is not None:
        assignments += ",exit_code=?"; values.append(exit_code)
    if error_code is not None:
        assignments += ",error_code=?"; values.append(error_code)
    if error_message is not None:
        assignments += ",error_message=?"; values.append(str(error_message)[:1000])
    if release:
        assignments += ",current_release_path=?,current_git_sha=?"
        values.extend([release.get("current_release_path"), release.get("current_git_sha")])
        if release.get("release_id"):
            assignments += ",target_release=?"
            values.append(release.get("release_id"))
    values.extend([deployment_id, row["status"], row["log_revision"]])
    updated = db.execute(
        f"UPDATE deployments SET {assignments} WHERE deployment_id=? AND status=? AND log_revision=?", values
    )
    if updated.rowcount != 1:
        db.rollback()
        return _error_response("DEPLOYMENT_CALLBACK_CONFLICT", "deployment changed during callback")
    db.commit()
    return {"ok": True, "idempotent": False, "deployment": _row(db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone())}


def update_test_deployment_progress(deployment_id: str, current_step: str, message: str = "", status: str | None = None, release: dict | None = None) -> dict:
    return _deployment_callback_update(deployment_id, current_step, message, status=status, release=release)


def complete_test_deployment(deployment_id: str, exit_code: int, message: str = "", release: dict | None = None) -> dict:
    if exit_code != 0:
        return fail_test_deployment(deployment_id, exit_code, "DEPLOYMENT_EXIT_NONZERO", message)
    required_proof = ("release_id", "git_sha", "manifest_verified", "checksum_verified", "health_verified", "services_healthy")
    if not release or any(not release.get(key) for key in required_proof):
        return _error_response("RECONCILIATION_EVIDENCE_REQUIRED", "terminal success requires verified release, checksum, services and health evidence")
    init_deployment_db(); db = _get_deploy_db()
    row = db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    if row["repository"] == REPOSITORY:
        if type(release.get("frontend_included")) is not bool or release["frontend_included"] != bool(row["frontend_included"]):
            return _error_response("RELEASE_COMPONENT_SCOPE_MISMATCH", "frontend inclusion does not match the approved deployment plan")
        if row["icon_checks_required"]:
            if release.get("icon_checks_required") is not True or release.get("icon_checks_verified") is not True:
                return _error_response("RELEASE_ICON_CHECK_EVIDENCE_REQUIRED", "required icon checks were not verified")
        elif release.get("icon_checks_required") not in (None, False):
            return _error_response("RELEASE_ICON_SCOPE_MISMATCH", "unexpected icon smoke execution")
    release_path = str(release.get("current_release_path") or "")
    if (Path(release_path).name != str(release.get("release_id"))
            or release.get("repository") != row["repository"]
            or release.get("environment") != row["environment"]
            or release.get("git_sha") != row["commit_sha"]):
        return _error_response("RELEASE_EVIDENCE_INVALID", "release id, path, repository, environment and deployment SHA must agree")
    result = _deployment_callback_update(deployment_id, "completed", message, status="passed", exit_code=0, release=release)
    if result.get("ok") and not result.get("idempotent"):
        init_deployment_db(); db = _get_deploy_db(); now = _now()
        db.execute("UPDATE deployments SET finished_at=?,updated_at=?,current_step=? WHERE deployment_id=?", (now, now, "completed", deployment_id)); db.commit()
        result["deployment"] = _row(db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone())
        _persist_release_snapshot(release, row["repository"])
    return result

def fail_test_deployment(deployment_id: str, exit_code: int, error_code: str, error_message: str = "") -> dict:
    result = _deployment_callback_update(deployment_id, "failed", error_message, status="failed", exit_code=exit_code, error_code=error_code, error_message=error_message)
    if result.get("ok") and not result.get("idempotent"):
        init_deployment_db(); db = _get_deploy_db(); now = _now()
        db.execute("UPDATE deployments SET finished_at=?,updated_at=? WHERE deployment_id=?", (now, now, deployment_id)); db.commit()
        result["deployment"] = _row(db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone())
    return result


def _persist_release_snapshot(release: dict, repository: str = REPOSITORY) -> None:
    """Persist only verified release metadata; never persist environment secrets."""
    release_id = str(release.get("release_id") or "")
    release_path = str(release.get("current_release_path") or "")
    if (not release_id or Path(release_path).name != release_id
            or not release.get("manifest_verified")
            or not release.get("checksum_verified")
            or not release.get("health_verified")
            or not release.get("services_healthy")):
        return
    spec = _deployment_spec(repository)
    path = _deployment_status_path(repository)
    current = _status_snapshot(repository) or {}
    releases = current.get("releases") or []
    by_id = {
        item.get("release_id"): item for item in releases
        if isinstance(item, dict)
        and item.get("release_id")
        and Path(str(item.get("current_release_path") or "")).name == item.get("release_id")
        and item.get("manifest_verified") and item.get("checksum_verified")
        and item.get("health_verified") and item.get("services_healthy")
    }
    previous = current.get("current_release_id")
    item = {key: release.get(key) for key in (
        "release_id", "repository", "environment", "git_sha", "current_release_path", "created_at",
        "frontend_included", "icon_checks_required", "icon_checks_verified", "manifest_verified", "checksum_verified", "health_verified", "services_healthy",
        "deployment_id", "status",
    ) if key in release}
    item.update({"is_current": True, "is_previous": False})
    if item.get("release_id"):
        by_id[item["release_id"]] = item
    for value in by_id.values():
        value["is_current"] = value.get("release_id") == item.get("release_id")
        value["is_previous"] = value.get("release_id") == previous and value.get("release_id") != item.get("release_id")
    current.update({
        "environment": spec.get("environment", ENVIRONMENT),
        "repository": repository,
        "current_release_id": item.get("release_id"),
        "previous_release_id": previous,
        "current_git_sha": item.get("git_sha"),
        "current_release_path": item.get("current_release_path"),
        "source": "verified_release_registry",
        "manifest_verified": True,
        "checksum_verified": True,
        "health_verified": True,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "releases": list(by_id.values()),
    })
    safe = {key: value for key, value in current.items() if key not in {"env", "secrets", "credentials"}}
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # Atomic replace protects the previous verified registry if fsync or disk
    # access fails. The temporary path stays in the same filesystem.
    temp_path = f"{path}.tmp-{uuid.uuid4().hex}"
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(safe, handle, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def _repo_state(repository, commit_sha):
    gh = _get_gh()
    repo = gh.get_repo(repository)
    main_sha = repo.get_branch("main").commit.sha
    files = [f.filename for f in repo.get_commit(commit_sha).files]
    return main_sha, files


def _compare_changed_files(repository: str, base_sha: str, target_sha: str) -> tuple[list[str] | None, str]:
    """Compare the deployed release to the target main SHA; incomplete diffs fail closed."""
    if not isinstance(base_sha, str) or not SHA_RE.fullmatch(base_sha):
        return None, "release_base_unavailable"
    if base_sha == target_sha:
        return [], "identical"
    try:
        repo = _get_gh().get_repo(repository)
        comparison = repo.compare(base_sha, target_sha)
        status = str(getattr(comparison, "status", "") or "").lower()
        ahead_by = int(getattr(comparison, "ahead_by", 0) or 0)
        behind_by = int(getattr(comparison, "behind_by", 0) or 0)
        total_commits = int(getattr(comparison, "total_commits", 0) or 0)
        if (
            status != "ahead"
            or behind_by != 0
            or ahead_by != total_commits
            or total_commits > MAX_DEPLOYMENT_COMPARE_COMMITS
        ):
            return None, "comparison_incomplete"
        raw_files = getattr(comparison, "files", None)
        if raw_files is None:
            return None, "comparison_files_unavailable"
        files = list(raw_files)
        if len(files) >= MAX_DEPLOYMENT_COMPARE_FILES:
            return None, "comparison_file_limit"
        paths = set()
        for item in files:
            filename = getattr(item, "filename", None)
            if isinstance(filename, str) and filename:
                paths.add(filename)
            # Rename across component boundaries changes the old path too.
            previous_filename = getattr(item, "previous_filename", None)
            if isinstance(previous_filename, str) and previous_filename:
                paths.add(previous_filename)
        return sorted(paths), "complete"
    except Exception:
        return None, "comparison_unavailable"


def _is_frontend_change(path: str) -> bool:
    return path.startswith(FRONTEND_PATH_PREFIXES) or path in FRONTEND_PATHS


def _is_app_icon_change(path: str) -> bool:
    return path.startswith(APP_ICON_PATH_PREFIXES) or path in APP_ICON_PATHS


def _deployment_change_scope(repository: str, target_sha: str, current_release: dict | None) -> dict:
    """Classify only a complete diff from the verified deployed release to exact target main."""
    if repository != REPOSITORY:
        frontend = repository not in (P2P_REPOSITORY, "frankichen/auto_gupiao")
        return {
            "changed_files": [],
            "changed_files_complete": False,
            "comparison_state": "fixed_repository_contract",
            "change_classification": "fixed_repository_contract",
            "frontend_included": frontend,
            "icon_checks_required": False,
            "migrations_changed": False,
            "deploy_infrastructure_changed": False,
        }

    base_sha = (current_release or {}).get("git_sha") if isinstance(current_release, dict) else ""
    files, comparison_state = _compare_changed_files(repository, base_sha or "", target_sha)
    if files is None:
        # Never omit a component when the deployed baseline or complete diff is unknown.
        return {
            "changed_files": [],
            "changed_files_complete": False,
            "comparison_state": comparison_state,
            "change_classification": "fullstack_fallback",
            "frontend_included": True,
            "icon_checks_required": True,
            "migrations_changed": True,
            "deploy_infrastructure_changed": True,
        }

    frontend = any(_is_frontend_change(path) for path in files)
    icon_checks = any(_is_app_icon_change(path) for path in files)
    migrations = any(
        path.startswith(("db/migrations/", "db/regional_account_migrations/"))
        for path in files
    )
    infra = any(
        path == "scripts/deploy_gongshi_test.sh"
        or path == "scripts/sync_test_env.sh"
        or path.startswith("deploy/")
        for path in files
    )
    if frontend and icon_checks:
        classification = "frontend_and_icons"
    elif frontend:
        classification = "frontend"
    elif icon_checks:
        classification = "icon_api"
    else:
        classification = "backend_only"
    return {
        "changed_files": files,
        "changed_files_complete": True,
        "comparison_state": comparison_state,
        "change_classification": classification,
        "frontend_included": frontend,
        "icon_checks_required": icon_checks,
        "migrations_changed": migrations,
        "deploy_infrastructure_changed": infra,
    }


def _ci_gate(repository, job_id, commit_sha, expected_tree_sha=""):
    spec = _deployment_spec(repository)
    if not spec.get("private_ci"):
        return None, {"required": False, "status": "not_required"}
    job = get_job(job_id)
    if not job: return "PRIVATE_CI_JOB_NOT_FOUND", None
    if job.get("repository") != repository: return "PRIVATE_CI_REPOSITORY_MISMATCH", job
    branch = job.get("branch")
    job_sha = job.get("commit_sha")
    is_exact_main = branch == "main" and job_sha == commit_sha
    is_tree_candidate = (
        repository == REPOSITORY
        and isinstance(branch, str)
        and branch.startswith("ai/")
        and len(branch) > len("ai/")
    )
    if branch == "main" and not is_exact_main:
        return "PRIVATE_CI_SHA_MISMATCH", job
    if branch != "main" and not is_tree_candidate:
        return "PRIVATE_CI_BRANCH_MISMATCH", job
    if job.get("profile") != spec.get("profile", PROFILE): return "PRIVATE_CI_PROFILE_MISMATCH", job
    if job.get("status") != "passed" or job.get("exit_code") != 0: return "PRIVATE_CI_NOT_PASSED", job
    if job.get("superseded_by_job_id"): return "PRIVATE_CI_SUPERSEDED", job
    if is_exact_main:
        evidence = {
            "mode": "exact_main_sha",
            "tested_commit_sha": job_sha,
            "target_commit_sha": commit_sha,
        }
    else:
        if not isinstance(job_sha, str) or not SHA_RE.fullmatch(job_sha):
            return "PRIVATE_CI_SHA_MISMATCH", job
        target_tree = expected_tree_sha or _github_commit_tree_sha(repository, commit_sha)
        ci_tree = _private_ci_tree_sha(job)
        source_tree = _github_commit_tree_sha(repository, job_sha)
        if (
            not isinstance(target_tree, str)
            or not SHA_RE.fullmatch(target_tree)
            or not isinstance(source_tree, str)
            or not SHA_RE.fullmatch(source_tree)
        ):
            return "PRIVATE_CI_TREE_UNAVAILABLE", job
        if not SHA_RE.fullmatch(ci_tree):
            return "PRIVATE_CI_TREE_EVIDENCE_MISSING", job
        if ci_tree != source_tree or source_tree != target_tree:
            return "PRIVATE_CI_TREE_MISMATCH", job
        evidence = {
            "mode": "tree_equivalent_pr",
            "tested_commit_sha": job_sha,
            "tested_tree_sha": ci_tree,
            "target_commit_sha": commit_sha,
            "target_tree_sha": target_tree,
        }
    return None, {**job, "deployment_ci_evidence": evidence}


def plan_test_deployment(repository, environment, commit_sha, private_ci_job_id, scope=SCOPE, expected_current_release_id="", allow_deploy_infrastructure_changes=False, artifact_id=""):
    if artifact_id and os.environ.get("MYGITHUB10_ARTIFACT_DEPLOY_ENABLED", "false").lower() not in {"1", "true", "yes", "on"}: return {"ok": False, "error_code": "FEATURE_DISABLED", "ready": False}
    reason = _validate_common(repository, environment, scope, commit_sha)
    if reason: return {"ok": True, "ready": False, "reasons": [reason]}
    reasons = []
    try:
        main_sha, commit_files = _repo_state(repository, commit_sha)
    except Exception as exc:
        return {"ok": True, "ready": False, "reasons": ["GITHUB_STATE_UNAVAILABLE"], "message": str(exc)}
    if commit_sha != main_sha:
        reasons.append("COMMIT_NOT_CURRENT_MAIN")
    ci_reason, ci_job = _ci_gate(repository, private_ci_job_id, commit_sha)
    if ci_reason:
        reasons.append(ci_reason)
    artifact = None
    if artifact_id:
        from app.attestation_registry import validate_artifact
        artifact_result = validate_artifact(artifact_id, repository=repository, branch="main", commit_sha=commit_sha, tree_sha="", private_ci_job_id=private_ci_job_id)
        artifact = artifact_result.get("artifact") if artifact_result.get("ok") else None
        if not artifact_result.get("ok"):
            reasons.append(artifact_result.get("error_code", "ARTIFACT_INVALID"))
    spec = _deployment_spec(repository)
    # A P2P deployment must reference a reviewed script at the exact main SHA.
    # An explicit repository policy alone never makes the queue executable.
    if repository == P2P_REPOSITORY:
        try:
            item = _get_gh().get_repo(repository).get_contents(spec["script"], ref=commit_sha)
            if isinstance(item, list) or getattr(item, "type", None) != "file":
                reasons.append("P2P_DEPLOY_SCRIPT_UNAVAILABLE")
        except Exception:
            reasons.append("P2P_DEPLOY_SCRIPT_UNAVAILABLE")

    if repository == XYZL_REPOSITORY:
        # Explicit policy is not enough: the exact main commit must contain the reviewed executor.
        try:
            item = _get_gh().get_repo(repository).get_contents(spec["script"], ref=commit_sha)
            if isinstance(item, list) or getattr(item, "type", None) != "file":
                reasons.append("XYZL_DEPLOY_SCRIPT_UNAVAILABLE")
        except Exception:
            reasons.append("XYZL_DEPLOY_SCRIPT_UNAVAILABLE")

    snapshot = _status_snapshot(repository) or {}
    current_release, _ = _release_snapshot(snapshot)
    component_scope = _deployment_change_scope(repository, commit_sha, current_release)
    if repository == REPOSITORY:
        files = component_scope["changed_files"]
        if not component_scope["changed_files_complete"]:
            # Retain the target commit's own files for diagnostics; component gates
            # remain fullstack and infrastructure/migration-sensitive above.
            files = commit_files
        infra_changed = component_scope["deploy_infrastructure_changed"]
        migrations_changed = component_scope["migrations_changed"]
    else:
        # Preserve each other repository's existing fixed-contract file checks.
        files = commit_files
        infra_changed = any(
            path == spec.get("script")
            or path == "scripts/deploy_gongshi_test.sh"
            or path == "scripts/sync_test_env.sh"
            or path.startswith("deploy/")
            for path in files
        )
        migrations_changed = any(path.startswith("bed-admin-go/migrations/") for path in files) if repository == XYZL_REPOSITORY else any(path.startswith("db/migrations/") for path in files)
    if infra_changed and not allow_deploy_infrastructure_changes:
        reasons.append("DEPLOY_INFRASTRUCTURE_CHANGE_REQUIRES_EXPLICIT_ALLOW")
    current_release_id = (current_release or {}).get("release_id")
    if expected_current_release_id and current_release_id != expected_current_release_id:
        reasons.append("CURRENT_RELEASE_CHANGED")
    frontend_included = component_scope["frontend_included"]
    icon_checks_required = component_scope["icon_checks_required"]
    frontend_components = (
        []
        if not frontend_included or repository in ("frankichen/auto_gupiao", P2P_REPOSITORY)
        else ["admin", "newadmin", "root", "app", "h5", "tester", "docs", "openapi"]
    )
    if repository == XYZL_REPOSITORY:
        frontend_components = ["bed-admin-frontend"]
    if repository == P2P_REPOSITORY:
        restart_services = ["p2p-lab"]
        health_endpoints = ["loopback-only-udp-smoke"]
    elif repository == XYZL_REPOSITORY:
        restart_services = ["bed-admin-go", "bed-admin-frontend"]
        health_endpoints = ["/readyz", "/"]
    elif repository == "frankichen/auto_gupiao":
        restart_services = ["auto-gupiao"]
        health_endpoints = ["/"]
    elif repository == REPOSITORY and not frontend_included:
        restart_services = ["api", "worker", "scheduler"]
        health_endpoints = ["/public/v1/health"]
    else:
        restart_services = ["api", "worker", "scheduler", "web"]
        health_endpoints = ["/public/v1/health", "/nginx-health", "/", "/app/", "/h5/", "/admin/", "/newadmin/", "/tester/", "/docs/"]

    return {
        "ok": True,
        "ready": not reasons,
        "reasons": reasons,
        "repository": repository,
        "environment": environment,
        "commit_sha": commit_sha,
        "exact_main_sha": main_sha,
        "private_ci": ci_job,
        "current_release_id": current_release_id,
        "previous_release_id": snapshot.get("previous_release_id"),
        "current_git_sha": (current_release or {}).get("git_sha"),
        "current_release_path": (current_release or {}).get("current_release_path"),
        "target_release_id": f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{commit_sha[:12]}",
        "changed_files": files,
        "changed_files_complete": component_scope["changed_files_complete"],
        "comparison_state": component_scope["comparison_state"],
        "change_classification": component_scope["change_classification"],
        "frontend_included": frontend_included,
        "icon_checks_required": icon_checks_required,
        "migrations_changed": migrations_changed,
        "deploy_infrastructure_changed": infra_changed,
        "artifact_id": artifact_id or None,
        "artifact": artifact,
        "backend_components": ["bed-admin-go"] if repository == XYZL_REPOSITORY else (["p2p-gateway", "p2p-signaling"] if repository == P2P_REPOSITORY else ([] if repository == "frankichen/auto_gupiao" else ["lenshub-api", "lenshub-worker", "lenshub-scheduler", "lenshub-admin-bootstrap", "goose"])),
        "frontend_components": frontend_components,
        "restart_services": restart_services,
        "health_endpoints": health_endpoints,
        "rollback_plan": "flock 后恢复 previous current；不执行 goose down，不删除 release",
        "expected_current_release_id": expected_current_release_id,
    }

def start_test_deployment(repository, environment, commit_sha, private_ci_job_id, scope=SCOPE, expected_current_release_id="", allow_deploy_infrastructure_changes=False, force_redeploy=False, confirm=False, requested_by="mcp", artifact_id=""):
    if artifact_id and os.environ.get("MYGITHUB10_ARTIFACT_DEPLOY_ENABLED", "false").lower() not in {"1", "true", "yes", "on"}: return _error_response("FEATURE_DISABLED", "artifact deployment is disabled")
    if not confirm: return _error_response("CONFIRM_REQUIRED", "confirm must be true")
    plan = plan_test_deployment(repository, environment, commit_sha, private_ci_job_id, scope, expected_current_release_id, allow_deploy_infrastructure_changes, artifact_id)
    if not plan.get("ready"):
        return {**plan, "error": {"code": plan.get("reasons", ["NOT_READY"])[0]}}
    if not private_ci_job_id and not _deployment_spec(repository).get("private_ci"):
        private_ci_job_id = "not_required"
    init_deployment_db(); db = _get_deploy_db()
    with _lock:
        active = db.execute("SELECT deployment_id FROM deployments WHERE environment=? AND status IN ('queued','claimed','running','preparing','building','uploading','migrating','switching','verifying','cancel_requested')", (environment,)).fetchone()
        if active:
            return _error_response("DEPLOYMENT_ALREADY_ACTIVE", "another deployment is active", details={"deployment_id": active[0]})
        if not force_redeploy and db.execute("SELECT 1 FROM deployments WHERE environment=? AND commit_sha=? AND status='passed'", (environment, commit_sha)).fetchone():
            return _error_response("ALREADY_DEPLOYED", "same SHA already passed")
        deployment_id = "dep_" + uuid.uuid4().hex
        now = _now()
        db.execute(
            "INSERT INTO deployments(deployment_id,repository,environment,commit_sha,private_ci_job_id,requested_scope,current_release_before,target_release,status,created_at,updated_at,requested_by,frontend_included,icon_checks_required,artifact_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                deployment_id, repository, environment, commit_sha, private_ci_job_id,
                scope, plan.get("current_release_id"), plan["target_release_id"], "queued",
                now, now, requested_by, int(bool(plan.get("frontend_included"))),
                int(bool(plan.get("icon_checks_required"))), artifact_id or None,
            ),
        )
        db.commit()
    return {
        "ok": True,
        "deployment_id": deployment_id,
        "status": "queued",
        "target_release_id": plan["target_release_id"],
        "frontend_included": plan.get("frontend_included", True),
        "icon_checks_required": plan.get("icon_checks_required", False),
        "change_classification": plan.get("change_classification", "fixed_repository_contract"),
        "message": "queued for private-deploy-agent",
    }

def get_test_deployment(deployment_id):
    init_deployment_db(); row = _get_deploy_db().execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    deployment = _row(row)
    # Current release identity is authoritative in the verified registry/status
    # snapshot, not in a possibly stale deployment row.  Keep this response
    # consistent with environment status, planning, and release listing.
    snapshot = _status_snapshot(deployment["repository"]) or {}
    current, _ = _release_snapshot(snapshot)
    if current:
        deployment.update({
            "current_release_id": current.get("release_id"),
            "current_git_sha": current.get("git_sha"),
            "current_release_path": current.get("current_release_path"),
            "previous_release_id": snapshot.get("previous_release_id"),
        })
    return {"ok": True, "deployment": deployment}


def get_test_deployment_logs(deployment_id, offset=0, limit=200):
    init_deployment_db(); row = _get_deploy_db().execute("SELECT log_text FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row: return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    text = row[0] or ""; raw = text.encode("utf-8"); page_bytes = raw[offset:offset + min(max(limit, 1), 100000)]
    page = page_bytes.decode("utf-8", errors="replace")
    next_offset = offset + len(page_bytes) if offset + len(page_bytes) < len(raw) else None
    return {"ok": True, "deployment_id": deployment_id, "offset": offset, "limit": limit, "content": page, "next_offset": next_offset, "total_bytes": len(raw)}


def append_deployment_log_batch(deployment_id: str, batch_id: str, content: str) -> dict:
    """Append one idempotent log batch in one SQLite transaction."""
    if not batch_id or not content:
        return _error_response("INVALID_LOG_BATCH", "batch_id and content are required")
    init_deployment_db(); db = _get_deploy_db()
    row = db.execute("SELECT log_text, log_revision FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    duplicate = db.execute("SELECT 1 FROM deployment_log_batches WHERE deployment_id=? AND batch_id=?", (deployment_id, batch_id)).fetchone()
    if duplicate:
        return {"ok": True, "idempotent": True, "deployment_id": deployment_id, "revision": int(row["log_revision"] or 0)}
    log_text, revision = _append_deployment_log(db, row, content)
    now = _now()
    db.execute("INSERT INTO deployment_log_batches(deployment_id,batch_id,created_at) VALUES(?,?,?)", (deployment_id, batch_id, now))
    db.execute("UPDATE deployments SET log_text=?,log_revision=?,updated_at=? WHERE deployment_id=?", (log_text, revision, now, deployment_id))
    db.commit()
    return {"ok": True, "idempotent": False, "deployment_id": deployment_id, "revision": revision}


def wait_test_deployment(deployment_id: str, timeout_seconds: int = 55, last_known_status: str = "",
                         last_known_step: str = "", last_known_revision: int = 0) -> dict:
    """Long-poll deployment metadata without returning logs or lease material."""
    timeout = min(max(int(timeout_seconds), 1), 55)
    started = time.monotonic()
    while True:
        init_deployment_db(); db = _get_deploy_db()
        row = db.execute("SELECT status,current_step,log_revision FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
        if not row:
            return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
        status = row["status"]
        step = row["current_step"]
        revision = int(row["log_revision"] or 0)
        terminal = status in {"passed", "failed", "cancelled", "rollback_failed", "rolled_back"}
        changed = status != last_known_status or step != last_known_step or revision != int(last_known_revision or 0)
        if changed or terminal or time.monotonic() - started >= timeout:
            return {"ok": True, "changed": changed, "timed_out": not changed and not terminal,
                    "deployment_id": deployment_id, "status": status, "current_step": step,
                    "revision": revision, "terminal": terminal,
                    "elapsed_seconds": round(time.monotonic() - started, 3)}
        time.sleep(min(0.5, max(0.05, timeout - (time.monotonic() - started))))


def get_test_deployment_log_tail(deployment_id: str, lines: int = 100) -> dict:
    init_deployment_db(); row = _get_deploy_db().execute("SELECT log_text FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    safe_lines = min(max(int(lines), 1), 500)
    content = "\n".join((row[0] or "").splitlines()[-safe_lines:])
    return {"ok": True, "deployment_id": deployment_id, "lines": safe_lines, "content": content}


def list_delegated_deployments(repository="", environment=""):
    init_deployment_db()
    clauses = ["""((status IN ('running','claimed') AND current_step='claimed')
        OR (repository=? AND environment=? AND requested_scope=? AND status='cancel_requested'
            AND cancel_requested=1 AND current_step='claimed' AND log_revision=1))"""]
    params = [REPOSITORY, ENVIRONMENT, SCOPE]
    if repository:
        clauses.append("repository=?")
        params.append(repository)
    else:
        allowed = _deployable_repositories()
        if not allowed:
            return []
        clauses.append("repository IN (" + ",".join("?" for _ in allowed) + ")")
        params.extend(allowed)
    if environment:
        clauses.append("environment=?")
        params.append(environment)
    rows = _get_deploy_db().execute(
        "SELECT * FROM deployments WHERE " + " AND ".join(clauses) + " ORDER BY created_at",
        params,
    ).fetchall()
    return [_row(row) for row in rows]


def list_test_deployments(repository="", environment="", commit_sha="", status="", limit=20, offset=0):
    init_deployment_db(); clauses=[]; params=[]
    for col, value in (("repository",repository),("environment",environment),("commit_sha",commit_sha),("status",status)):
        if value: clauses.append(col+"=?"); params.append(value)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = _get_deploy_db().execute("SELECT * FROM deployments" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?", (*params, min(max(limit, 1), 100), max(offset,0))).fetchall()
    return {"ok": True, "items": [_row(row) for row in rows], "limit": limit, "offset": offset}


def cancel_test_deployment(deployment_id):
    init_deployment_db()
    db = _get_deploy_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        db.rollback()
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    if row["status"] in ("passed", "failed", "rolled_back", "cancelled", "rollback_failed"):
        db.rollback()
        return _error_response("DEPLOYMENT_NOT_CANCELLABLE", "deployment already finished")
    if row["status"] == "cancel_requested":
        db.rollback()
        return get_test_deployment(deployment_id)
    now = _now()
    if row["status"] == "queued":
        db.execute(
            "UPDATE deployments SET status='cancelled',current_step='cancelled',"
            "cancel_requested=1,cancel_requested_at=?,finished_at=?,updated_at=? WHERE deployment_id=?",
            (now, now, now, deployment_id),
        )
    else:
        db.execute(
            "UPDATE deployments SET status='cancel_requested',cancel_requested=1,"
            "cancel_requested_at=COALESCE(cancel_requested_at,?),updated_at=? WHERE deployment_id=?",
            (now, now, deployment_id),
        )
    db.commit()
    return get_test_deployment(deployment_id)



def _verified_successor_for_unstarted_cancel(db, row, current):
    """Only a separately PASSED, later-finished release of the SAME SHA is safe.

    A different deployment may have completed while this one stayed unstarted
    at claimed. Do not treat arbitrary current-release drift as proof.
    The authenticated WSL executor must independently prove checkout absence.
    """
    if (not current
            or not row["cancel_requested_at"]
            or not current.get("release_id")
            or current.get("release_id") in (row["current_release_before"], row["target_release"])
            or current.get("git_sha") != row["commit_sha"]
            or current.get("repository") != row["repository"]
            or current.get("environment") != row["environment"]
            or current.get("status") != "passed"
            or not all(current.get(k) is True for k in (
                "manifest_verified", "checksum_verified", "health_verified", "services_healthy"
            ))
            or Path(str(current.get("current_release_path") or "")).name != current.get("release_id")):
        return None
    # Require a separately completed deployment AFTER cancellation was requested.
    return db.execute(
        """SELECT deployment_id FROM deployments
           WHERE deployment_id<>? AND repository=? AND environment=? AND requested_scope=?
             AND status='passed' AND commit_sha=? AND target_release=?
             AND current_release_path=? AND finished_at IS NOT NULL
             AND finished_at>=?
           ORDER BY finished_at DESC LIMIT 1""",
        (
            row["deployment_id"], row["repository"], row["environment"], row["requested_scope"],
            row["commit_sha"], current["release_id"], current["current_release_path"],
            row["cancel_requested_at"],
        ),
    ).fetchone()

def acknowledge_cancelled_deployment(
    deployment_id: str, expected_log_revision: int, expected_current_release_id: str,
    expected_commit_sha: str, workspace_absent: bool = False,
    expected_claim_generation: int | None = None,
) -> dict:
    """Finalize only the authenticated executor's provably unstarted cancellation.

    The executor checks that its immutable deployment checkout path does not exist.
    The controller independently guards claim/progress CAS and retained release.
    Expiration alone never releases a deployment lock.
    """
    if workspace_absent is not True:
        return _error_response("DEPLOYMENT_WORKSPACE_EVIDENCE_REQUIRED", "WSL checkout absence not confirmed")
    init_deployment_db()
    db = _get_deploy_db()
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT * FROM deployments WHERE deployment_id=?", (deployment_id,)).fetchone()
    if not row:
        db.rollback()
        return _error_response("DEPLOYMENT_NOT_FOUND", "deployment not found")
    if row["status"] == "cancelled":
        db.rollback()
        return {"ok": True, "idempotent": True, "deployment": _row(row)}
    if (row["repository"] != REPOSITORY or row["environment"] != ENVIRONMENT
            or row["requested_scope"] != SCOPE or row["status"] != "cancel_requested"
            or not row["cancel_requested"] or row["current_step"] != "claimed"
            or int(row["log_revision"] or 0) != 1
            or DELEGATED_CLAIM_MARKER not in (row["log_text"] or "")):
        db.rollback()
        return _error_response("DEPLOYMENT_CANCEL_ACK_UNSAFE", "execution progress or delegated proof invalid")
    if (int(expected_log_revision) != int(row["log_revision"])
            or expected_current_release_id != row["current_release_before"]
            or expected_commit_sha != row["commit_sha"]):
        db.rollback()
        return _error_response("DEPLOYMENT_CANCEL_ACK_IDENTITY_MISMATCH", "deployment identity changed")
    keys = row.keys()
    if "claim_owner" in keys and row["claim_owner"] not in (None, "private-deploy-agent"):
        db.rollback()
        return _error_response("DEPLOYMENT_CANCEL_ACK_OWNER_MISMATCH", "claim owner changed")
    if "claim_generation" in keys and row["claim_generation"] is not None:
        if expected_claim_generation is None or int(expected_claim_generation) != int(row["claim_generation"]):
            db.rollback()
            return _error_response("DEPLOYMENT_CANCEL_ACK_GENERATION_MISMATCH", "claim generation changed")
    now = _now()
    if "lease_expires_at" in keys and row["lease_expires_at"] is not None and row["lease_expires_at"] > now:
        db.rollback()
        return _error_response("DEPLOYMENT_LEASE_ACTIVE", "claim lease has not expired")
    cancelled_at = row["cancel_requested_at"] or row["updated_at"]
    if cancelled_at is None or now - cancelled_at < CANCEL_ACK_GRACE_SECONDS:
        db.rollback()
        return _error_response("DEPLOYMENT_CANCEL_ACK_GRACE", "cancellation grace not elapsed")
    current, _ = _release_snapshot(_status_snapshot(row["repository"]) or {})
    original_unchanged = (
        current is not None
        and bool(row["current_release_before"])
        and current.get("release_id") == row["current_release_before"]
        and current.get("git_sha") != row["commit_sha"]
        and all(current.get(k) is True for k in (
            "manifest_verified", "checksum_verified", "health_verified", "services_healthy"
        ))
    )
    successor = None if original_unchanged else _verified_successor_for_unstarted_cancel(db, row, current)
    if not original_unchanged and not successor:
        db.rollback()
        return _error_response("DEPLOYMENT_RELEASE_DRIFT",
                               "original verified release or independent successor unavailable")
    reason = ("wslexecutor_unstarted_cancel_ack_after_successor"
              if successor else "wslexecutor_unstarted_cancel_ack")
    message = ("WSL confirmed no checkout; independently completed deployment "
               + successor["deployment_id"] + " owns current verified release; cancelled"
               if successor else
               "WSL confirmed no deployment checkout; verified previous release unchanged; cancelled")
    log_text, revision = _append_deployment_log(db, row, message)
    changed = db.execute(
        """UPDATE deployments
           SET status='cancelled',current_step='cancelled',finished_at=?,updated_at=?,
               reconciled_at=?,reconciliation_reason=?,
               error_code='CANCELLED_BEFORE_EXECUTION',error_message='confirmed no WSL checkout',
               log_revision=?,log_text=?
           WHERE deployment_id=? AND status='cancel_requested'
             AND current_step='claimed' AND cancel_requested=1 AND log_revision=? AND commit_sha=?""",
        (now, now, now, reason, revision, log_text, deployment_id, row["log_revision"], row["commit_sha"]),
    )
    if changed.rowcount != 1:
        db.rollback()
        return _error_response("DEPLOYMENT_CANCEL_ACK_CONFLICT", "concurrent deployment callback")
    db.commit()
    result = get_test_deployment(deployment_id)
    result["idempotent"] = False
    return result


def _status_snapshot(repository=""):
    path = _deployment_status_path(repository) if repository else os.environ.get("DEPLOY_STATUS_FILE", "/data/gongshi-test-status.json")
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        # 仅接受状态摘要，拒绝把 env/credential 内容带回 MCP。
        value.pop("env", None); value.pop("secrets", None); value.pop("credentials", None)
        return value
    except (OSError, ValueError):
        return None


def _release_snapshot(snapshot: dict) -> tuple[dict | None, list[dict]]:
    """Normalize current/release data so all deployment tools share one source."""
    current_id = snapshot.get("current_release_id")
    previous_id = snapshot.get("previous_release_id")
    raw = snapshot.get("releases") or snapshot.get("release_registry") or []
    releases = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not item.get("release_id") or item.get("is_incoming"):
            continue
        if not item.get("manifest_verified") or not item.get("checksum_verified") or not item.get("health_verified"):
            continue
        if Path(str(item.get("current_release_path") or "")).name != item.get("release_id"):
            continue
        normalized = dict(item)
        normalized["is_current"] = normalized.get("release_id") == current_id
        normalized["is_previous"] = normalized.get("release_id") == previous_id
        releases.append(normalized)
    current = next((item for item in releases if item.get("release_id") == current_id), None)
    # A status file may be stale or may only contain a claimed target.  Never
    # promote that claim to an authoritative current release without proof
    # from manifest/checksum/health verification.
    if (current_id and current is None
            and Path(str(snapshot.get("current_release_path") or "")).name == current_id
            and all(snapshot.get(key) is True for key in (
                "manifest_verified", "checksum_verified", "health_verified"
            ))):
        current = {
            "release_id": current_id,
            "repository": snapshot.get("repository", REPOSITORY),
            "environment": snapshot.get("environment", ENVIRONMENT),
            "git_sha": snapshot.get("current_git_sha"),
            "current_release_path": snapshot.get("current_release_path"),
            "is_current": True,
            "is_previous": False,
            "manifest_verified": bool(snapshot.get("manifest_verified")),
            "checksum_verified": bool(snapshot.get("checksum_verified")),
            "health_verified": bool(snapshot.get("health_verified")),
            "status": "passed" if snapshot.get("health_verified") else "unknown",
        }
        releases.insert(0, current)
    return current, releases


def get_test_environment_status(repository, environment):
    spec = _deployment_spec(repository)
    reason = _validate_common(repository, environment, spec.get("scope", SCOPE), "0" * 40)
    if reason == "INVALID_COMMIT_SHA": reason = None
    if reason: return _error_response(reason, "repository, environment or scope is not allowed")
    snapshot = _status_snapshot(repository) or {}
    current, releases = _release_snapshot(snapshot)
    status = dict(snapshot)
    status.update({
        "current_release_id": (current or {}).get("release_id"),
        "current_git_sha": (current or {}).get("git_sha") or status.get("current_git_sha"),
        "current_release_path": (current or {}).get("current_release_path") or status.get("current_release_path"),
        "source": "verified_release_registry" if current else status.get("source", "status_file"),
        "verified_at": status.get("verified_at") or status.get("updated_at"),
        "releases": releases,
    })
    return {"ok": True, "environment": environment, "status_available": bool(snapshot), "status": status or {"current_release_id": None, "message": "deploy worker status is not configured"}}


def list_test_releases(repository, environment, limit=20):
    spec = _deployment_spec(repository)
    if not spec: return _error_response("REPOSITORY_NOT_ALLOWED", "repository is not allowed")
    if environment != spec.get("environment"): return _error_response("ENVIRONMENT_NOT_ALLOWED", "environment is not allowed")
    snapshot = _status_snapshot(repository) or {}
    _, releases = _release_snapshot(snapshot)
    return {"ok": True, "items": releases[:min(max(limit, 1), 100)]}


def rollback_test_deployment(repository, environment, target_release_id, expected_current_release_id, confirm=False, requested_by="mcp"):
    if repository == P2P_REPOSITORY:
        return _error_response("P2P_LAB_ROLLBACK_NOT_IMPLEMENTED", "P2P lab rollback requires an independently verified contract")
    if not confirm: return _error_response("CONFIRM_REQUIRED", "confirm must be true")
    spec = _deployment_spec(repository)
    if not spec: return _error_response("REPOSITORY_NOT_ALLOWED", "repository is not allowed")
    if environment != spec.get("environment"): return _error_response("ENVIRONMENT_NOT_ALLOWED", "environment is not allowed")
    snapshot = _status_snapshot(repository) or {}
    current = snapshot.get("current_release_id")
    if not current: return _error_response("ENVIRONMENT_STATUS_UNAVAILABLE", "deploy worker status is unavailable")
    if current != expected_current_release_id: return _error_response("CURRENT_RELEASE_CHANGED", "current release changed", details={"current_release_id": current})
    if target_release_id == current: return _error_response("TARGET_IS_CURRENT", "target release is already current")
    _, verified_releases = _release_snapshot(snapshot)
    releases = {r.get("release_id"): r for r in verified_releases}
    target = releases.get(target_release_id)
    if not target: return _error_response("RELEASE_NOT_FOUND", "target release not found")
    if not target.get("checksum_verified"): return _error_response("RELEASE_CHECKSUM_FAILED", "target release checksum is not verified")
    init_deployment_db(); db=_get_deploy_db(); deployment_id="dep_"+uuid.uuid4().hex; now=_now()
    db.execute("INSERT INTO deployments(deployment_id,repository,environment,commit_sha,private_ci_job_id,requested_scope,current_release_before,target_release,status,created_at,requested_by,frontend_included) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)", (deployment_id,repository,environment,target.get("git_sha", ""),"not_applicable", "rollback", current,target_release_id,"queued",now,requested_by))
    db.commit()
    return {"ok": True, "deployment_id": deployment_id, "type": "rollback", "status": "queued", "target_release_id": target_release_id}
