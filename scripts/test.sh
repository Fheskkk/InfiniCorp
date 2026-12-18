#!/usr/bin/env bash
# ============================================================================
# InfiniCorp 测试入口
#
# 用法：
#   scripts/test.sh smoke                  # 冒烟层（改动后先跑，约 3 秒）
#   scripts/test.sh unit                   # 单元层（约 17 秒）
#   scripts/test.sh integration            # 集成层（约 1 分 40 秒）
#   scripts/test.sh contract               # 前后端契约层（约 1 秒）
#   scripts/test.sh module <模块名>         # 某个模块的全部离线测试
#   scripts/test.sh full                   # 全量离线回归（发布前/大改后）
#   scripts/test.sh docker                 # 真实 Docker 端到端（需要 daemon）
#   scripts/test.sh static                 # 后端编译 + Python lint/类型检查 + 前端 lint/类型检查/构建
#   scripts/test.sh list                   # 列出会收集到的测试
#
# 模块名：project team blackboard execution container chat knowledge platform ui
#
# 先进入项目使用的 Python 3.11 环境（如 conda 环境 infinicorp）。
# ============================================================================
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

# 允许直接运行：没激活 Python 环境时，尝试常见的 conda 环境。
if ! command -v python >/dev/null 2>&1; then
  for base in "$HOME/miniconda3" "$HOME/anaconda3"; do
    if [[ -f "$base/etc/profile.d/conda.sh" ]]; then
      # shellcheck disable=SC1090
      source "$base/etc/profile.d/conda.sh"
      conda activate infinicorp 2>/dev/null || conda activate test 2>/dev/null || true
      break
    fi
  done
fi
if ! command -v python >/dev/null 2>&1; then
  echo "找不到 python。请先激活项目的 Python 3.11 环境（如 conda activate infinicorp）。" >&2
  exit 2
fi

usage() {
  sed -n '3,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

mode="${1:-help}"
shift || true

case "$mode" in
  smoke)
    python -m pytest -m smoke -q "$@"
    ;;
  unit)
    python -m pytest -m unit -q "$@"
    ;;
  integration)
    python -m pytest -m integration -q "$@"
    ;;
  contract)
    python -m pytest -m contract -q "$@"
    ;;
  full)
    python -m pytest -q "$@"
    ;;
  docker)
    INFINICORP_TEST_DOCKER=1 python -m pytest -m docker -q "$@"
    ;;
  module)
    name="${1:-}"
    if [[ -z "$name" ]]; then
      echo "用法：scripts/test.sh module <模块名>" >&2
      echo "模块名：project team blackboard execution container chat knowledge platform ui" >&2
      exit 2
    fi
    shift
    case "$name" in
      project|team|blackboard|execution|container|chat|knowledge|platform|ui) ;;
      *)
        echo "未知模块：$name" >&2
        echo "可用模块：project team blackboard execution container chat knowledge platform ui" >&2
        exit 2
        ;;
    esac
    python -m pytest -m "module_${name}" -q "$@"
    ;;
  static)
    command -v ruff >/dev/null 2>&1 || {
      echo "缺少 ruff。请先安装开发依赖：python -m pip install -r requirements-dev.txt" >&2
      exit 2
    }
    python -c "import mypy" >/dev/null 2>&1 || {
      echo "缺少 mypy。请先安装开发依赖：python -m pip install -r requirements-dev.txt" >&2
      exit 2
    }
    python -m compileall -q backend
    echo "[static] 后端编译检查通过"
    ruff check backend tests scripts
    echo "[static] Python lint 通过"
    python -m mypy
    echo "[static] Python 类型检查通过"
    bash scripts/ci.sh frontend
    ;;
  list)
    python -m pytest --collect-only -q "$@"
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "未知模式：$mode" >&2
    usage >&2
    exit 2
    ;;
esac