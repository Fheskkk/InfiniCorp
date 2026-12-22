"""pytest 全局配置

三件事，顺序不可颠倒：

1. 数据隔离 —— 整个测试会话用一份临时数据根目录。必须在 import backend.* 之前
   设置 INFINICORP_DATA_ROOT：backend/db/database.py 在模块导入时就把 DATA_ROOT
   求成了常量，晚设无效。
2. 离线化 —— 默认强制假 LLM 凭据 + 禁用 Docker。CI 机既没有密钥也不该有容器，
   任何一次真实 LLM 调用都应该快速失败而不是花钱。跑 docker 层时用
   `INFINICORP_TEST_DOCKER=1` 保留真实 Docker。
3. 进程内 ASGI 客户端 —— 测试直接驱动 FastAPI app，无需先起 uvicorn。
"""
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# 让 tests/ 下的辅助模块可被 `from helpers import ...` 引用
import sys  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))

# ─── 1. 环境变量（必须先于 backend 导入）─────────────────────
_DATA_ROOT = Path(tempfile.mkdtemp(prefix="infinicorp-tests-"))
os.environ["INFINICORP_DATA_ROOT"] = str(_DATA_ROOT)
# 用户级模型配置也隔离到临时路径，测试绝不读写真实 ~/.infinicorp/config.json；
# 预置一个假渠道/模型，保证现有创建项目等用例处于“已配置模型”状态。
_CONFIG_DIR = Path(tempfile.mkdtemp(prefix="infinicorp-tests-config-"))
_CONFIG_FILE = _CONFIG_DIR / "config.json"
_CONFIG_FILE.write_text(
    json.dumps(
        {
            "version": 1,
            "default_model": "test-model",
            "channels": [
                {
                    "id": "ch-test",
                    "name": "测试渠道",
                    "base_url": "http://127.0.0.1:1/v1",
                    "api_key": "test-key-must-not-be-used",
                    "models": [
                        {
                            "id": "test-model",
                            "name": "测试模型",
                            "model": "test-model",
                        }
                    ],
                }
            ],
        },
        ensure_ascii=False,
    ),
    encoding="utf-8",
)
os.environ["INFINICORP_CONFIG_PATH"] = str(_CONFIG_FILE)
if os.environ.get("INFINICORP_TEST_DOCKER") == "1":
    os.environ.pop("INFINICORP_DISABLE_DOCKER", None)
else:
    os.environ["INFINICORP_DISABLE_DOCKER"] = "1"
# 测试默认使用宿主运行时；容器路径由相关测试显式开启。
os.environ["INFINICORP_PROJECT_RUNTIME"] = "host"
# 离线：Leader 轮次不发起真实模型请求，直接走可读兜底回复
os.environ["INFINICORP_DISABLE_LLM"] = "1"
# 覆盖而非兜底：开发者本机 .env 里的真实 key 不能漏进测试进程
os.environ["LLM_API_KEY"] = "test-key-must-not-be-used"
os.environ["LLM_API_BASE"] = "http://127.0.0.1:1/v1"
os.environ["LLM_MODEL"] = "test-model"


@pytest.fixture(scope="session", autouse=True)
def _cleanup_data_root():
    """会话结束删除临时数据目录与临时模型配置目录"""
    yield
    shutil.rmtree(_DATA_ROOT, ignore_errors=True)
    shutil.rmtree(_CONFIG_DIR, ignore_errors=True)


@pytest.fixture(scope="session")
def data_root() -> Path:
    """本会话的隔离数据根目录（INFINICORP_DATA_ROOT）"""
    return _DATA_ROOT


# ─── 2. 应用与客户端 ──────────────────────────────────────
@pytest.fixture(scope="session")
async def app():
    """带 lifespan 的 FastAPI 应用（触发建目录、建表、人才库播种）"""
    from backend.main import app as fastapi_app
    async with fastapi_app.router.lifespan_context(fastapi_app):
        yield fastapi_app


@pytest.fixture(scope="session")
async def client(app):
    """进程内 HTTP 客户端，base_url 已含 /api 前缀"""
    import httpx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://infinicorp.test/api",
        timeout=30.0,
    ) as c:
        yield c


@pytest.fixture(scope="session")
async def db(app):
    """全局 SQLite 连接（复用 app lifespan 已建立的连接）"""
    from backend.db.database import get_db
    return await get_db()


@pytest.fixture
def uid() -> str:
    """短随机后缀，避免测试之间的项目/公司名冲突"""
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def make_project(client):
    """创建项目的工厂：async for pid in make_project(...) 用法见各 spec 测试"""
    created: list[str] = []

    async def _make(name: str = "测试项目", **kwargs) -> str:
        payload = {"name": f"{name}-{uuid.uuid4().hex[:6]}", **kwargs}
        resp = await client.post("/projects", json=payload)
        assert resp.status_code == 200, resp.text
        pid = resp.json()["project"]["id"]
        created.append(pid)
        return pid

    yield _make

    for pid in created:
        await client.delete(f"/projects/{pid}")


@pytest.fixture
async def local_project(make_project):
    """一个 draft 项目，其项目级沙箱目录已存在（本地模式，无 Docker）"""
    from backend.db.database import get_project_sandbox_dir
    pid = await make_project()
    get_project_sandbox_dir(pid).mkdir(parents=True, exist_ok=True)
    return pid


# ─── 3. 测试分层与模块归类 ────────────────────────────────
#
# 分层与模块只影响“跑哪些测试”，不改变任何一条测试的检查内容。
# 目录仍是 pytest 的常规结构；文件按功能命名，模块由下面的映射统一标注，
# 避免在每个文件里重复维护同一份清单。
MODULE_BY_FILE = {
    "test_00_testbed.py": "platform",
    "test_activity_log_ui.py": "ui",
    "test_agent_runtime.py": "execution",
    "test_blackboard_core.py": "blackboard",
    "test_blackboard_runtime_cutover.py": "blackboard",
    "test_blackboard_task_lifecycle.py": "blackboard",
    "test_blackboard_visibility.py": "blackboard",
    "test_chat_file_transfer.py": "chat",
    "test_config.py": "platform",
    "test_container_lifecycle.py": "container",
    "test_container_team_reflux.py": "team",
    "test_creator_agent.py": "team",
    "test_data_storage.py": "platform",
    "test_dynamic_positions_recruiting.py": "team",
    "test_event_context_assembly.py": "execution",
    "test_execution_growth_finalization.py": "execution",
    "test_company_template.py": "project",
    "test_company_work_delivery.py": "project",
    "test_frontend.py": "ui",
    "test_knowledge_growth.py": "knowledge",
    "test_leader_autonomy_loop.py": "execution",
    "test_leader_bootstrap.py": "project",
    "test_leader_progress.py": "execution",
    "test_model_config.py": "platform",
    "test_model_gateway.py": "platform",
    "test_model_health.py": "platform",
    "test_param_compat.py": "platform",
    "test_on_demand_tools.py": "execution",
    "test_parallel_execution_isolation.py": "execution",
    "test_product_service_url.py": "project",
    "test_project_lifecycle.py": "project",
    "test_project_service.py": "project",
    "test_project_resources.py": "project",
    "test_project_store.py": "project",
    "test_recovery_matrix.py": "project",
    "test_rest_api.py": "platform",
    "test_sandbox_docker.py": "container",
    "test_talent_reflux.py": "team",
    "test_talent_team.py": "team",
    "test_tools.py": "execution",
    "test_unified_agent_execution.py": "execution",
    "test_user_entry_cutover.py": "project",
    "test_websocket.py": "chat",
    "test_context_builder.py": "execution",
    "test_llm_client.py": "execution",
    "test_growth_clone.py": "team",
    "test_positions.py": "team",
    "test_sandbox_restart.py": "container",
    "test_talent_pool.py": "team",
    "test_knowledge_sync.py": "knowledge",
    "test_sandbox_tools.py": "container",
    "test_docker_acceptance.py": "container",
}

LAYER_MARKERS = ("unit", "integration", "contract", "docker")


def _test_path(item):
    return Path(str(item.path))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    """给每条测试补上模块标记和默认层标记。

    先于 pytest 的 -m 过滤执行（tryfirst），所以 `pytest -m unit` 这类命令
    能选中没有显式层标记、但按目录应归入该层的测试。
    """
    for item in items:
        filename = _test_path(item).name
        module = MODULE_BY_FILE.get(filename)
        if module and not item.get_closest_marker(f"module_{module}"):
            item.add_marker(getattr(pytest.mark, f"module_{module}"))

        if any(item.get_closest_marker(name) for name in LAYER_MARKERS):
            continue

        parts = _test_path(item).parts
        if "docker" in parts:
            layer = "docker"
        elif "unit" in parts:
            layer = "unit"
        elif "integration" in parts:
            layer = "integration"
        elif filename == "test_frontend.py":
            layer = "contract"
        else:
            layer = "integration"
        item.add_marker(getattr(pytest.mark, layer))


# ─── 4. 失败时把关键上下文写进报告 ────────────────────────
#
# 目标：只看测试结果就能知道「哪条测试失败、保护什么行为、请求/响应是什么」，
# 不需要盯着测试过程或反复重跑。这里只增加输出，不改任何断言。
def _format_http_response(response) -> str:
    request = getattr(response, "request", None)
    lines = []
    if request is not None:
        lines.append(f"{request.method} {request.url}")
    lines.append(f"状态码: {response.status_code}")
    try:
        body = response.text
        if len(body) > 4000:
            body = body[:4000] + "…（已截断）"
        lines.append(f"响应体: {body}")
    except Exception as exc:  # 流式响应可能还没读
        lines.append(f"响应体: <读取失败: {exc}>")
    if request is not None:
        try:
            raw = request.content
            if raw:
                text = raw.decode("utf-8", "replace")
                if len(text) > 2000:
                    text = text[:2000] + "…（已截断）"
                lines.append(f"请求体: {text}")
        except Exception:
            pass
    return "\n".join(lines)


def pytest_exception_interact(node, call, report):
    """失败报告追加：测试保护的行为、失败用例、HTTP 请求与响应。"""
    if call.excinfo is None:
        return

    nodeid = getattr(node, "nodeid", "")
    if nodeid:
        report.sections.append(("失败用例", nodeid))

    function = getattr(node, "function", None)
    doc = (getattr(function, "__doc__", None) or "").strip()
    if doc:
        report.sections.append(("这条测试保护的行为", doc.splitlines()[0]))

    import httpx

    seen = set()
    for entry in call.excinfo.traceback:
        for name, value in (entry.locals or {}).items():
            if isinstance(value, httpx.Response) and id(value) not in seen:
                seen.add(id(value))
                report.sections.append(
                    (f"HTTP 响应（变量 {name}）", _format_http_response(value))
                )
