#!/usr/bin/env bash
# ============================================================================
# InfiniCorp CI/CD 入口脚本
#
# 运行约束：
#   * 只在容器里干活：宿主机只需要 docker + bash，不装任何全局包、不改系统配置
#   * 基础镜像用本机已有的 infinicorp/sandbox:latest，绝不 pull 远程镜像
#   * 构建产物只落在挂载的工作区（build/ci/<run-id>/）或本脚本创建的命名卷
#   * 每次运行用独立 run-id 目录，绝不删除其它运行的产物
#   * 预览服务固定端口 8899（只绑 127.0.0.1）；2610 是宿主 SSH，8800/8801/5174
#     是开发端口，CI 一律不占
#   * 配置里没有密钥：LLM_* 全部是假值，测试本就离线（conftest 强制）
#
# 用法：
#   scripts/ci.sh all              # 完整流水线（默认）
#   scripts/ci.sh prep             # 构建/复用 CI 镜像
#   scripts/ci.sh lint             # Python ruff + mypy（容器内，network=none）
#   scripts/ci.sh pytest           # Python 测试（容器内，network=none）
#   scripts/ci.sh frontend         # 前端 ESLint + vue-tsc + vite build
#   scripts/ci.sh package          # 汇总产物到 build/ci/<run-id>/
#   scripts/ci.sh serve            # 起预览服务（8899），Ctrl-C 前先 stop
#   scripts/ci.sh stop             # 停掉预览容器（只动本脚本起的容器）
#   scripts/ci.sh shell            # 进容器调试
#   环境变量：CI_STAGE 之外可覆盖 CI_IMAGE / CI_BASE_IMAGE / CI_PREVIEW_PORT /
#             CI_FORCE_BUILD=1 / CI_RUN_ID
# ============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ─── 固定约定 ────────────────────────────────────────────
BASE_IMAGE="${CI_BASE_IMAGE:-infinicorp/sandbox:latest}"
CI_IMAGE="${CI_IMAGE:-infinicorp-ci:local}"
NPM_CACHE_VOL="infinicorp-ci-npm-cache"
NODE_MODULES_VOL="infinicorp-ci-node-modules"
SERVE_CONTAINER="infinicorp-ci-serve"
PREVIEW_PORT="${CI_PREVIEW_PORT:-8899}"          # CI 预览专用端口
DEPS_HASH="$(cat "$REPO_ROOT/requirements.txt" "$REPO_ROOT/requirements-dev.txt" \
             "$REPO_ROOT/docker/ci/Dockerfile" | sha256sum | cut -c1-16)"
# run-id 唯一，产物目录互不覆盖
RUN_ID="${CI_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)-pid${BASHPID}}"
ART_DIR="$REPO_ROOT/build/ci/$RUN_ID"
ART_DIR_WS="/workspace/build/ci/$RUN_ID"   # 同一目录在容器内的路径

# 假凭据：CI 不允许接触真实密钥，测试也强制不发 LLM 请求
LLM_ENV=(
  -e LLM_API_KEY="ci-fake-key-not-a-secret"
  -e LLM_API_BASE="http://127.0.0.1:1/v1"
  -e LLM_MODEL="ci-fake-model"
  -e INFINICORP_DISABLE_DOCKER=1
  -e INFINICORP_DATA_ROOT=/tmp/infinicorp-ci-data
  -e HOME=/tmp
)

log() { printf '\033[1;36m[ci]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[ci][错误]\033[0m %s\n' "$*" >&2; exit 1; }

require_docker() {
  command -v docker >/dev/null || die "没有 docker，无法运行 CI"
  docker inspect "$BASE_IMAGE" >/dev/null 2>&1 \
    || die "本机没有基础镜像 $BASE_IMAGE（CI 不会去下载它）"
}

# 统一容器参数：同 uid、挂工作区、清掉宿主环境变量干扰
# 把本脚本创建的命名卷交给当前 uid/gid（只在属主不对时递归 chown，避免每次全盘扫）
init_volume() {
  local vol="$1"
  docker run --rm --user 0 --volume "$vol:/vol" --entrypoint sh "$CI_IMAGE" -c \
    "own=\$(stat -c '%u:%g' /vol); [ \"\$own\" = '$(id -u):$(id -g)' ] || chown -R '$(id -u):$(id -g)' /vol" \
    >/dev/null
}

ci_run() {
  docker run --rm \
    --user "$(id -u):$(id -g)" \
    --volume "$REPO_ROOT:/workspace" \
    --workdir /workspace \
    "${LLM_ENV[@]}" \
    "$@"
}

# ─── 阶段 ────────────────────────────────────────────────
stage_prep() {
  require_docker
  local built_hash
  built_hash="$(docker image inspect "$CI_IMAGE" \
    --format '{{ index .Config.Labels "com.infinicorp.ci.deps-hash" }}' 2>/dev/null || true)"
  if [[ -n "$built_hash" && "$built_hash" == "$DEPS_HASH" && "${CI_FORCE_BUILD:-0}" != "1" ]]; then
    log "CI 镜像 $CI_IMAGE 依赖未变（deps-hash=$DEPS_HASH），跳过构建"
  else
    log "构建 CI 镜像 $CI_IMAGE（deps-hash=$DEPS_HASH，base=$BASE_IMAGE）"
    docker build \
      --file "$REPO_ROOT/docker/ci/Dockerfile" \
      --build-arg BASE_IMAGE="$BASE_IMAGE" \
      --build-arg CI_DEPS_HASH="$DEPS_HASH" \
      --tag "$CI_IMAGE" \
      "$REPO_ROOT"
  fi
  # 命名卷第一次是 root 所有（即便镜像 USER=1000，docker 也不会替我们 chown 空卷），
  # 用一次性 root 容器把自己创建的卷交给当前用户；只动这两个以 infinicorp-ci- 开头的卷
  docker volume create "$NPM_CACHE_VOL" >/dev/null
  docker volume create "$NODE_MODULES_VOL" >/dev/null
  init_volume "$NPM_CACHE_VOL"
  init_volume "$NODE_MODULES_VOL"
  mkdir -p "$ART_DIR"
  log "本次运行产物目录：${ART_DIR#$REPO_ROOT/}"
}

stage_lint() {
  mkdir -p "$ART_DIR"
  log "Python lint（ruff）与类型检查（mypy，容器内，--network none）"
  if ! ci_run --network none \
       -e RUFF_CACHE_DIR=/tmp/ruff-cache \
       --entrypoint ruff "$CI_IMAGE" check backend tests scripts \
       2>&1 | tee "$ART_DIR/ruff.log"; then
    die "ruff 失败，详见 ${ART_DIR#$REPO_ROOT/}/ruff.log"
  fi
  if ! ci_run --network none --entrypoint python "$CI_IMAGE" \
       -m mypy --cache-dir=/tmp/mypy-cache \
       2>&1 | tee "$ART_DIR/mypy.log"; then
    die "mypy 失败，详见 ${ART_DIR#$REPO_ROOT/}/mypy.log"
  fi
}

stage_pytest() {
  mkdir -p "$ART_DIR"
  log "Python 测试（容器内，--network none 保证不出网）"
  # PYTHONDONTWRITEBYTECODE 由基础镜像设了，宿主机工作区不会长出 __pycache__
  if ! ci_run --network none --entrypoint python "$CI_IMAGE" \
       -m pytest -q -p no:cacheprovider \
       --junitxml="$ART_DIR_WS/pytest-junit.xml" \
       "$@" 2>&1 | tee "$ART_DIR/pytest.log"; then
    die "pytest 失败，详见 ${ART_DIR#$REPO_ROOT/}/pytest.log"
  fi
}

stage_frontend() {
  mkdir -p "$ART_DIR"
  log "前端 lint + 构建（node_modules 放在命名卷 $NODE_MODULES_VOL，不动宿主的）"
  if ! ci_run \
       --volume "$NPM_CACHE_VOL:/tmp/npm-cache" \
       --volume "$NODE_MODULES_VOL:/workspace/frontend/node_modules" \
       -e npm_config_cache=/tmp/npm-cache \
       --workdir /workspace/frontend \
       --entrypoint bash "$CI_IMAGE" -c \
       'node -v && npm -v && npm ci --no-audit --no-fund && npm run lint && npm run build' \
       2>&1 | tee "$ART_DIR/frontend.log"; then
    die "前端构建失败，详见 ${ART_DIR#$REPO_ROOT/}/frontend.log"
  fi
}

stage_package() {
  mkdir -p "$ART_DIR"
  [[ -d "$REPO_ROOT/frontend/dist" ]] || die "没有 frontend/dist，先跑 frontend 阶段"
  log "归档产物到 ${ART_DIR#$REPO_ROOT/}"
  local tar="$ART_DIR/frontend-dist.tar.gz"
  tar -czf "$tar" -C "$REPO_ROOT/frontend" dist
  {
    printf 'run_id=%s\n' "$RUN_ID"
    printf 'built_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf 'git_commit=%s\n' "$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
    printf 'git_branch=%s\n' "$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    printf 'git_dirty=%s\n' "$( [[ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]] && echo yes || echo no )"
    printf 'ci_image=%s\n' "$CI_IMAGE"
    printf 'deps_hash=%s\n' "$DEPS_HASH"
    printf 'preview_port=%s\n' "$PREVIEW_PORT"
  } > "$ART_DIR/build-info.txt"
  sha256sum "$tar" > "$ART_DIR/SHA256SUMS"
  ls -l "$ART_DIR"
}

stage_serve() {
  [[ -d "$REPO_ROOT/frontend/dist" ]] || die "没有 frontend/dist，先跑 frontend 阶段"
  require_port_free
  log "起预览容器 http://127.0.0.1:$PREVIEW_PORT （后端只读挂载，数据写容器内 /tmp）"
  docker run -d --rm \
    --name "$SERVE_CONTAINER" \
    --user "$(id -u):$(id -g)" \
    --volume "$REPO_ROOT:/workspace:ro" \
    --publish "127.0.0.1:$PREVIEW_PORT:8899" \
    --workdir /workspace \
    "${LLM_ENV[@]}" \
    --entrypoint python "$CI_IMAGE" \
    -m uvicorn backend.main:app --host 0.0.0.0 --port 8899 >/dev/null
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:$PREVIEW_PORT/api/projects" >/dev/null 2>&1; then
      log "预览就绪：http://127.0.0.1:$PREVIEW_PORT  （停止：scripts/ci.sh stop）"
      return 0
    fi
    sleep 1
  done
  docker logs --tail 40 "$SERVE_CONTAINER" >&2 || true
  die "预览服务 30 秒内没就绪"
}

require_port_free() {
  if ss -ltn 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$PREVIEW_PORT\$"; then
    die "端口 $PREVIEW_PORT 已被占用。若那是上一次没关掉的 CI 预览，跑 scripts/ci.sh stop；" \
        "若是别的服务，用 CI_PREVIEW_PORT=xxxx scripts/ci.sh serve 换一个端口并记进文档"
  fi
}

stage_stop() {
  if docker ps -a --format '{{.Names}}' | grep -qx "$SERVE_CONTAINER"; then
    log "停止并移除本脚本起的预览容器 $SERVE_CONTAINER"
    docker rm -f "$SERVE_CONTAINER" >/dev/null
  else
    log "没有运行中的 $SERVE_CONTAINER 容器"
  fi
}

stage_shell() {
  ci_run --entrypoint bash "$CI_IMAGE"
}

stage_all() {
  stage_prep
  stage_lint
  stage_pytest
  stage_frontend
  stage_package
  log "流水线通过。起预览：scripts/ci.sh serve （$PREVIEW_PORT）；停：scripts/ci.sh stop"
}

main() {
  local stage="${1:-all}"; shift || true
  case "$stage" in
    prep)     stage_prep ;;
    lint)     stage_prep; stage_lint ;;
    pytest)   stage_prep; stage_pytest "$@" ;;
    frontend) stage_prep; stage_frontend ;;
    package)  stage_package ;;
    serve)    require_docker; stage_serve ;;
    stop)     require_docker; stage_stop ;;
    shell)    stage_prep; stage_shell ;;
    all)      stage_all ;;
    -h|--help|help) awk 'NR==1{next} /^#/{print; next} {exit}' "${BASH_SOURCE[0]}" ;;
    *) die "未知阶段：$stage（可用：all prep lint pytest frontend package serve stop shell）" ;;
  esac
}

main "$@"
