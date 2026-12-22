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


def test_req_judges_only_by_res_ok(api_src):
    """req 只按 res.ok 判成败，失败读 body.detail 抛 Error。"""
    assert re.search(r"if \(!res\.ok\)", api_src)
    assert "body.detail" in api_src
    assert "throw new Error(detail)" in api_src


@pytest.mark.parametrize("needle", [
    "req('/projects',",
    "/runtime",
    "/tasks",
    "/blackboard/entry/",
    "/projects/${projectId}/chat",
    "/projects/${projectId}/resources",
])
def test_resource_paths_exist(api_src, needle):
    """项目、运行状态、任务、黑板、聊天与资源路径都在 api.ts 里。"""
    assert needle in api_src


def test_removed_agent_routes_and_symbols_are_absent(api_src):
    """前端不再封装人才库、岗位/团队、Leader 或单聊接口。"""
    for removed in (
        "/talent", "/team", "/leader", "/agents/", "talentApi", "teamApi",
        "leaderApi", "refluxApi", "direct_chat", "id_card",
    ):
        assert removed not in api_src, removed


def test_downlink_frame_set_matches_new_protocol(socket_src):
    """下行帧分支集合与后端一致：运行状态、执行进度、黑板与产品状态。"""
    cases = set(re.findall(r"case '(\w+)':", socket_src))
    assert cases == {
        "init", "chat", "blackboard_update", "bb_entry",
        "tool_call_start", "tool_call_done",
        "execution_update", "execution_delta", "run_status", "product_update",
    }
    assert "agents" not in socket_src


def test_execution_progress_ui_and_retry_contract(api_src, socket_src):
    """发消息后能看到公司处理进度、已用时间与步骤；失败有重试入口，完成可后台提醒。"""
    chat = _read("frontend/src/components/ChatPanel.vue")
    run_card = _read("frontend/src/components/RunCard.vue")
    strip = _read("frontend/src/components/LiveActivityStrip.vue")
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    failure_panel = _read("frontend/src/components/MessageFailurePanel.vue")
    failures = _read("frontend/src/composables/messageFailures.ts")

    assert "client_message_id" in socket_src
    assert "发送中" in chat and "重新发送" in chat
    assert "executions" in socket_src and "execution_update" in socket_src
    assert "execution_delta" in socket_src and "run_status" in socket_src
    assert "product_update" in socket_src

    assert "RunCard" in chat and "LiveActivityStrip" in chat
    for needle in ("已用时", "处理过程", "正在生成回复", "查看详情", "aria-expanded"):
        assert needle in run_card, f"处理卡片缺少用户可见信息：{needle}"
    assert "execution.title" in run_card
    assert "正在处理：" in strip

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
    assert "runtimeApi.retryExecution" in workspace
    assert ':executions="executions"' in workspace and '@retry="onRetry"' in workspace

    assert "socketRunState" in workspace
    assert "productInfo" in workspace and "product_update" in socket_src
    assert "完成提醒" in workspace
    assert "Notification" in workspace
    assert "infinicorp.notifyOnDone" in workspace
    assert "onExecutionFinished" in socket_src
    assert "公司已回复" in workspace


def test_uplink_frames_and_connection(socket_src):
    """上行只发 chat；连接路径 /ws/{projectId}，切项目先断后连。"""
    assert "type: 'chat'" in socket_src
    assert "direct_chat" not in socket_src
    assert "/ws/" in socket_src
    connect_body = re.search(r"function connect\([\s\S]*?\n  \}", socket_src)
    assert connect_body and "disconnect()" in connect_body.group(0)


def test_block_order_matches_backend():
    """BlackboardPanel 的 BLOCK_ORDER id 序列与后端 BLOCK_IDS 完全一致。"""
    from backend.core.blackboard import BLOCK_IDS

    panel = _read("frontend/src/components/BlackboardPanel.vue")
    order_block = re.search(r"BLOCK_ORDER\s*=\s*\[([\s\S]*?)\]", panel)
    assert order_block
    front_ids = re.findall(r"id: '(\w+)'", order_block.group(1))
    assert front_ids == list(BLOCK_IDS)
    assert "prompts" in front_ids and "outputs" in front_ids


def test_superseded_split_and_lazy_detail():
    """条目按 superseded 分历史；detail 经 entryDetail 懒加载。"""
    panel = _read("frontend/src/components/BlackboardPanel.vue")
    assert "'superseded'" in panel
    assert "entryDetail" in panel


def test_model_config_api_paths_and_empty_prompt(api_src):
    """前端有模型配置接口封装，空配置提示至少添加一个模型，文案不再写智能体。"""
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
    assert "前往模型配置" in empty_banner
    assert "模型配置" in config_view
    assert "渠道名称" in config_view
    assert "公司资源" in config_view
    assert "智能体" not in empty_banner + config_view


def test_project_resources_form_and_api_contract(api_src):
    """前端提供项目资源表单（键/值/备注）和读写接口，并说明模型只读键和备注。"""
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    panel = _read("frontend/src/components/ProjectResourcesPanel.vue")
    assert "projectResourceApi" in api_src
    assert "/resources" in api_src
    assert "ProjectResourcesPanel" in workspace
    assert "公司资源" in workspace
    for needle in ("键", "值", "备注", "只能只读", "环境变量"):
        assert needle in panel
    assert "智能体" not in panel


def test_file_attachments_stay_in_composer_until_user_sends():
    """拖入或选择文件后先留在输入区，可补充说明、移除文件，确认后再发送。"""
    chat = _read("frontend/src/components/ChatPanel.vue")
    assert "pendingFiles" in chat and "pending-file" in chat
    assert "removePending" in chat and "移除文件" in chat
    assert "松开以添加文件" in chat

    upload_body = re.search(r"async function uploadFiles[\s\S]*?\n\}", chat)
    assert upload_body, "ChatPanel.vue 中找不到 uploadFiles"
    assert "emit('send'" not in upload_body.group(0), "文件上传完成后不应自动发送消息"

    send_body = re.search(r"function handleSend\(\)[\s\S]*?\n\}", chat)
    assert send_body, "ChatPanel.vue 中找不到 handleSend"
    assert "readyFiles" in send_body.group(0)
    assert "emit('send', content, files)" in send_body.group(0)
    assert "canSend" in chat


def test_company_name_can_be_renamed_from_list_and_workspace(api_src):
    """公司列表和工作区都能修改公司名称，改名后立即显示新名称。"""
    view = _read("frontend/src/components/ProjectsView.vue")
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    assert "update:" in api_src and "method: 'PUT'" in api_src
    assert "/projects/${id}" in api_src
    for name, source in (("ProjectsView.vue", view), ("ProjectWorkspace.vue", workspace)):
        assert "projectApi.update" in source, f"{name} 未调用改名接口"
        assert "公司名称不能为空" in source, f"{name} 缺少空名称提示"
        assert "保存" in source and "取消" in source
    assert "重命名" in view
    assert "修改公司名称" in workspace


def test_company_template_wizard_and_create_payload(api_src):
    """新建公司时可以选择 ASR 转写模板，创建请求会带上 template。"""
    view = _read("frontend/src/components/ProjectsView.vue")
    assert "asr_transcribe" in view
    assert "公司类型" in view
    assert "projTemplate" in view
    assert "template" in api_src
    assert "projectApi.create(projName.value, projDesc.value, projTemplate.value)" in view
    assert "Leader" not in view


def test_workspace_shows_direct_product_address(api_src):
    """产品运行后，工作区直接给出浏览器可打开的完整产品地址。"""
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    assert "productApi" in api_src
    assert "/projects/${projectId}/product" in api_src
    assert "window.location.origin" in workspace
    assert "status === 'running'" in workspace
    assert 'class="product-bar"' in workspace and ':href="productUrl"' in workspace
    assert 'target="_blank"' in workspace and 'rel="noopener"' in workspace
    assert re.search(r"setInterval\(\(\)\s*=>\s*\{[^}]*loadProduct\(\)", workspace)


def test_model_status_banner_is_wired_to_api(api_src):
    """模型额度用完、下架或密钥失效时，页面醒目提示并可一键重新检测。"""
    for needle in ("req('/model-status')", "/model-status/check"):
        assert needle in api_src
    app_src = _read("frontend/src/App.vue")
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    banner = _read("frontend/src/components/ModelStatusBanner.vue")
    status = _read("frontend/src/composables/useModelStatus.ts")
    assert 'role="alert"' in banner
    for needle in ("重新检测", "前往模型配置"):
        assert needle in banner
    assert re.search(
        r"function onModelConfigChanged\(\)\s*\{[^}]*checkModelStatus\(\)", app_src
    )
    assert '@changed="onModelConfigChanged"' in app_src
    assert re.search(
        r"onMounted\(\(\)\s*=>\s*\{[^}]*startModelStatusPolling\(\)", app_src
    )
    assert "<ModelStatusBanner" in workspace
    assert re.search(r"<ModelStatusBanner v-if=\"view !== 'workspace'\"", app_src)
    assert re.search(r"\.chat-slot\s*\{[^}]*min-height:\s*0", workspace)
    assert re.search(r"if \(recheckQueued\)\s*\{[^}]*checkModelStatus\(\)", status)
    assert re.search(r"next\.checked === false", status)


def test_project_resources_form_keeps_unsaved_rows_when_switching_tabs():
    """项目资源表单里还没保存的内容，切到黑板再切回来不会丢。"""
    workspace = _read("frontend/src/components/ProjectWorkspace.vue")
    assert re.search(
        r"<ProjectResourcesPanel[^>]*v-if=\"resourcesOpened\"[^>]*v-show=\"rightPanel === 'resources'\"",
        workspace,
    )


def test_frontend_removes_agent_concepts():
    """前端源码不再出现 Leader / 智能体 / 人才库 / 岗位 / 成员等已移除概念。"""
    offenders = []
    for path in sorted((FE / "src").rglob("*")):
        if not path.is_file() or path.suffix not in (".vue", ".ts", ".css"):
            continue
        text = path.read_text(encoding="utf-8")
        for word in ("智能体", "Leader", "leader", "人才库", "岗位", "agent_id", "agent_name"):
            if word in text:
                offenders.append((str(path.relative_to(ROOT)), word))
    assert not offenders, offenders


def test_modal_overlays_use_shared_close_rule():
    """弹窗遮罩统一用“按下和松开都在遮罩上才关闭”的规则，不再出现 @click.self。"""
    helper = (FE / "src" / "composables" / "useOverlayClose.ts").read_text(encoding="utf-8")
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
    assert overlays >= 2, "没有找到遮罩弹窗，检查规则是否失效"
    assert not offenders, (
        "遮罩弹窗必须用 overlayClose 的统一规则，不能直接写 @click.self：\n" + "\n".join(offenders)
    )