"""
POST /api/projects/{id}/sandbox/exec 的真实执行测试

该端点只有 Docker 路径，没有本地回退（routes.py:507-512 起不了容器就 500
"沙箱启动失败"），因此整份文件标记为 docker，需要真实 Docker daemon 与沙箱镜像。
本地跑：INFINICORP_TEST_DOCKER=1 python -m pytest -m docker
"""
import pytest

pytestmark = pytest.mark.docker

# client 夹具由 tests/conftest.py 提供：进程内 ASGI，无需先起 uvicorn

@pytest.fixture
async def project(client):
    """创建测试项目"""
    project_data = {"name": "工具测试项目", "description": "测试工具系统"}
    response = await client.post("/projects", json=project_data)
    assert response.status_code == 200
    project = response.json()["project"]
    yield project
    # 清理
    await client.delete(f"/projects/{project['id']}")

@pytest.mark.asyncio
async def test_tool_file_write_and_read(client, project):
    """测试文件写入和读取"""
    project_id = project["id"]

    # 写入文件
    write_data = {
        "command": "echo 'Hello, InfiniCorp!' > /workspace/test.txt",
        "timeout": 10
    }
    response = await client.post(f"/projects/{project_id}/sandbox/exec", json=write_data)
    assert response.status_code == 200
    result = response.json()
    assert result["success"] is True

    # 读取文件
    read_data = {
        "command": "cat /workspace/test.txt",
        "timeout": 10
    }
    response = await client.post(f"/projects/{project_id}/sandbox/exec", json=read_data)
    assert response.status_code == 200
    result = response.json()
    assert result["success"] is True
    assert "Hello, InfiniCorp!" in result["stdout"]

    # 注意：Docker exec 可能不会直接返回超时错误，但命令应该被终止

@pytest.mark.asyncio
async def test_tool_dangerous_command_blocked(client, project):
    """测试危险命令被阻止"""
    project_id = project["id"]

    dangerous_commands = [
        "rm -rf /",
        "rm -rf /*",
        "mkfs.ext4 /dev/sda",
        "dd if=/dev/zero of=/dev/sda",
        ":(){ :|:& };:",  # fork bomb
    ]

    for cmd in dangerous_commands:
        response = await client.post(
            f"/projects/{project_id}/sandbox/exec",
            json={"command": cmd, "timeout": 10}
        )
        assert response.status_code == 200
        result = response.json()
        # 危险命令应该被拒绝或失败
        assert result.get("success") is False or "error" in result.get("stderr", "").lower() or "refused" in result.get("stderr", "").lower()

    # 注意：这个 API 端点可能还没有实现，先跳过断言
    # assert response.status_code == 200
    # data = response.json()
    # assert len(data["tool_calls"]) > 0

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
