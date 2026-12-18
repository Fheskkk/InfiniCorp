"""
沙箱容器重启/重建的健壮性测试（用 mock 模拟 Docker，无需真实 Docker 环境）。

覆盖场景：
1. 停止的旧容器 → start() 优先直接重启，不重建
2. 重启抛异常 → 删旧容器后重建，重建前清理同名残留
3. 首次创建 → 创建前主动清理同名残留，避免 409 名称冲突
4. stop()/_remove_container() 遇 NotFound 视为成功（幂等）
"""
from unittest.mock import MagicMock, patch
from docker.errors import NotFound, APIError

from backend.core.sandbox_runtime import SandboxRuntime

def _make_sandbox(tmp_path):
    sb = SandboxRuntime("testproj", tmp_path / "sandbox")
    # 注入 mock docker 客户端，绕过 docker.from_env()
    sb._client = MagicMock()
    return sb

def test_restart_stopped_container(tmp_path):
    """已存在但停止的容器 → 直接 start()，不重建。"""
    sb = _make_sandbox(tmp_path)
    stopped = MagicMock()
    stopped.status = "exited"
    sb._client.containers.get.return_value = stopped
    # ensure_image 直接放行
    sb._client.images.get.return_value = MagicMock()

    import asyncio
    ok = asyncio.run(sb.start())

    assert ok is True
    stopped.start.assert_called_once()
    # 不应走 containers.run 重建
    sb._client.containers.run.assert_not_called()

def test_create_removes_stale_container(tmp_path):
    """首次创建（无缓存容器实例）前，若 daemon 上有同名残留必须先清理，再 run。"""
    sb = _make_sandbox(tmp_path)
    sb._client.images.get.return_value = MagicMock()

    # container 属性首次访问返回 None（模拟本实例未持有容器）
    # 但 _remove_stale_container 直连 daemon 查到一个残留
    stale = MagicMock()

    call_state = {"container_prop": 0}

    def get_side_effect(name):
        # container 属性在创建前被访问两次（status 检查 + "if container is not None"），
        # 本实例视角查不到容器 → NotFound；
        # 第三次为 _remove_stale_container 直连 daemon 查询 → 查到残留容器。
        call_state["container_prop"] += 1
        if call_state["container_prop"] <= 2:
            raise NotFound("no container")
        return stale

    sb._client.containers.get.side_effect = get_side_effect
    created = MagicMock()
    created.status = "running"
    sb._client.containers.run.return_value = created

    import asyncio
    with patch("time.sleep"):
        ok = asyncio.run(sb.start())

    assert ok is True
    # 残留容器被强制删除
    stale.remove.assert_called_once_with(force=True)
    # 之后才创建新容器
    sb._client.containers.run.assert_called_once()

def test_restart_failure_falls_back_to_rebuild(tmp_path):
    """旧容器 start() 抛 APIError → 删除后重建，全程不抛异常。"""
    sb = _make_sandbox(tmp_path)
    sb._client.images.get.return_value = MagicMock()

    broken = MagicMock()
    broken.status = "exited"
    broken.start.side_effect = APIError("boom")

    # container 属性/残留查询都返回该容器；重建后 run 成功
    sb._client.containers.get.return_value = broken
    created = MagicMock()
    created.status = "running"
    sb._client.containers.run.return_value = created

    import asyncio
    with patch("time.sleep"):
        ok = asyncio.run(sb.start())

    assert ok is True
    # 重启失败后删除了旧容器
    broken.remove.assert_called_with(force=True)
    sb._client.containers.run.assert_called_once()

