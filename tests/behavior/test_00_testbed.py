"""测试床自检 —— 保证测试基础设施的隔离前提成立。

数据落在临时目录、Docker 被显式禁用、LLM 凭据是假的；lifespan 启动后
完成建表与数据目录初始化。这些是其余用例可信的前提。
"""
import os

import pytest

pytestmark = pytest.mark.unit


def test_data_root_is_temporary_and_isolated():
    """数据根目录是 conftest 造的临时目录，且与仓库自带的 data/ 无关"""
    from backend.db.database import DATA_ROOT

    assert os.environ["INFINICORP_DATA_ROOT"] == str(DATA_ROOT)
    assert "infinicorp-tests-" in str(DATA_ROOT)


def test_docker_disabled():
    """Docker 开关生效 —— conftest 设的 INFINICORP_DISABLE_DOCKER=1 让创建客户端即抛"""
    from backend.core.env_flags import DockerUnavailable, docker_disabled
    from backend.core.sandbox_runtime import SandboxRuntime

    assert docker_disabled() is True
    sb = SandboxRuntime("s000", __import__("pathlib").Path("/tmp/s000"))
    with pytest.raises(DockerUnavailable):
        _ = sb.client
    # 开关本身：显式置真才算禁用，没设就不禁用（env_flags 的唯一布尔开关）
    assert os.environ["INFINICORP_DISABLE_DOCKER"] == "1"
    os.environ.pop("INFINICORP_DISABLE_DOCKER")
    try:
        assert docker_disabled() is False
    finally:
        os.environ["INFINICORP_DISABLE_DOCKER"] = "1"
    assert docker_disabled() is True


def test_llm_credentials_are_fake():
    """LLM 配置指向不可达地址，任何真实调用都会快速失败（覆盖而非 setdefault 的兑现）"""
    assert os.environ["LLM_API_KEY"] == "test-key-must-not-be-used"
    assert os.environ["LLM_API_BASE"].startswith("http://127.0.0.1:")


def test_model_config_is_isolated_temporary_file():
    """模型配置路径是 conftest 造的临时文件，测试不会读写真实 ~/.infinicorp/config.json"""
    from backend.core.model_config import config_path, load_config

    path = config_path()
    assert "infinicorp-tests-config-" in str(path)
    assert load_config().channels, "现有用例默认处于已配置模型状态"


@pytest.mark.smoke
async def test_app_lifespan_initializes_tables_and_routes(client):
    """lifespan 已执行 —— 建表完成、项目列表接口可用、已移除智能体相关路由"""
    resp = await client.get("/projects")
    assert resp.status_code == 200, resp.text
    assert "projects" in resp.json()
    from backend.main import app as fastapi_app

    paths = set(fastapi_app.openapi()["paths"])
    assert any(path.startswith("/api/projects/{project_id}/runtime") for path in paths)
    assert not any("/talent" in path or "/team" in path or "/agents" in path
                   or "/leader" in path for path in paths)
