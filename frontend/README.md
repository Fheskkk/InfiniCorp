# InfiniCorp 前端

Vue 3 + TypeScript + Vite 的单页应用，是 InfiniCorp 的浏览器界面。

## 开发

```bash
npm install
npm run dev      # Vite dev server，端口 5174
```

开发时后端需另行启动（`python -m backend.main`，默认 `0.0.0.0:8800`）。
Vite 把 `/api` 与 `/ws` 代理到 8800。

```bash
npm run lint      # ESLint 检查
npm run typecheck # vue-tsc 类型检查
npm run build     # 先类型检查，再 vite build，产物写 frontend/dist/
npm run preview   # 预览构建产物
```

生产与局域网访问由后端托管 `frontend/dist`，不需要单独运行前端。
⚠️ 后端在导入时检查 `frontend/dist`，构建或删除该目录后需要重启后端。

## 技术栈

运行时依赖只有 `vue`。没有 vue-router、没有 Pinia、没有组件库、没有请求库
（HTTP 使用原生 `fetch`）。导航由 `App.vue` 的一个视图状态切换。

## 目录结构

```
src/
├── main.ts                     # 创建并挂载应用
├── App.vue                     # 顶栏与视图切换（公司 / 模型配置）
├── api.ts                      # REST 封装
├── style.css                   # 全局样式与 CSS 变量
├── composables/
│   ├── useProjectSocket.ts     # 项目级 WebSocket
│   └── messageFailures.ts      # 按消息归并失败记录、生成尝试记录与处理建议
└── components/
    ├── ProjectsView.vue        # 公司列表与新建向导（含公司业务模板）
    ├── ProjectWorkspace.vue    # 工作区：聊天、黑板、活动日志、公司资源、完成提醒
    ├── ChatPanel.vue           # 公司对话、文件上传、失败重试、后台处理活动条
    ├── RunCard.vue             # 执行处理步骤卡片与流式草稿
    ├── LiveActivityStrip.vue   # 后台活跃执行条
    ├── MessageFailurePanel.vue # 消息下方合并展示失败次数、尝试记录与重试
    ├── BlackboardPanel.vue     # 黑板八分区（提示词/任务/模型输出/结论/产物/失败/认领/交付）
    ├── ActivityLogPanel.vue    # 活动日志（按时间/类型/执行者筛选）
    ├── ProjectResourcesPanel.vue # 公司资源表单
    └── ModelConfigView.vue     # 模型渠道与默认模型配置
```

## 数据流

- **HTTP**：全部经 `src/api.ts` 的 `req()`；非 2xx 时抛出服务端 `detail`。
- **WebSocket**：`useProjectSocket.connect(projectId)` 连接 `/ws/{project_id}`，
  断开后定时重连。消费事件：`init`、`chat`、`blackboard_update`、`bb_entry`、
  `tool_call_start`、`tool_call_done`、`execution_update`、`execution_delta`、
  `run_status`、`product_update`。
- 用户消息采用乐观发送并携带 `client_message_id`，服务端回显后原位替换本地消息；
  断线或发送失败时本地消息标为“未送达”，可重新发送。
- 执行进度来自 `execution_update` / `execution_delta`：用户消息下方显示处理卡片
  （标题、阶段、已用时、可展开步骤、流式草稿），后台执行显示在活动条里。任务执行卡片显示任务标题，
  协调步骤显示“公司处理”。失败记录按原用户消息归并在消息下方展示：显示已尝试次数、每次尝试的时间与原因、
  最新原因与处理建议；重试进行中显示“正在重试”，重试成功后显示“重试后已成功”（刷新后服务端会给旧失败记录
  补上 `resolved` 标记）。只有一张主“重试”按钮，始终重试最近一次失败。
- **黑板初始数据来自 WebSocket 的 `init`**，`init` 同时带上 `run_state` 与活跃 `executions`；
  条目详情按需通过 HTTP 懒加载。
- “完成提醒”开关保存在 `localStorage` 的 `infinicorp.notifyOnDone`；开启且页面在后台时，
  你发的消息处理完成或失败会发送浏览器通知。

## 已知限制

- 前端没有 JavaScript 测试框架；现有覆盖是 Python 侧对源码契约的静态断言。
- 本地模式（没有 Docker）没有工具事件帧，界面上的工具调用面板会为空；宿主调试模式的进度事件同样
  由统一黑板程序产生。
- 项目名称与描述的长度校验在服务端，前端向导未同步拦截。