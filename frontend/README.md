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
├── App.vue                     # 顶栏与三视图切换
├── api.ts                      # REST 封装
├── style.css                   # 全局样式与 CSS 变量
├── composables/
│   └── useProjectSocket.ts     # 项目级 WebSocket
└── components/
    ├── ProjectsView.vue        # 项目列表与新建向导
    ├── TalentPoolView.vue      # 人才库
    ├── ProjectWorkspace.vue    # 工作区：团队、聊天、黑板、活动日志
    ├── ChatPanel.vue           # 对话
    ├── BlackboardPanel.vue     # 黑板六分区
    └── ActivityLogPanel.vue    # 活动日志
```

## 数据流

- **HTTP**：全部经 `src/api.ts` 的 `req()`；非 2xx 时抛出服务端 `detail`。
- **WebSocket**：`useProjectSocket.connect(projectId)` 连接 `/ws/{project_id}`，
  断开后定时重连。消费事件：`init`、`chat`、`blackboard_update`、`bb_entry`、
  `agent_status`、`tool_call_start`、`tool_call_done`。
- **黑板初始数据来自 WebSocket 的 `init`**；条目详情按需通过 HTTP 懒加载。

## 已知限制

- 前端没有 JavaScript 测试框架；现有覆盖是 Python 侧对源码契约的静态断言。
- 本地模式（没有 Docker）没有工具事件帧，界面上的工具调用面板会为空。
- 项目名称与描述的长度校验在服务端，前端向导未同步拦截。