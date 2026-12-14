#!/bin/bash
# 无人值守部署脚本：将本次 private CI 修复部署到 worker 并预热共享缓存。
#
# 背景（2026-08-06 一批修复）：
#   1. 取消监控/强制回收（cancel_event + kill_job 前缀回收）
#   2. Go setup 失败短路（mod_download 失败后不再跑 migrate）
#   3. node-chromium 受控运行时（浏览器 smoke 用含 Chromium 系统库的镜像）
#   4. Go 模块缓存跨 job 共享（CACHE_MAP["go"]，避免每次冷下载）
#   5. heartbeat 用 lease_token 续期（修复 lease 必然过期 bug）
#
# 用法（root）：
#   bash /path/to/deploy-private-ci-fixes.sh
# 或从仓库根：
#   bash services/private-ci-agent/deploy/apply-fixes.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
AGENT_DIR="/srv/private-ci/agent"
CIWORKER_UID=1500

GITHUB_APP_ID_FILE="${MYGITHUB12_GITHUB_APP_ID_FILE:-/opt/github-action-service/secrets/mygithub12_github_app_id}"
GITHUB_APP_INSTALLATION_ID_FILE="${MYGITHUB12_GITHUB_APP_INSTALLATION_ID_FILE:-/opt/github-action-service/secrets/mygithub12_github_app_installation_id}"
GITHUB_APP_PRIVATE_KEY_SOURCE="${MYGITHUB12_GITHUB_APP_PRIVATE_KEY_FILE:-/opt/github-action-service/secrets/mygithub12_github_app_private_key}"
GITHUB_APP_PRIVATE_KEY_TARGET="/run/secrets/mygithub12_github_app_private_key"

log() { echo "[deploy] $*"; }
die()  { echo "[deploy] FAIL: $*" >&2; exit 1; }

DEPLOY_FAILURE_MODE="${MYGITHUB12_DEPLOY_FAILURE_MODE:-auto-rollback}"
case "${DEPLOY_FAILURE_MODE}" in
    auto-rollback|fail-stop) ;;
    *) die "invalid MYGITHUB12_DEPLOY_FAILURE_MODE; allowed values: auto-rollback, fail-stop" ;;
esac
log "Controller failure mode: ${DEPLOY_FAILURE_MODE}"

handle_controller_failure() {
    local stage="$1"
    local message="$2"

    if [ "${DEPLOY_FAILURE_MODE}" = "auto-rollback" ]; then
        docker rm -f github-action-service >/dev/null 2>&1 || true
        docker rename "${ROLLBACK_CONTAINER}" github-action-service || true
        docker start github-action-service || true
        die "${message}; rollback started"
    fi

    local failed_container="not-created"
    if docker inspect github-action-service >/dev/null 2>&1; then
        failed_container="github-action-service"
    fi
    log "AUTO_ROLLBACK_DISABLED"
    log "FAILURE_STAGE=${stage}"
    log "ROLLBACK_CONTAINER=${ROLLBACK_CONTAINER}"
    if [ "${failed_container}" = "not-created" ]; then
        log "FAILED_CONTROLLER_CONTAINER=not-created"
    else
        log "FAILED_CONTROLLER_CONTAINER=${failed_container} (preserved for diagnostics)"
    fi
    log "MANUAL_RECOVERY_REQUIRES_AUTHORIZATION: 人工恢复需要另行授权"
    die "${message}; automatic rollback disabled"
}

run_ciworker_preheat() {
    local worker_id=""
    local -a worker_environment=()
    if [ "${1:-}" = "--worker-id" ]; then
        [ "$#" -ge 3 ] || die "run_ciworker_preheat requires a worker id and command"
        worker_id="$2"
        shift 2
        worker_environment=("--setenv=PRIVATE_CI_WORKER_ID=${worker_id}")
    fi
    systemd-run --quiet --wait --pipe --collect \
        --property=User=ciworker \
        --property=Group=ciworker \
        --setenv=HOME=/home/ciworker \
        --setenv=XDG_RUNTIME_DIR=/run/user/1500 \
        --setenv=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1500/bus \
        --setenv=PYTHONPATH="${AGENT_DIR}" \
        "${worker_environment[@]}" \
        "$@"
}

# Same-SHA post-switch recovery. The Controller only queues this mode when a prior
# exact-target deployment failed after reaching the switch boundary and the live
# runtime still reports the target SHA. The fixed Executor already exports the
# verified current-build CAS as MYGITHUB12_EXPECTED_PARENT_BUILD_SHA.
TARGET_BUILD_SHA="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
EXPECTED_PARENT_BUILD_SHA="${MYGITHUB12_EXPECTED_PARENT_BUILD_SHA:-}"
if [ -n "${EXPECTED_PARENT_BUILD_SHA}" ] && [ "${EXPECTED_PARENT_BUILD_SHA}" = "${TARGET_BUILD_SHA}" ]; then
    log "DX2_RECOVERY_MODE=post_switch_same_sha"

    if ! touch "${AGENT_DIR}/.wtest" 2>/dev/null; then
        log "Remounting / read-write for post-switch recovery"
        mount -o remount,rw / || die "cannot remount / rw"
        touch "${AGENT_DIR}/.wtest" 2>/dev/null || die "agent dir still not writable after remount"
        rm -f "${AGENT_DIR}/.wtest"
    fi

    command -v systemd-run >/dev/null 2>&1 || die "systemd-run is required for ciworker preheat broker"
    RECOVERY_BROKER_UID="$(run_ciworker_preheat /usr/bin/id -u)" || die "ciworker preheat broker probe failed"
    [ "${RECOVERY_BROKER_UID}" = "${CIWORKER_UID}" ] || die "ciworker preheat broker returned unexpected uid"

    RECOVERY_WORKER_IDS_OUTPUT="$(
        PYTHONPATH="${AGENT_DIR}" python3 -m private_ci_agent.go_cache --list-worker-ids
    )" || die "cannot load installed private CI Worker allowlist"
    [ -n "${RECOVERY_WORKER_IDS_OUTPUT}" ] || die "private CI Worker allowlist is empty"
    mapfile -t RECOVERY_WORKER_IDS <<< "${RECOVERY_WORKER_IDS_OUTPUT}"

    RECOVERY_PHASE_HEALTH="health"
    RECOVERY_PHASE_PREHEAT="preheat"
    RECOVERY_PHASE_POST_VERIFY="post_verify"
    log "DX2_PHASE=${RECOVERY_PHASE_HEALTH}"
    curl -fsS --noproxy '*' --max-time 3 http://127.0.0.1:8765/health >/dev/null \
        || die "current target controller health failed during recovery"

    log "DX2_PHASE=${RECOVERY_PHASE_PREHEAT}"
    run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-python-ci" \
        || die "Python CI image preheat failed"
    run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-node-chromium" \
        || die "Node Chromium image preheat failed"
    run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-node-chromium" --watt-media \
        || die "Watt Go media image preheat failed"
    for worker_id in "${RECOVERY_WORKER_IDS[@]}"; do
        log "Recovery preheating worker-local Go cache worker=${worker_id}"
        run_ciworker_preheat --worker-id "${worker_id}" \
            "${AGENT_DIR}/deploy/prepare-go-cache" \
            || die "go cache preheat failed for worker ${worker_id}"
    done
    run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-playwright-cache" \
        || die "Playwright cache preheat failed"

    RECOVERY_SECOND_WORKER_SERVICE="private-ci-agent@wsl-ci-02.service"
    systemctl enable --now "${RECOVERY_SECOND_WORKER_SERVICE}" \
        || die "second worker enable/start failed"
    sleep 3

    log "DX2_PHASE=${RECOVERY_PHASE_POST_VERIFY}"
    systemctl is-active --quiet private-ci-agent.service \
        || die "primary worker is not active during recovery verification"
    systemctl is-active --quiet "${RECOVERY_SECOND_WORKER_SERVICE}" \
        || die "second worker is not active during recovery verification"
    for worker_id in "${RECOVERY_WORKER_IDS[@]}"; do
        run_ciworker_preheat --worker-id "${worker_id}" \
            "${AGENT_DIR}/deploy/prepare-go-cache" --verify-only \
            || die "goose binary verification failed for worker ${worker_id}"
    done
    log "DONE. Post-switch same-SHA recovery completed without rebuilding or switching Controller."
    exit 0
fi

# ── 1. 根文件系统需要可写（当前 ro）────────────────────────
if ! touch "${AGENT_DIR}/.wtest" 2>/dev/null; then
    log "Remounting / read-write (was read-only)"
    mount -o remount,rw / || die "cannot remount / rw"
    touch "${AGENT_DIR}/.wtest" 2>/dev/null || die "agent dir still not writable after remount"
    rm -f "${AGENT_DIR}/.wtest"
fi

# ── 2. 同步 worker 代码（private-ci-agent）────────────────
log "Syncing private-ci-agent source -> ${AGENT_DIR}"
for src in "${REPO_ROOT}/services/private-ci-agent/private_ci_agent/"*.py; do
    [ -f "${src}" ] || die "private-ci-agent runtime package has no Python modules"
    f="$(basename "${src}")"
    install -o nobody -g nogroup -m 664 "${src}" "${AGENT_DIR}/private_ci_agent/${f}"
    log "  updated ${f}"
done

# 同步受审的 repository workspace allowlist。该文件只包含非敏感 CI 配置，
# Worker 以 /etc/private-ci/repositories.yml 作为本地权威覆盖。
REPOSITORY_OVERRIDES="${REPO_ROOT}/services/private-ci-agent/deploy/repositories.yml"
[ -f "${REPOSITORY_OVERRIDES}" ] || die "private CI repository overrides are missing"
install -o root -g root -m 644 "${REPOSITORY_OVERRIDES}" /etc/private-ci/repositories.yml
log "  updated /etc/private-ci/repositories.yml"

# 同步 Worker 启动、预检和部署辅助脚本
install -o nobody -g nogroup -m 755 \
    "${REPO_ROOT}/services/private-ci-agent/run-agent-with-proxy.sh" \
    "${AGENT_DIR}/run-agent-with-proxy.sh"
install -o nobody -g nogroup -m 755 \
    "${REPO_ROOT}/services/private-ci-agent/deploy/private-ci-preflight" \
    "${AGENT_DIR}/bin/private-ci-preflight"

for f in prepare-python-ci prepare-node-chromium prepare-go-cache prepare-playwright-cache; do
    src="${REPO_ROOT}/services/private-ci-agent/deploy/${f}"
    [ -f "${src}" ] || continue
    install -o nobody -g nogroup -m 755 "${src}" "${AGENT_DIR}/deploy/${f}"
    log "  updated deploy/${f}"
done
install -o nobody -g nogroup -m 644 \
    "${REPO_ROOT}/services/private-ci-agent/deploy/Dockerfile.watt-go-media" \
    "${AGENT_DIR}/deploy/Dockerfile.watt-go-media"
install -o nobody -g nogroup -m 644 \
    "${REPO_ROOT}/services/private-ci-agent/deploy/Dockerfile.node-chromium" \
    "${AGENT_DIR}/deploy/Dockerfile.node-chromium"
install -o nobody -g nogroup -m 644 \
    "${REPO_ROOT}/services/private-ci-agent/deploy/Dockerfile.python-ci" \
    "${AGENT_DIR}/deploy/Dockerfile.python-ci"

# Prepare the new image before activating workers that require it.
run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-node-chromium" --watt-media || die "Watt Go media image preheat failed"

# Worker allowlist has one Python source of truth. Reuse it for directory
# creation, Goose preheat, and post-deployment binary verification.
PRIVATE_CI_WORKER_IDS_OUTPUT="$(
    PYTHONPATH="${AGENT_DIR}" python3 -m private_ci_agent.go_cache --list-worker-ids
)" || die "cannot load private CI Worker allowlist"
[ -n "${PRIVATE_CI_WORKER_IDS_OUTPUT}" ] || die "private CI Worker allowlist is empty"
mapfile -t PRIVATE_CI_WORKER_IDS <<< "${PRIVATE_CI_WORKER_IDS_OUTPUT}"

# Android Gradle is intentionally backed by a worker-owned image: the stock
# Gradle image has no Android SDK.  Verify the immutable local runtime for
# every allowed Worker before switching the Controller.
ANDROID_GRADLE_IMAGE="localhost/private-ci-gradle-android:9.7-jdk21-api36-jdk25-v3"
for worker_id in "${PRIVATE_CI_WORKER_IDS[@]}"; do
    run_ciworker_preheat --worker-id "${worker_id}" \
        /usr/bin/podman image exists "${ANDROID_GRADLE_IMAGE}" \
        || die "Android Gradle image is not prewarmed for worker ${worker_id}"
    run_ciworker_preheat --worker-id "${worker_id}" \
        /usr/bin/podman run --rm --pull=never --network none --entrypoint /bin/sh \
        "${ANDROID_GRADLE_IMAGE}" -c \
        'test -d /opt/android-sdk/platforms/android-36 && test -x /opt/android-sdk/cmdline-tools/latest/bin/sdkmanager' \
        || die "Android SDK/API 36 runtime is incomplete for worker ${worker_id}"
done

# DX2-CI-B：legacy wsl-ci-01 保留原 unit，仅补充新状态目录写权限；
# wsl-ci-02 使用受审的实例模板。两个 Worker 的所有可写运行目录互相隔离。
install -D -o root -g root -m 644 \
    "${REPO_ROOT}/services/private-ci-agent/deploy/private-ci-agent.service.d/dx2-worker-roots.conf" \
    /etc/systemd/system/private-ci-agent.service.d/dx2-worker-roots.conf
install -o root -g root -m 644 \
    "${REPO_ROOT}/services/private-ci-agent/deploy/private-ci-agent@.service" \
    /etc/systemd/system/private-ci-agent@.service
for worker_id in "${PRIVATE_CI_WORKER_IDS[@]}"; do
    worker_root="/srv/private-ci/workers/${worker_id}"
    install -d -o ciworker -g ciworker -m 0700 \
        "${worker_root}" "${worker_root}/workspaces" "${worker_root}/cache" \
        "${worker_root}/logs" "${worker_root}/run" "${worker_root}/run/tmp"

    # Older Gradle preheats ran as the rootless container's mapped root and
    # left native-platform lock/library files owned by an unmapped UID.  The
    # runtime now deliberately executes approved containers as ciworker, so
    # repair only this persistent, writable cache before starting jobs.
    # Without this migration Gradle reports a misleading native-library load
    # failure when it cannot open libnative-platform.so.lock.
    gradle_cache="${worker_root}/cache/gradle"
    install -d -o ciworker -g ciworker -m 0770 "${gradle_cache}"
    chown -R ciworker:ciworker "${gradle_cache}"
done
systemctl daemon-reload

# 同步当前生产正在使用的 delegated deployment executor，再切换 Controller。
# Controller 新 policy 一旦上线就可能接受新仓库部署，因此 Executor 白名单
# 必须先于 Controller 切换完成并通过 systemd 存活检查，避免短暂能力分裂。
DELEGATED_DEPLOY_EXECUTOR_SOURCE="${REPO_ROOT}/services/github-action-service/scripts/deploy_executor.py"
DELEGATED_DEPLOY_EXECUTOR_TARGET="${MYGITHUB12_DELEGATED_DEPLOY_EXECUTOR_TARGET:-/home/xiaowu/work/private-ci-controller-node-workspace/scripts/deploy_executor.py}"
DELEGATED_DEPLOY_EXECUTOR_OWNER="${MYGITHUB12_DELEGATED_DEPLOY_EXECUTOR_OWNER:-xiaowu}"
DELEGATED_DEPLOY_EXECUTOR_GROUP="${MYGITHUB12_DELEGATED_DEPLOY_EXECUTOR_GROUP:-xiaowu}"
[ -f "${DELEGATED_DEPLOY_EXECUTOR_SOURCE}" ] || die "delegated deploy executor source is missing"
install -D -o "${DELEGATED_DEPLOY_EXECUTOR_OWNER}" -g "${DELEGATED_DEPLOY_EXECUTOR_GROUP}" -m 755     "${DELEGATED_DEPLOY_EXECUTOR_SOURCE}" "${DELEGATED_DEPLOY_EXECUTOR_TARGET}"
python3 -m py_compile "${DELEGATED_DEPLOY_EXECUTOR_TARGET}"     || die "delegated deploy executor syntax validation failed"
systemctl restart private-ci-deploy-executor.service     || die "delegated deploy executor restart failed"
sleep 2
systemctl is-active --quiet private-ci-deploy-executor.service     || die "delegated deploy executor is not active after update"
log "Delegated deploy executor synchronized and active"

# Fixed SXT production tools are installed from the exact controller source.
# This only installs the operator executable; it never starts a formal release.
SXT_PRODUCTION_INSTALLER="$REPO_ROOT/services/private-ci-deploy-executor/scripts/install_sxt_production_runtime.py"
python3 "$SXT_PRODUCTION_INSTALLER" --repo-root "$REPO_ROOT" --expected-sha "$TARGET_BUILD_SHA" || die "SXT production release tool installation failed"
log "Fixed SXT production release tools installed; no SXT production activation"

P2P_RUNTIME_CHANGED=1
if [ -n "${EXPECTED_PARENT_BUILD_SHA}" ] \
    && git -C "${REPO_ROOT}" cat-file -e "${EXPECTED_PARENT_BUILD_SHA}^{commit}" 2>/dev/null \
    && git -C "${REPO_ROOT}" diff --quiet "${EXPECTED_PARENT_BUILD_SHA}" "${TARGET_BUILD_SHA}" -- \
        services/private-ci-deploy-executor services/private-deploy-agent \
        ":(exclude)services/private-ci-deploy-executor/sxt_production_release/**" \
        ":(exclude)services/private-ci-deploy-executor/scripts/install_sxt_production_runtime.py" \
        ":(exclude)services/private-ci-deploy-executor/tests/test_sxt_production_release.py" \
        ":(exclude)services/private-ci-deploy-executor/tests/test_sxt_artifact_provenance.py" \
        ":(exclude)services/private-ci-deploy-executor/tests/sxt_production_release_real_nginx.py"; then
    P2P_RUNTIME_CHANGED=0
fi

if [ "${P2P_RUNTIME_CHANGED}" -eq 1 ]; then
    # P2P lab is a distinct service and a separate controller policy. Reuse only
    # the existing callback key's FILE PATH, never its value. The install helper
    # preserves all live Worker attempt-lease/claim fencing code.
    P2P_RUNTIME_INSTALLER="$REPO_ROOT/services/private-ci-deploy-executor/scripts/install_p2p_runtime.py"
    PYTHONPATH="$REPO_ROOT/services/private-ci-deploy-executor" python3 -m scripts.install_p2p_runtime || die "P2P runtime controlled installation failed"
    systemctl daemon-reload
    systemctl enable --now mygithub12-p2p-source-export.timer || die "P2P source mirror exporter timer unavailable"
    systemctl start mygithub12-p2p-source-export.service || die "P2P private CI source export failed"
    systemctl restart private-deploy-agent.service || die "P2P queue Worker restart failed"
    sleep 2
    systemctl is-active --quiet private-deploy-agent.service || die "P2P queue Worker not active"
    systemctl enable --now mygithub12-p2p-deploy-executor.service || die "P2P runner activation failed"
    sleep 2
    systemctl is-active --quiet mygithub12-p2p-deploy-executor.service || die "P2P runner not active"
    log "P2P Worker and isolated runner active; no P2P release was started"

else
    log "P2P runtime unchanged between current and target build; skipping P2P runtime synchronization"
fi

# Controller/Agent 的 attempt-lease 协议必须先升级现有 Agent，再切换 Controller。
# 新 Agent 给旧 Controller 多发送受控 header 是向后兼容的；反向顺序会让
# 旧 Agent 在 Controller 切换到严格 fencing 后无法提交 log/step/finish。
log "Restarting private-ci-agent.service before controller protocol switch"
systemctl restart private-ci-agent.service
sleep 3
systemctl is-active --quiet private-ci-agent.service || die "worker did not restart with updated protocol"

# 已经启用过的第二 Worker 也必须在 Controller 切换前加载本次 Agent 代码。
# 首次启用仍延后到 Controller 切换和共享只读资产预热之后。
SECOND_WORKER_SERVICE="private-ci-agent@wsl-ci-02.service"
if systemctl is-enabled --quiet "${SECOND_WORKER_SERVICE}"; then
    log "Restarting ${SECOND_WORKER_SERVICE} before controller protocol switch"
    systemctl restart "${SECOND_WORKER_SERVICE}"
    sleep 3
    systemctl is-active --quiet "${SECOND_WORKER_SERVICE}" || die "second worker did not restart with updated protocol"
fi

# ── 3. 预检 ciworker 降权 broker ────────────────────────────
# Infrastructure Executor 保持 NoNewPrivileges=true，不能在自身进程树里
# 直接 setuid。预热命令通过 systemd 的固定 User/Group service broker 执行。
command -v systemd-run >/dev/null 2>&1 || die "systemd-run is required for ciworker preheat broker"
CIWORKER_BROKER_UID="$(run_ciworker_preheat /usr/bin/id -u)" || die "ciworker preheat broker probe failed"
[ "${CIWORKER_BROKER_UID}" = "${CIWORKER_UID}" ] || die "ciworker preheat broker returned unexpected uid"
log "ciworker preheat broker ready (uid=${CIWORKER_BROKER_UID})"

# Web AI 超过单次 MCP 参数安全上限时，只允许把候选文件放进这个固定目录，
# 高层 put 工具只接受 basename + size/SHA256，不接受调用方提供任意宿主机路径。
# 复用 Controller 已有的 /var/lib/private-ci -> /data/private-ci 挂载，不新增
# 服务、Secret 或 Docker mount。有 docker 组时授予本地 AI 候选文件投递权限；
# 没有该组时使用 root-only 目录，不得因此阻断既有 Controller 发布路径。
CANDIDATE_DIR="/var/lib/private-ci/web-ai-candidates"
if getent group docker >/dev/null 2>&1; then
    DOCKER_GID="$(getent group docker | cut -d: -f3)"
    CANDIDATE_STATE=""
    if [ -d "${CANDIDATE_DIR}" ]; then
        CANDIDATE_STATE="$(stat -c '%u:%g:%a' "${CANDIDATE_DIR}" 2>/dev/null || true)"
    fi
    case "${CANDIDATE_STATE}" in
        "0:${DOCKER_GID}:2770"|"0:${DOCKER_GID}:770")
            log "Web AI candidate handoff directory permissions already compatible"
            ;;
        *)
            # Infrastructure Executor 使用 RestrictSUIDSGID=yes；在该沙箱内
            # 新建/纠正目录时不得尝试设置 SGID 位，否则 chmod 会返回 EPERM。
            install -d -o root -g docker -m 0770 "${CANDIDATE_DIR}"
            ;;
    esac
else
    install -d -o root -g root -m 0750 "${CANDIDATE_DIR}"
fi
log "Web AI candidate handoff directory ready"

# ── 4. 重建并重启 controller（github-action-service）────────
# 容器内代码通过镜像打包（build: .），heartbeat lease_token 修复需重建。
log "DX2_PHASE=controller_build"
log "Rebuilding github-action-service controller"
cd "${REPO_ROOT}/services/github-action-service"
BUILD_SHA="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
SERVICE_VERSION="$(sed -n 's/^SERVICE_VERSION = "\([0-9][0-9.]*\)"/\1/p' app/version.py)"
[ -n "${SERVICE_VERSION}" ] || die "SERVICE_VERSION is missing from app/version.py"
BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
export SOURCE_REPOSITORY="https://github.com/frankichen/github_mcp"
export VCS_REF="${BUILD_SHA}" SERVICE_VERSION BUILD_DATE
export MYGITHUB12_BUILD_SHA="${BUILD_SHA}" MYGITHUB10_BUILD_SHA="${BUILD_SHA}"
export MYGITHUB12_VERSION="${SERVICE_VERSION}" MYGITHUB10_VERSION="${SERVICE_VERSION}"
CONTROLLER_IMAGE="github-action-service:${BUILD_SHA}"
# Docker BuildKit runs its build steps in a separate network namespace. Use
# the host network so the build can reach the host-only proxy listener at
# 127.0.0.1:10808, and pass the proxy explicitly to apt/pip/npm layers.
DOCKER_BUILD_PROXY="${PRIVATE_CI_DOCKER_BUILD_PROXY:-http://127.0.0.1:10808}"
docker build \
    --network host \
    --build-arg "HTTP_PROXY=${DOCKER_BUILD_PROXY}" \
    --build-arg "HTTPS_PROXY=${DOCKER_BUILD_PROXY}" \
    --build-arg "ALL_PROXY=${DOCKER_BUILD_PROXY}" \
    --build-arg "http_proxy=${DOCKER_BUILD_PROXY}" \
    --build-arg "https_proxy=${DOCKER_BUILD_PROXY}" \
    --build-arg "all_proxy=${DOCKER_BUILD_PROXY}" \
    --build-arg "SOURCE_REPOSITORY=${SOURCE_REPOSITORY}" \
    --build-arg "VCS_REF=${VCS_REF}" \
    --build-arg "SERVICE_VERSION=${SERVICE_VERSION}" \
    --build-arg "BUILD_DATE=${BUILD_DATE}" \
    --tag "${CONTROLLER_IMAGE}" \
    --file Dockerfile . || die "controller build failed"

# The Controller is managed as a persistent Docker container by systemd, not
# by the historical de-hosted compose project. Preserve its env/secrets and
# data mounts, keep one exact rollback container, and bind only the local
# Tailscale address used by de Nginx.
[ -f "${GITHUB_APP_ID_FILE}" ] || die "GitHub App ID file is missing"
[ -f "${GITHUB_APP_INSTALLATION_ID_FILE}" ] || die "GitHub App installation ID file is missing"
[ -f "${GITHUB_APP_PRIVATE_KEY_SOURCE}" ] || die "GitHub App private key file is missing"
GITHUB_APP_ID="$(tr -d '[:space:]' < "${GITHUB_APP_ID_FILE}")"
GITHUB_APP_INSTALLATION_ID="$(tr -d '[:space:]' < "${GITHUB_APP_INSTALLATION_ID_FILE}")"
[[ "${GITHUB_APP_ID}" =~ ^[0-9]+$ ]] || die "GitHub App ID file is invalid"
[[ "${GITHUB_APP_INSTALLATION_ID}" =~ ^[0-9]+$ ]] || die "GitHub App installation ID file is invalid"
[ "$(stat -c '%u:%g:%a' "${GITHUB_APP_PRIVATE_KEY_SOURCE}")" = "0:0:600" ] \
    || die "GitHub App private key must be root:root mode 0600"
openssl pkey -in "${GITHUB_APP_PRIVATE_KEY_SOURCE}" -check -noout >/dev/null 2>&1 \
    || die "GitHub App private key is invalid"

ROLLBACK_CONTAINER="github-action-service-rollback-${BUILD_SHA:0:12}"
if ! docker inspect github-action-service >/dev/null 2>&1; then
    die "existing github-action-service container is missing"
fi
log "DX2_PHASE=controller_switch"
docker stop --time 30 github-action-service || die "controller stop failed"
docker rename github-action-service "${ROLLBACK_CONTAINER}" || die "controller rollback rename failed"
docker update --restart=no "${ROLLBACK_CONTAINER}" >/dev/null || true

mapfile -t CONTROLLER_MOUNT_ARGS < <(
    docker inspect "${ROLLBACK_CONTAINER}" | jq -r '
        .[0].Mounts[] |
        select(.Destination != "/run/secrets/mygithub12_fine_grained_pat") |
        select(.Destination != "/run/secrets/github_classic_pat") |
        select(.Destination != "/run/secrets/mygithub12_github_app_private_key") |
        "-v", (.Source + ":" + .Destination + (if .RW then "" else ":ro" end))'
)
CONTROLLER_MOUNT_ARGS+=(
    "-v" "${GITHUB_APP_PRIVATE_KEY_SOURCE}:${GITHUB_APP_PRIVATE_KEY_TARGET}:ro"
)
if ! docker run -d \
    --name github-action-service \
    --restart unless-stopped \
    --env-file <(docker inspect "${ROLLBACK_CONTAINER}" --format '{{range .Config.Env}}{{println .}}{{end}}' | sed -E '/^(GITHUB_AUTH_MODE|GITHUB_TOKEN|GITHUB_TOKEN_FILE|GITHUB_APP_ID|GITHUB_APP_INSTALLATION_ID|GITHUB_APP_PRIVATE_KEY_FILE|MYGITHUB12_BUILD_SHA|MYGITHUB10_BUILD_SHA|MYGITHUB12_VERSION|MYGITHUB10_VERSION|MYGITHUB12_RUNTIME_MODE|MYGITHUB10_RUNTIME_MODE)=/d') \
    --env "GITHUB_AUTH_MODE=github_app" \
    --env "GITHUB_APP_ID=${GITHUB_APP_ID}" \
    --env "GITHUB_APP_INSTALLATION_ID=${GITHUB_APP_INSTALLATION_ID}" \
    --env "GITHUB_APP_PRIVATE_KEY_FILE=${GITHUB_APP_PRIVATE_KEY_TARGET}" \
    --env "MYGITHUB12_RUNTIME_MODE=production" \
    --env "MYGITHUB12_BUILD_SHA=${BUILD_SHA}" \
    --env "MYGITHUB12_VERSION=${SERVICE_VERSION}" \
    --env "MYGITHUB10_RUNTIME_MODE=production" \
    --env "MYGITHUB10_BUILD_SHA=${BUILD_SHA}" \
    --env "MYGITHUB10_VERSION=${SERVICE_VERSION}" \
    --publish 127.0.0.1:8765:8000 \
    --publish 100.127.108.20:8765:8000 \
    "${CONTROLLER_MOUNT_ARGS[@]}" \
    "${CONTROLLER_IMAGE}"; then
    handle_controller_failure "controller_start" "controller start failed"
fi

# Linux uptime is monotonic. Bound the total startup wait, not the probe count:
# a refused connection is much faster than a 3s curl timeout.
controller_clock() {
    local uptime
    read -r uptime _ < /proc/uptime || return 1
    now_cs=$((10#${uptime/./}))
}

wait_for_controller() {
    local now_cs deadline remaining probe
    controller_clock || return 1
    deadline=$((now_cs + 18000))
    while (( now_cs < deadline )); do
        remaining=$((deadline - now_cs))
        probe=$((remaining < 300 ? remaining : 300))
        printf -v probe '%d.%02d' "$((probe / 100))" "$((probe % 100))"
        if curl -fsS --noproxy '*' --max-time "$probe" http://127.0.0.1:8765/health >/dev/null 2>&1; then
            controller_clock && (( now_cs < deadline ))
            return
        fi
        controller_clock || return 1
        (( deadline - now_cs >= 100 )) || return 1
        sleep 1
        controller_clock || return 1
    done
    return 1
}

if ! wait_for_controller; then
    docker logs --tail 80 github-action-service >&2 || true
    handle_controller_failure "controller_health" "controller health failed"
fi
log "DX2_PHASE=health"
sleep 5

# ── 5. 预热本地共享 Python CI 镜像 ─────────────────────────
log "DX2_PHASE=preheat"
log "Preheating shared Python CI image"
run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-python-ci" || die "Python CI image preheat failed"

# ── 6. 预热本地共享 Node Chromium 镜像 ─────────────────────
log "Preheating shared local Node Chromium image"
run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-node-chromium" || die "Node Chromium image preheat failed"


# ── 7. 为全部 Worker 分别预热可写 Go cache / Goose binary ───
for worker_id in "${PRIVATE_CI_WORKER_IDS[@]}"; do
    log "Preheating worker-local Go cache (goose) worker=${worker_id}"
    run_ciworker_preheat --worker-id "${worker_id}" \
        "${AGENT_DIR}/deploy/prepare-go-cache" \
        || die "go cache preheat failed for worker ${worker_id}"
done

# ── 8. 预热共享 Playwright 浏览器缓存 ──────────────────────
log "Preheating shared Playwright browser cache"
run_ciworker_preheat "${AGENT_DIR}/deploy/prepare-playwright-cache" || die "Playwright cache preheat failed"

# ── 9. Controller 已切换、共享只读资产已预热后启用第二 Worker ─
log "Ensuring ${SECOND_WORKER_SERVICE} is enabled after controller switch"
systemctl enable --now "${SECOND_WORKER_SERVICE}" || die "second worker enable/start failed"
sleep 3

# ── 10. 最终验证两个 Agent / Controller 协议切换后的运行状态 ─
log "DX2_PHASE=post_verify"
systemctl is-active --quiet private-ci-agent.service || die "primary worker is not active after controller switch"
systemctl is-active --quiet "${SECOND_WORKER_SERVICE}" || die "second worker is not active after controller switch"
for worker_id in "${PRIVATE_CI_WORKER_IDS[@]}"; do
    log "Verifying worker-local Goose binary worker=${worker_id}"
    run_ciworker_preheat --worker-id "${worker_id}" \
        "${AGENT_DIR}/deploy/prepare-go-cache" --verify-only \
        || die "goose binary verification failed for worker ${worker_id}"
done

log "DONE. Workers restarted with shared images and worker-local caches preheated."
log "Verify: journalctl -u private-ci-agent.service -u ${SECOND_WORKER_SERVICE} -n 20"
