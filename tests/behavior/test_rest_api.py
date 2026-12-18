"""REST API 层 —— 路由、状态码与响应形状

本文件覆盖用户 REST API 的稳定成功/错误结构、CORS 限制与路由清单；公司层、黑板 ACL/阶段锁与
提案等能力不在当前范围内，这里以缺席断言确认路由表中不存在对应路由或字段，并检查其余接口的
空壳响应与状态码。

口径：
- 数路由必须先展开 `_IncludedRouter`：`app.routes` 顶层只有 9 个对象（其中 APIRoute 只 1 条，
 就是 SPA 兜底），展开后才是 48 条路由对象 = 42 APIRoute + 1 WS + 4 文档 Route + 1 Mount。
- 操作数两套：路由对象口径 42（GET 18 / POST 18 / PUT 3 / DELETE 3，无多 method 路由），
 OpenAPI 口径 42 操作 / 35 路径（WS 不进 openapi，SPA 兜底进）。
 **这组数含兜底那 1 条，而兜底随 `frontend/dist` 出现/消失**：没构建时实测 41 操作 / 34 路径 /
 顶层 7 / 展开 46 / GET 17。CI 的 pytest job 恰好不构建前端 ⇒ 所有计数断言都以
 `spa_extra(app)` 为真相源，两个分支各写一个等式。
- 与产物无关的常数：三个 router 合计 41 条 APIRoute（28+6+7）+ 1 条 WS，POST/PUT/DELETE 恒 18/3/3。
- 文本扫描剪 `__pycache__`；前端只读 package.json，不进 node_modules/dist。
- `frontend/dist` 在不在决定兜底是否注册 ⇒ 兜底相关断言一律现读 `dist.is_dir` 分支，不写死一种。
"""
import ast
import re
from pathlib import Path

import pytest

from backend.core.controller import controller
from helpers import agent_id_by_title

ROOT = Path(__file__).resolve().parent.parent.parent
API_DIR = ROOT / "backend" / "api"
API_FILES = (API_DIR / "routes.py", API_DIR / "talent_routes.py",
             API_DIR / "team_routes.py", API_DIR / "leader_routes.py")

# 按预期抄下来的中文串：断言用等式而不是"含汉字"，文案漂移必须变红
ERR_PROJECT = "项目不存在"
ERR_AGENT = "智能体不存在"
ERR_START_TEAM = "团队未就绪：请至少为一个岗位分配智能体"        # controller.start_project
ERR_CONFIRM_TEAM = "人员未就绪：请至少为一个岗位分配智能体"      # team/confirm，与上一条只差两个字
ERR_NOT_STARTED = "项目未启动，请先安排岗位并启动项目"
ERR_NO_RUNTIME = "项目未启动或不存在"
ERR_SANDBOX_START = "沙箱启动失败"
BLACK_HOLE_405 = {"detail": "Method Not Allowed"}
FALLBACK = "/{full_path:path}"          # 路由表字面量；openapi 里被规范化成 /{full_path}，两个串不等

def py_sources(base: Path) -> list[Path]:
    """文本扫描口径：rglob 后剪 __pycache__，只留源码"""
    return [p for p in base.rglob("*.py") if "__pycache__" not in p.parts]

def flatten(app) -> list:
    """FastAPI 0.138 把 include_router 包成 _IncludedRouter，顶层数不到 ⇒ 展开 original_router.routes"""
    out: list = []
    for r in app.routes:
        if type(r).__name__ == "_IncludedRouter":
            out.extend(r.original_router.routes)
        else:
            out.append(r)
    return out

def of_kind(routes: list, kind: str) -> list:
    """路由对象按类型筛：APIRoute / APIWebSocketRoute / Route / Mount / _IncludedRouter"""
    return [r for r in routes if type(r).__name__ == kind]

def dist_present() -> bool:
    """兜底是否注册的判据；构建产物是外部事实，每次现读，不缓存也不写死分支"""
    return (ROOT / "frontend" / "dist").is_dir()

def catch_all_registered(app) -> bool:
    return any(getattr(r, "path", "") == FALLBACK for r in app.routes)

# 与构建产物无关的常数：67 = routes.py 43 + talent 6 + team 10 + leader 8
ROUTER_API_ROUTES = 67
HOST_BRIDGE_ROUTES = 3          # /internal/host/* 内部受控接口，不属于用户 API 面
API_OPERATIONS = ROUTER_API_ROUTES + HOST_BRIDGE_ROUTES
DOC_ROUTES = 4                  # FastAPI 自产的 openapi / docs / redoc / favicon
TOP_LEVEL_INCLUDING = 5         # 五个 _IncludedRouter（新增 host_bridge）
API_PATHS = 50                  # openapi 里 /api/ 开头的路径数
INTERNAL_PATHS = 3              # openapi 里 /internal/host/ 开头的路径数
PRODUCT_PATHS = 2               # 固定产品入口与通配代理路径

def spa_extra(app) -> tuple[int, int]:
    """兜底随 frontend/dist 走：返回它带来的 (额外 APIRoute, 额外 Mount)

    CI 的 pytest job 不构建前端（.github/workflows/ci.yml 里 frontend 是独立 job），
    所以 71 操作 / 56 路径 / 11 顶层 / 77 展开那组数**只在本地有 dist 时成立**
    （实测无 dist：70 操作 / 55 路径 / 9 顶层 / 75 展开）。
    写死它们会在 CI 上恒红，因此以"路由表里究竟注册了兜底没有"为唯一真相源，两个分支都用等式。
    """
    return (1, 1) if catch_all_registered(app) else (0, 0)

def raise_sites() -> list[tuple[str, int, object, str | None]]:
    """约定 A 的落点 (文件, 行号, 状态码, detail 字面量)，按源码行号排序。

    status_code 是常量时返回 int，是表达式（结果透传）时返回源码字符串。
    detail 非字面量时记 None。
    """
    sites: list[tuple[str, int, object, str | None]] = []
    for path in API_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "HTTPException":
                kw = {k.arg: k.value for k in node.keywords}
                detail = kw["detail"].value if isinstance(kw.get("detail"), ast.Constant) else None
                sc = kw["status_code"]
                code = sc.value if isinstance(sc, ast.Constant) else ast.unparse(sc)
                sites.append((path.name, node.lineno, code, detail))
    return sorted(sites, key=lambda s: (s[0], s[1]))

async def drop_runtime(project_id: str) -> None:
    """DELETE 项目不摘运行时；残留会污染同会话其它用例读到的 active_runtimes"""
    runtime = controller.runtimes.pop(project_id, None)
    if runtime is not None:
        await runtime.stop()

# ─── 应用装配与两个钩子 ─────────────────────────────

# ─── 路由清单 ───────────────────────────────────────

def expected_tally(**counts) -> dict:
    """Counter 比较用的期望字典：计数为 0 的类型根本不存在，不能留占位键"""
    return {name: n for name, n in counts.items() if n}

# ─── 无鉴权 ─────────────────────────────────────────

# ─── CORS 配置面 ────────────────────────────────────

_CORS_METHODS = "DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT"

def _cors_middleware(app):
    mw = [m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
    assert len(mw) == 1, [m.cls.__name__ for m in app.user_middleware]
    return mw[0]

@pytest.mark.unit
def test_allowlist_regex_accepts_loopback_and_rfc1918_only(app):
    """ 白名单 regex 逐例枚举：回环（含 IPv6、端口可选、https 同规则）与三类私网通过，公网与伪装域名不通过"""
    pattern = _cors_middleware(app).kwargs["allow_origin_regex"]
    accepted = [
        "http://localhost", "http://localhost:5174", "https://localhost:8800",
        "http://127.0.0.1", "http://127.0.0.1:8000", "http://[::1]:5174",
        "http://10.0.0.5", "http://172.16.0.1:8800", "http://172.31.255.254",
        "http://192.168.1.20:8000",
        # regex 只管形状，不校验端口上界：:99999 也命中（现实中不会有服务在这个端口上）
        "http://localhost:99999",
    ]
    rejected = [
        "http://evil.example", "https://evil.example", "http://evil.example:8800",
        "http://192.168.1.1.evil.example", "http://192.168.1.1.1", "http://0177.0.0.1",
        "http://172.15.0.1", "http://172.32.0.1", "http://192.167.1.1", "http://100.64.0.1",
        "http://localhost.evil.example", "http://infinicorp.test",
        "//localhost", "localhost",
    ]
    assert [o for o in accepted if not re.fullmatch(pattern, o)] == []
    assert [o for o in rejected if re.fullmatch(pattern, o)] == []

# ─── 跨站响应头矩阵 ─────────────────────────────────

@pytest.mark.integration
async def test_preflight_from_allowlisted_origin_reflects_it_without_credentials(client):
    """ 白名单内预检：200 + 反射该 Origin + methods/max-age/vary 逐字 + 没有 allow-credentials"""
    for origin in ("http://localhost:5174", "http://[::1]:5174", "http://192.168.1.20:8000",
                   "http://10.0.0.5", "http://172.16.0.1:8800"):
        r = await client.options(
            "/projects", headers={"Origin": origin, "Access-Control-Request-Method": "POST"}
        )
        assert r.status_code == 200, origin
        assert r.headers["access-control-allow-origin"] == origin
        assert r.headers["access-control-allow-methods"] == _CORS_METHODS
        assert r.headers["access-control-max-age"] == "600"
        assert r.headers["vary"] == "Origin"
        assert "access-control-allow-credentials" not in r.headers

@pytest.mark.integration
async def test_preflight_from_other_origin_is_400_and_offers_no_allow_origin(client):
    """ 白名单外预检：400，仍发 methods/max-age/vary，但一个 allow-origin 也不给"""
    for origin in ("http://evil.example", "https://evil.example", "http://192.168.1.1.evil.example"):
        r = await client.options(
            "/projects",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                     "Access-Control-Request-Headers": "x-token"},
        )
        assert r.status_code == 400, origin
        assert "access-control-allow-origin" not in r.headers
        assert "access-control-allow-credentials" not in r.headers
        assert r.headers["access-control-allow-methods"] == _CORS_METHODS
        assert r.headers["vary"] == "Origin"

@pytest.mark.integration
async def test_simple_request_from_rejected_origin_carries_zero_cors_headers(client):
    """ 被拒 Origin 的简单请求：照样 200（CORS 是浏览器读取闸门，不是服务端授权），但零 access-control-* 也零 vary"""
    r = await client.get("/projects", headers={"Origin": "http://evil.example"})
    assert r.status_code == 200
    assert [k for k in r.headers if k.startswith("access-control-")] == []
    assert "vary" not in r.headers

@pytest.mark.integration
async def test_simple_request_from_allowlisted_origin_reflects_without_credentials(client):
    """ 白名单内简单请求：200 + 反射 Origin + vary，仍然没有 allow-credentials"""
    origin = "http://localhost:8800"
    r = await client.get("/projects", headers={"Origin": origin})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == origin
    assert r.headers["vary"] == "Origin"
    assert "access-control-allow-credentials" not in r.headers

@pytest.mark.integration
async def test_request_without_origin_is_not_treated_as_cors(client):
    """ 不带 Origin：GET 200 零 CORS 头；OPTIONS 不被当预检，落到路由层是 405"""
    g = await client.get("/projects")
    assert g.status_code == 200
    assert [k for k in g.headers if k.startswith("access-control-")] == []
    o = await client.options("/projects", headers={"Access-Control-Request-Method": "POST"})
    assert o.status_code == 405
    assert [k for k in o.headers if k.startswith("access-control-")] == []

# ─── 错误约定 A ─────────────────────────────────────

@pytest.mark.integration
async def test_live_business_errors_use_detail_strings(client, make_project):
    """ 实测：未知项目 start → 404；Leader 岗位改派、非 Leader 单聊 → 400；
 detail 都是中文单键字符串"""
    r = await client.post("/projects/从未存在的项目/start")
    assert (r.status_code, r.json()) == (404, {"detail": ERR_PROJECT})

    pid = await make_project("约定A")
    assert (await client.post(f"/projects/{pid}/start")).status_code == 200
    leader_pos = (await client.get(f"/projects/{pid}/team/positions")).json()["positions"][0]
    r = await client.post(f"/projects/{pid}/team/positions/{leader_pos['id']}/assign",
                          json={"id_card": "不存在证号"})
    assert (r.status_code, r.json()) == (400, {"detail": "Leader 岗位不能变更"})

    r = await client.post(f"/projects/{pid}/agents/根本不是Leader/chat",
                          json={"content": "在吗"})
    assert (r.status_code, r.json()) == (400, {"detail": "只能与项目 Leader 对话"})

@pytest.mark.integration
async def test_start_is_idempotent_and_confirm_echoes_leader(client, make_project):
    """ 后 start 对已启动项目是幂等 200，confirm 回显当前名单；
 未知项目在两个端点都得到 404 + 同一串 detail"""
    pid = await make_project("文案分叉")
    started = await client.post(f"/projects/{pid}/start")
    confirmed = await client.post(f"/projects/{pid}/team/confirm")
    assert started.status_code == 200 and started.json()["success"] is True
    assert confirmed.status_code == 200
    assert confirmed.json()["team_size"] == 1
    assert confirmed.json()["team"][0]["title"] == "项目 Leader"

    missing_start = await client.post("/projects/没有这个项目/start")
    missing_confirm = await client.post("/projects/没有这个项目/team/confirm")
    assert (missing_start.status_code, missing_confirm.status_code) == (404, 404)
    assert missing_start.json() == missing_confirm.json() == {"detail": ERR_PROJECT}

# ─── 会话端点的错误约定（无 200-error 例外）──────

@pytest.mark.integration
async def test_no_endpoint_answers_200_with_an_error_dict(client, make_project):
    """ 探针集里没有任何端点返回 200 + {"error"}；失败一律 4xx + detail"""
    pid = await make_project("约定B")
    reads = ["/health", "/projects", f"/projects/{pid}", f"/projects/{pid}/state",
             f"/projects/{pid}/blackboard", f"/projects/{pid}/blackboard/entry/1",
             f"/projects/{pid}/chat/history", f"/projects/{pid}/agents", f"/projects/{pid}/team",
             f"/projects/{pid}/conversations", f"/projects/{pid}/tool-calls",
             "/talent"]
    writes = [f"/projects/{pid}/chat", f"/projects/{pid}/agents/假的证号/chat",
              "/projects/不存在/chat", "/projects/不存在/agents/xx/chat"]
    hit: list[str] = []
    for path in reads:
        r = await client.get(path)
        if r.status_code == 200 and "error" in r.json():
            hit.append(path)
    for path in writes:
        r = await client.post(path, json={"content": "在吗"})
        if r.status_code == 200 and "error" in r.json():
            hit.append(path)
    assert hit == []

@pytest.mark.integration
async def test_unknown_project_chat_is_404_with_detail(client):
    """ 未知项目 / 全零 pid 的 chat 与 direct 都返回 404 + 同一串 detail"""
    for target in ("从未存在过的项目", "00000000"):
        for path in (f"/projects/{target}/chat", f"/projects/{target}/agents/xx/chat"):
            r = await client.post(path, json={"content": "在吗"})
            assert r.status_code == 404, (path, r.text)
            assert r.json() == {"detail": ERR_NOT_STARTED}

# ─── 健康检查 ───────────────────────────────────────

@pytest.mark.integration
@pytest.mark.smoke
async def test_health_is_two_keys_and_the_dict_length(client):
    """ /api/health 只有 status/active_runtimes 两键，数字就是 len(controller.runtimes)"""
    body = (await client.get("/health")).json()
    assert set(body) == {"status", "active_runtimes"}
    assert len(body) == 2
    assert body["status"] == "ok"
    assert body["active_runtimes"] == len(controller.runtimes)

@pytest.mark.integration
async def test_active_runtimes_moves_with_create_and_stop(client, make_project):
    """ 创建项目即 +1；幂等 start 不改变计数；sandbox/stop 后回到基线"""
    base = (await client.get("/health")).json()["active_runtimes"]
    pid = await make_project("健康")
    assert (await client.get("/health")).json()["active_runtimes"] == base + 1
    assert (await client.post(f"/projects/{pid}/start")).status_code == 200
    assert (await client.get("/health")).json()["active_runtimes"] == base + 1
    assert (await client.post(f"/projects/{pid}/sandbox/stop")).json() == {"success": True}
    assert (await client.get("/health")).json()["active_runtimes"] == base
    await drop_runtime(pid)

@pytest.mark.integration
async def test_the_counter_is_the_memory_dict_not_the_database(client, make_project):
    """ 只数内存字典：运行时被摘出字典后健康归零，而库里那行仍是 active（重启靠懒重建）"""
    base = (await client.get("/health")).json()["active_runtimes"]
    pid = await make_project("懒重建")
    assert (await client.get("/health")).json()["active_runtimes"] == base + 1
    runtime = controller.runtimes.pop(pid)
    assert (await client.get("/health")).json()["active_runtimes"] == base
    assert (await client.get(f"/projects/{pid}")).json()["project"]["status"] == "active"
    await runtime.stop()

# ─── 静态兜底（条件注册）────────────────────────────

@pytest.mark.integration
async def test_unknown_get_is_html_when_dist_exists_else_404(client):
    """ 未知 GET（含拼错的 /api/xxx）：dist 在 ⇒ 200 + text/html；不在 ⇒ 404"""
    for path in ("/拼错的接口", "/api/也拼错"):
        r = await client.get(path)
        if dist_present():
            assert (path, r.status_code) == (path, 200)
            assert r.headers["content-type"].startswith("text/html")
            assert r.text.startswith("<!doctype html>")
        else:
            assert r.status_code == 404

@pytest.mark.integration
async def test_unknown_write_verbs_are_405_when_dist_exists_else_404(client):
    """ 未匹配的 POST/PUT/DELETE：dist 在 ⇒ 三条全 405 {"detail":"Method Not Allowed"}；不在 ⇒ 404"""
    for method in ("POST", "PUT", "DELETE"):
        r = await client.request(method, "/拼错的写操作")
        if dist_present():
            assert (method, r.status_code) == (method, 405)
            assert r.json() == BLACK_HOLE_405
        else:
            assert r.status_code == 404

@pytest.mark.integration
async def test_fallback_serves_a_real_file_before_index_html(client):
    """ 兜底先按真实文件命中：dist 根下的非 HTML 文件原样吐出；没构建时 404"""
    dist = ROOT / "frontend" / "dist"
    if dist.is_dir():
        files = sorted(p for p in dist.iterdir() if p.is_file() and p.suffix != ".html")
        assert files != []
        target = files[0]
        # 静态根挂在 "/"，而 client 的 base_url 带 /api ⇒ 只有绝对 URL 才打得进静态根
        r = await client.get(f"http://infinicorp.test/{target.name}")
        assert r.status_code == 200
        assert r.content == target.read_bytes()
        assert r.headers["content-type"].startswith("text/html") is False
    else:
        assert (await client.get("http://infinicorp.test/任何不存在的文件.css")).status_code == 404

# ─── 无版本端点 ────────────────────────────────────

# ─── 公司侧 REST 面整体缺席 ────────────────────────

# ─── 提案 / ACL / 阶段 REST 面整体缺席 ─────────────

# ─── 请求体校验失败 ────────────────────────────────

@pytest.mark.integration
async def test_missing_required_name_is_422_detail_array(client):
    """ 缺 name → 422，detail 是数组，元素四键逐字：type/loc/msg/input"""
    r = await client.post("/projects", json={})
    assert r.status_code == 422
    assert r.json() == {
        "detail": [{"type": "missing", "loc": ["body", "name"], "msg": "Field required", "input": {}}]
    }

@pytest.mark.integration
async def test_write_models_report_422_pointing_at_the_offending_field(client):
    """ 各写端点的 422 形状一致：loc 停在缺/错的字段上，类型不符同样是 detail 数组"""
    cases = [
        ("POST", "/projects", {"description": "只有描述"}, ["body", "name"]),
        ("POST", "/talent", {}, ["body", "system_prompt"]),
    ]
    for method, path, payload, loc in cases:
        r = await client.request(method, path, json=payload)
        assert (path, r.status_code) == (path, 422)
        assert r.json()["detail"][0]["loc"] == loc
    # 岗位名称与职责缺失不是请求体校验，而是业务规则 400
    r = await client.post("/projects/x/team/positions", json={})
    assert r.status_code == 400
    assert r.json()["detail"] == "岗位名称和职责不能为空"
    wrong_type = await client.post("/projects", json={"name": 123})
    assert wrong_type.status_code == 422
    assert wrong_type.json() == {
        "detail": [{"type": "string_type", "loc": ["body", "name"],
                    "msg": "Input should be a valid string", "input": 123}]
    }

@pytest.mark.integration
async def test_array_and_business_404_string_are_two_shapes(client):
    """ 两种错误结构并存：422 的 detail 是 list、约定 A 的业务错误 detail 是中文 str"""
    validation = await client.post("/projects", json={})
    business = await client.post("/projects/从未存在的项目/start")
    assert (validation.status_code, business.status_code) == (422, 404)
    assert type(validation.json()["detail"]) is list
    assert type(business.json()["detail"]) is str
    assert len(validation.json()["detail"]) == 1

# ─── 路由前缀不在 app 上 ───────────────────────────

# ─── 未启动项目的退化返回与包裹 ────────────────────

@pytest.mark.integration
async def test_state_on_an_archived_project_is_the_five_key_skeleton(client, make_project):
    """ …/state 退化体逐键相等，blackboard 是 dict 不是 list；未知 pid 拿到同一份骨架"""
    pid = await make_project("空壳")
    skeleton = {"started": False, "mode": "none", "agents": [], "blackboard": {}, "chat_history": []}
    controller.runtimes.pop(pid)
    await client.post(f"/projects/{pid}/archive")
    archived = await client.get(f"/projects/{pid}/state")
    unknown = await client.get("/projects/从未存在的项目/state")
    assert (archived.status_code, unknown.status_code) == (200, 200)
    assert archived.json() == skeleton
    assert unknown.json() == archived.json()
    assert type(archived.json()["blackboard"]) is dict

@pytest.mark.integration
async def test_three_reads_wrap_empty_shells_instead_of_erroring(client, make_project):
    """ 未知项目的 blackboard / agents / chat/history 给包了 key 的空壳 200；
 已启动项目给出真实内容 —— 四个读端点都不报 404"""
    pid = await make_project("空壳三兄弟")
    for target in ("从未存在的项目",):
        assert (await client.get(f"/projects/{target}/blackboard")).json() == {"blackboard": {}}
        assert (await client.get(f"/projects/{target}/agents")).json() == {"agents": []}
        assert (await client.get(f"/projects/{target}/chat/history")).json() == {"messages": []}
    assert (await client.get(f"/projects/{pid}/agents")).json()["agents"]
    assert (await client.get(f"/projects/{pid}/chat/history")).json()["messages"]
    statuses = [
        (await client.get(f"/projects/{pid}/{suffix}")).status_code
        for suffix in ("state", "blackboard", "agents", "chat/history")
    ]
    assert statuses == [200, 200, 200, 200]

@pytest.mark.integration
async def test_entry_detail_is_the_only_read_that_calls_absence_404(client, make_project):
    """ …/blackboard/entry/{id} 是唯一把「没有运行时」报成 404 的读端点；
 已启动项目里条目不存在是另一条 404 `条目不存在`"""
    pid = await make_project("条目404")
    missing_runtime = await client.get("/projects/从未存在的项目/blackboard/entry/1")
    assert missing_runtime.status_code == 404
    assert missing_runtime.json() == {"detail": ERR_NO_RUNTIME}
    missing_entry = await client.get(f"/projects/{pid}/blackboard/entry/1")
    assert missing_entry.status_code == 404
    assert missing_entry.json() == {"detail": "条目不存在"}
    shells = [
        (await client.get(f"/projects/{pid}/{suffix}")).status_code
        for suffix in ("state", "blackboard", "agents", "chat/history")
    ]
    assert shells == [200, 200, 200, 200]

@pytest.mark.integration
async def test_sandbox_stop_succeeds_even_with_nothing_to_stop(client, make_project):
    """ sandbox/stop 恒 200 {"success": true}（从来没有运行时也报成功）；只有项目不存在才 404"""
    pid = await make_project("恒真停止")
    controller.runtimes.pop(pid)
    assert pid not in controller.runtimes
    r = await client.post(f"/projects/{pid}/sandbox/stop")
    assert (r.status_code, r.json()) == (200, {"success": True})
    missing = await client.post("/projects/从未存在的项目/sandbox/stop")
    assert (missing.status_code, missing.json()) == (404, {"detail": ERR_PROJECT})

@pytest.mark.integration
async def test_talent_is_bare_while_routes_wrap_their_payload(client, make_project):
    """ 包裹不统一：talent 直接吐裸档案（含三类标识与在职状态），routes 包 key"""
    pid = await make_project("包裹")
    card = await agent_id_by_title(client, "产品经理")
    profile = await client.get(f"/talent/{card}")
    assert profile.status_code == 200
    assert sorted(profile.json()) == [
        "avatar", "card_back", "card_front", "created_at", "employment_status", "id_card",
        "is_creator", "is_creator_generated", "is_leader", "name", "name_lang", "origin",
        "recommended_model", "responsibilities", "resume", "system_prompt", "updated_at",
    ]
    assert len(profile.json()) == 17
    assert list((await client.get(f"/projects/{pid}")).json()) == ["project"]
    assert list((await client.get("/talent")).json()) == ["agents"]

