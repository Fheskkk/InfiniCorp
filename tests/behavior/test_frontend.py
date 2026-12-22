"""前端关键契约。

只钉前后端之间的跨层契约点：API 路径、请求体字段名、WS 帧类型、block 集合、
构建与端口约定。不钉行号、不钉组件内部实现。
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FE = ROOT / "frontend"

def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")

@pytest.fixture(scope="module")
def pkg() -> dict:
    return json.loads(_read("frontend/package.json"))

@pytest.fixture(scope="module")
def api_src() -> str:
    return _read("frontend/src/api.ts")

@pytest.fixture(scope="module")
def socket_src() -> str:
    return _read("frontend/src/composables/useProjectSocket.ts")

# ─── 技术栈与构建 ─────────────────────────────────────

# ─── 无前端测试运行器 ─────────────────────────────────

# ─── dev 代理与端口 ───────────────────────────────────

# ─── REST 客户端错误处理 ──────────────────────────────

def test_req_judges_only_by_res_ok(api_src):
    """req 只按 res.ok 判成败，失败读 body.detail 抛 Error（422 数组 detail 未处理）"""
    assert re.search(r"if \(!res\.ok\)", api_src)
    assert "body.detail" in api_src
    assert "throw new Error(detail)" in api_src

# ─── REST 资源路径与后端对齐 ──────────────────────────

@pytest.mark.parametrize("needle", [
    "req('/talent')",
    "req('/projects',",
    "/team/positions",
    "/blackboard/entry/",
    "/chat",
])
def test_resource_paths_exist(api_src, needle):
    """talent / project / team / blackboard / chat 五组资源路径都在 api.ts 里"""
    assert needle in api_src

# ─── 组队写操作的请求体字段 ───────────────────────────

def test_assign_body_uses_id_card(api_src):
    """assign 请求体是 {"id_card": ...}；传 agent_id_card 会静默落空，禁止出现"""
    assert re.search(r"assign[\s\S]{0,400}?id_card", api_src)
    assert "agent_id_card" not in api_src

def test_clone_out_body(api_src):
    """cloneOut 请求体带 id_card 与 new_name"""
    m = re.search(r"cloneOut[\s\S]{0,400}?new_name", api_src)
    assert m and "id_card" in m.group(0)

# ─── / WS 契约 ─────────────────────────────────

def test_downlink_frame_set_matches_s014(socket_src):
    """下行帧分支集合恰好 = 11 种（含执行进度、进度增量、Leader 状态与产品状态）"""
    cases = set(re.findall(r"case '(\w+)':", socket_src))
    assert cases == {
        "init", "chat", "blackboard_update", "bb_entry",
        "agent_status", "tool_call_start", "tool_call_done",
        "execution_update", "execution_delta", "leader_status", "product_update",
    }


def test_leader_progress_ui_and_retry_contract(api_src, socket_src):
    """发消息后能看到 Leader 正在做什么、已用时间和步骤；失败有重试入口，完成可在后台提醒"""
    chat = _read("frontend/src/components/ChatPanel.vue")
    run_card = _read("frontend/src/components/LeaderRunCard.vue")
    strip = _read("frontend/src/components/LiveActivityStrip.vue")
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    failure_panel = _read("frontend/src/components/MessageFailurePanel.vue")
    failures = _read("frontend/src/composables/messageFailures.ts")

    # 发送即显示用户消息，并带上客户端消息标识用于回显合并
    assert "client_message_id" in socket_src
    assert "发送中" in chat and "重新发送" in chat
    assert "executions" in socket_src and "execution_update" in socket_src
    assert "execution_delta" in socket_src and "leader_status" in socket_src
    assert "product_update" in socket_src

    # Leader 处理卡片：阶段、已用时、可展开步骤、流式草稿
    assert "LeaderRunCard" in chat and "LiveActivityStrip" in chat
    for needle in ("已用时", "处理过程", "正在生成回复", "查看详情", "aria-expanded"):
        assert needle in run_card, f"处理卡片缺少用户可见信息：{needle}"
    assert "正在处理：" in strip

    # 失败提示统一在所属用户消息下方显示，不单独渲染系统失败消息
    assert "failure-card" not in chat
    assert "MessageFailurePanel" in chat and "failureSummaries" in chat
    assert "groupFailuresByMessage" in failures and "summarizeMessageFailures" in failures
    assert "处理失败（已尝试" in failures and "正在重试" in failures
    assert "重试后已成功" in failures
    assert "查看尝试记录" in failure_panel and "原因：" in failure_panel
    assert "可以把需求拆小一些再发送" in failures
    assert "meta.resolved" in failures
    assert "retryExecution" in api_src
    assert "executions/${executionId}/retry" in api_src
    assert "method: 'POST'" in api_src
    assert "leaderApi.retryExecution" in workspace
    assert ":executions=\"executions\"" in workspace and "@retry=\"onRetry\"" in workspace

    # 顶部状态实时更新，产品状态可实时刷新；完成提醒可开关
    assert "socketLeaderState" in workspace
    assert "productInfo" in workspace and "product_update" in socket_src
    assert "完成提醒" in workspace
    assert "Notification" in workspace
    assert "infinicorp.notifyOnDone" in workspace
    assert "onExecutionFinished" in socket_src

def test_uplink_frames(socket_src):
    """群聊发 chat，私聊发 direct_chat + id_card；连接路径 /ws/{projectId}，切项目先断后连"""
    assert "type: 'chat'" in socket_src
    assert "type: 'direct_chat'" in socket_src
    assert re.search(r"direct_chat',\s*id_card", socket_src) or re.search(
        r"type:\s*'direct_chat',\s*id_card", socket_src)
    assert "/ws/" in socket_src
    connect_body = re.search(r"function connect\([\s\S]*?\n  \}", socket_src)
    assert connect_body and "disconnect()" in connect_body.group(0)

# ─── 黑板面板与后端 6 block 对齐 ──────────────────────

def test_block_order_matches_backend():
    """BlackboardPanel 的 BLOCK_ORDER id 序列与后端 BLOCK_IDS 完全一致"""
    from backend.core.blackboard import BLOCK_IDS

    panel = _read("frontend/src/components/BlackboardPanel.vue")
    order_block = re.search(r"BLOCK_ORDER\s*=\s*\[([\s\S]*?)\]", panel)
    assert order_block, "面板不再维护 BLOCK_ORDER 兜底表"
    front_ids = re.findall(r"id: '(\w+)'", order_block.group(1))
    assert front_ids == list(BLOCK_IDS)

def test_superseded_split_and_lazy_detail():
    """条目按 superseded 分历史；detail 经 entryDetail 懒加载"""
    panel = _read("frontend/src/components/BlackboardPanel.vue")
    assert "'superseded'" in panel
    assert "entryDetail" in panel

# ─── 模型配置入口与空配置提示 ─────────────────────────

def test_model_config_api_paths_and_empty_prompt(api_src):
    """前端有模型配置接口封装，且空配置时提示用户至少添加一个模型"""
    for needle in (
        "req('/model-config')",
        "/model-config/channels",
        "/model-config/default-model",
        "has_api_key",
    ):
        assert needle in api_src
    empty_banner = _read("frontend/src/components/ModelEmptyBanner.vue")
    config_view = _read("frontend/src/components/ModelConfigView.vue")
    assert "至少添加一个模型" in empty_banner
    assert "至少添加一个模型" in config_view
    assert "渠道名称" in config_view
    assert "公司资源" in config_view


def test_project_resources_form_and_api_contract(api_src):
    """前端提供项目资源表单（键/值/备注）和读写接口，并标注智能体只读"""
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    panel = _read("frontend/src/components/ProjectResourcesPanel.vue")
    assert "projectResourceApi" in api_src
    assert "/resources" in api_src
    assert "ProjectResourcesPanel" in workspace
    assert "公司资源" in workspace
    for needle in ("键", "值", "备注", "只能只读", "环境变量"):
        assert needle in panel

def test_company_template_wizard_and_create_payload(api_src):
    """新建公司时可以选择 ASR 转写模板，创建请求会带上 template。"""
    view = _read("frontend/src/components/ProjectsView.vue")
    assert "asr_transcribe" in view
    assert "公司类型" in view
    assert "projTemplate" in view
    assert "template" in api_src
    assert "projectApi.create(projName.value, projDesc.value, projTemplate.value)" in view


# ─── 项目产品入口 ─────────────────────────────────────

def test_workspace_shows_direct_product_address(api_src):
    """ 产品运行后，项目工作区直接给出浏览器可打开的完整产品地址，不靠智能体转告 """
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    assert "productApi" in api_src, "前端缺少项目产品接口封装"
    assert "/projects/${projectId}/product" in api_src, "前端没有读取项目产品信息的接口路径"
    assert "window.location.origin" in workspace, "产品完整地址要基于当前浏览器访问地址生成"
    assert "status === 'running'" in workspace, "只有产品运行时才展示可打开的地址"
    assert 'class="product-bar"' in workspace and ':href="productUrl"' in workspace
    assert 'target="_blank"' in workspace and "rel=\"noopener\"" in workspace
    assert re.search(r"setInterval\(\(\)\s*=>\s*\{[^}]*loadProduct\(\)", workspace), \
        "工作区定时刷新时要同步刷新产品状态，产品上线后无需手动刷新"

# ─── 模型不可用提示 ──────────────────────────────────

def test_model_status_banner_is_wired_to_api(api_src):
    """ 模型额度用完、下架或密钥失效时，页面上有醒目提示，并能一键重新检测；项目工作区里也看得到"""
    for needle in ("req('/model-status')", "/model-status/check"):
        assert needle in api_src
    app_src = _read("frontend/src/App.vue")
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    banner = _read("frontend/src/components/ModelStatusBanner.vue")
    status = _read("frontend/src/composables/useModelStatus.ts")
    assert 'role="alert"' in banner
    for needle in ("重新检测", "前往智能体模型"):
        assert needle in banner
    # 保存模型配置后自动重新检测：处理函数里真的调用了检测，而不只是引入了它
    assert re.search(r"function onModelConfigChanged\(\)\s*\{[^}]*checkModelStatus\(\)", app_src), \
        "保存模型配置后应自动重新检测"
    assert "@changed=\"onModelConfigChanged\"" in app_src
    assert re.search(r"onMounted\(\(\)\s*=>\s*\{[^}]*startModelStatusPolling\(\)", app_src), "应用启动后要开始读取模型状态"
    # 工作区顶栏是绝对定位，会盖住 App 层的横幅，所以工作区内部要自己显示；App 层在工作区里让位
    assert "<ModelStatusBanner" in workspace, "项目工作区内也要显示模型不可用提示"
    assert re.search(r"<ModelStatusBanner v-if=\"view !== 'workspace'\"", app_src)
    # 横幅出现时聊天区只占剩下的高度，输入框不能被挤出窗口
    assert re.search(r"\.chat-slot\s*\{[^}]*min-height:\s*0", workspace)
    # 检测进行中又保存了新配置时，不能丢掉这次重新检测
    assert re.search(r"if \(recheckQueued\)\s*\{[^}]*checkModelStatus\(\)", status), "排队的重新检测必须被执行"
    # 没有可检测的模型时，不能声称“已重新检测”
    assert re.search(r"next\.checked === false", status)


def test_project_resources_form_keeps_unsaved_rows_when_switching_tabs():
    """ 项目资源表单里还没保存的内容，切到黑板再切回来不会丢"""
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    assert re.search(r"<ProjectResourcesPanel[^>]*v-if=\"resourcesOpened\"[^>]*v-show=\"rightPanel === 'resources'\"", workspace), \
        "项目资源表单打开后要一直保留（v-show），不能随标签切换被销毁"

# ─── 弹窗遮罩关闭规则 ────────────────────────────────

def test_modal_overlays_use_shared_close_rule():
    """ 弹窗遮罩统一用“按下和松开都在遮罩上才关闭”的规则，不再出现点遮罩就关的 @click.self 写法"""
    helper = (FE / "src" / "composables" / "useOverlayClose.ts").read_text(encoding="utf-8")
    # 规则本身的三个要点必须写在对应位置：按下、松开都只认“左键且落在遮罩本身”，点击时三者同时成立才关闭
    assert "downOnOverlay = event.button === 0 && event.target === event.currentTarget" in helper
    assert "upOnOverlay = event.button === 0 && event.target === event.currentTarget" in helper
    assert "const shouldClose = downOnOverlay && upOnOverlay && event.target === event.currentTarget" in helper
    overlays = 0
    offenders = []
    for path in sorted((FE / "src").rglob("*.vue")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "@click.self" in line:
                offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
            if 'class="modal-overlay"' not in line:
                continue
            overlays += 1
            if "@click" in line or "v-bind=" not in line:
                offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
    assert overlays >= 4, "没有找到遮罩弹窗，检查规则是否失效"
    assert not offenders, (
        "遮罩弹窗必须用 overlayClose 的统一规则，不能直接写 @click.self：\n" + "\n".join(offenders)
    )

# ─── 视图结构与版本号 ────────────────────────────────

