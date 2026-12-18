"""知识读接口测试 —— 技能/记忆 REST 读侧形状与身份不校验。

这些用例里的 mock 身份在人才库中不存在，200 只表示端点不校验身份。
"""
import pytest

# client 夹具由 tests/conftest.py 提供：进程内 ASGI，base_url 已含 /api 前缀

@pytest.mark.asyncio
async def test_get_agent_skills(client):
    """200 + JSON + {agent_id 原样回显, skills 列表}；身份不存在也不 404"""
    response = await client.get("/agents/developer/skills")
    assert response.status_code == 200
    assert "application/json" in response.headers.get("content-type", "")

    data = response.json()
    assert data["agent_id"] == "developer"
    assert "skills" in data
    assert isinstance(data["skills"], list)
    # 这个 id 不在 agents 表里 ⇒ 空列表，而不是 404 / 422
    assert data["skills"] == []

@pytest.mark.asyncio
async def test_get_agent_skills_with_bogus_category(client):
    """拼错的 category 不 422 —— 直接进 SQL 的 AND category = ?，结果空列表"""
    for bogus in ("nonsense", "中文分类", ""):
        response = await client.get(f"/agents/developer/skills?category={bogus}")
        assert response.status_code == 200, bogus
        assert response.json()["skills"] == []

@pytest.mark.asyncio
async def test_get_agent_memories(client):
    """记忆侧同形状，另一键固定叫 memories"""
    response = await client.get("/agents/developer/memories")
    assert response.status_code == 200

    data = response.json()
    assert data["agent_id"] == "developer"
    assert "memories" in data
    assert isinstance(data["memories"], list)
    assert data["memories"] == []

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
