# InfiniCorp 系统架构

> 本文描述当前实现的结构。运行与排错手册在 [operations.md](operations.md)。

## 一、核心概念

- **公司（项目 Project）**：一家独立的业务单元。每个项目有专属数据目录、容器、黑板、工作区、项目资源与产品服务。
- **黑板 Blackboard**：append-only 条目流，共有 8 个分区：
  `prompts` 提示词、`tasks` 任务、`outputs` 模型输出、`facts` 结论、`artifacts` 产物、`failures` 失败、`claims` 认领、`delivery` 交付。
- **提示词片段**：存放在 `prompts` 分区，条目 detail 包含 `{title, slot, order, content, tools, applies_to}`。
  基础片段（系统规则、协调规则、回复格式、任务交付规则、通用任务规则、各类触发指令）在运行时启动时补齐；
  公司模板写入公司流程、验收标准与角色/任务提示词；更新片段时插入新版本并把旧版本标记为 superseded。
- **任务**：存放在 `tasks` 分区，不再归属岗位或任何智能体；任务通过 `prompt_keys` 引用提示词片段。
- **模型输出**：每次模型调用、工具结果与程序补充指令按顺序写入 `outputs` 分区，是下一轮组装提示词的来源。
- **LLM 资源**：项目共享的模型调用入口，使用全局模型配置（容器内经模型网关），由项目每日调用预算计数。
- **黑板程序 BlackboardProgram**：统一调度与最小循环的确定性程序。

系统不包含预置角色、智能体档案、岗位、人才库或个人技能记忆；提示词按规则从黑板现场拼接。

## 二、提示词组装规则

`PromptAssembler` 在每次调用模型前重新读取黑板：

1. **稳定前缀**（第一个 system 消息）：`slot=system` 与 `slot=company` 的提示词片段，加上协调步骤的
   `slot=coordinator` 片段（协调规则、回复格式），或任务步骤的 `slot=task` 片段加任务 `prompt_keys`
   指定的片段；按 `order`、`key`、条目 id 固定排序，保证同类执行前缀逐字节一致，便于命中模型服务前缀缓存。
   `applies_to` 命中的片段也按同一规则拼接。
2. **动态上下文**（第二个 system 消息）：项目环境（工作区说明、产品运行状态、交付方式）、项目资源的键与备注
   （不含值）。协调步骤额外包含可用提示词清单、项目目标与用户工作请求（`work_orders`）、最近任务与最近交付；
   任务步骤不包含会话历史。
3. **对话与任务消息**：协调步骤带最近 10 条用户/公司聊天以及关键词命中的更早消息（去掉当前消息本身），
   当前用户消息或触发指令来自黑板 `prompt:trigger:<trigger>`；任务步骤的用户消息是当前任务说明、此前尝试与
   相关资料。
4. **本轮循环历史**：从 `outputs` 分区按 `output:<execution_id>:` 前缀读回，重建 assistant（含 tool_calls）、
   tool 结果与程序指令（user）消息。因此同一执行内的每一步都从黑板重新组装，而不是依赖进程内易变历史。
5. **工具定义**：由工具代理按执行类型与提示词片段声明的 `tools` 组装为 OpenAI function schema；仍支持
   `capability_request` 按需装载。

## 三、统一最小循环

每次模型执行（协调步骤或任务步骤）共用同一套 `work_executions` 记录与循环：

1. 黑板程序调度排队执行，认领任务并固定工具权限快照；
2. `PromptAssembler` 从黑板组装提示词；
3. 调用共享 `LLMResource`（流式优先，失败回退非流式；每次请求计入项目每日预算）；
4. **模型输出立即写入黑板 `outputs` 分区**，detail 记录 content、tool_calls、prompt_entry_ids、prompt_keys、model；
5. 程序决定下一步：
   - 有工具调用：逐个执行，结果写入 `outputs`，继续下一轮；
   - 最终文本：协调步骤解析四段回复（`company-meta` JSON 块），按触发类型写入聊天或仅记活动日志；
     任务步骤写入 artifacts/delivery 并触发协调步骤的 `task_delivered`；
   - 空回复：写入一条程序指令重试一次，仍为空按失败收尾（用户消息触发时显示失败面板与重试按钮）；
   - 预算到顶、异常、取消：按各自语义收尾并持久化。
6. 每次执行结束写 `execution:<id>` 平台事实；空回复、工具参数解析失败、动作轮次上限（`round_limit`）都有明确记录。

并发：同一项目的协调步骤串行（最多 1 个），任务步骤最多同时 5 个；任务由程序认领并持有 300 秒租约，执行期间续期，
过期后取消原执行并标记失败。失败任务不会自动重试，可由协调步骤显式 `task_retry`。

## 四、运行拓扑

```
浏览器
  │  HTTP /api  ·  WebSocket /ws/{project_id}
  ▼
宿主主服务（FastAPI，8800）
  ├── 用户 API：项目、运行状态、任务、活动日志、产品入口、公司资源
  ├── 项目编排：ProjectServiceManager / ProjectContainerManager / Controller
  └── 模型网关（独立应用，0.0.0.0:8890，项目令牌鉴权）
        │
        ▼
项目容器（infinicorp/project:latest）
  ├── 项目服务（8811）：黑板程序、提示词组装、LLM 资源、任务调度、对话
  └── 产品服务（8000）：项目产出的可访问站点
```

宿主把 `DATA_ROOT/projects/{project_id}` 挂载到容器 `/infinicorp`。项目数据与内部日志随项目持久化；
容器停止、删除并重建后，项目服务按持久状态恢复，固定产品地址不变。宿主模式与容器模式共用同一套
`ProjectRuntime`、`BlackboardProgram` 与提示词组装，仅在工具执行环境与模型访问路径上不同。

### 模型资源与预算

- 全局模型渠道配置保存在用户目录 `~/.infinicorp/config.json`（初始为空，由前端「模型配置」增删改；
  可用 `INFINICORP_CONFIG_PATH` 覆盖）。网关按请求模型引用解析渠道与上游模型，配置修改后下一次请求生效。
- 每个项目每天一份模型调用预算（`project_budgets`）。计数唯一发生在项目运行时：每次请求发送前由
  `ModelBudget.try_consume` 加 1，重试/超时/错误各计一次；正好用满上限后切到 `budget_exhausted`，
  用户可提高当日上限继续。模型网关只做令牌鉴权与转发，不重复计费。
- 模型网关转发每个请求后把结果写入 `DATA_ROOT/model_health.json`（`model_health.py`）：额度用完、模型不可用、
  密钥无效等不可恢复错误立即提示；限流、5xx、网络错误需持续两分钟才提示；任何一次成功即恢复。状态接口为
  `GET /api/model-status` 与 `POST /api/model-status/check`。网关返回的错误会遮盖宿主 API 密钥。
- 参数兼容（`backend/llm/param_compat.py`）：上游明确拒绝 `temperature` 等可选参数时去掉参数或把
  `max_tokens` 改名为 `max_completion_tokens` 后重试并记住，最多调整 4 次；上下文超长等无法通过去参数解决的错误不重试。
- 模型输出不额外设置平台上限，由用户模型服务与密钥额度控制；`finish_reason=length` 识别为截断失败并给出处理建议。

## 五、项目内部

### 黑板

- 只进不出：更新 = 插入新行 + 把旧行标记 `superseded`，历史永不原地改写。
- 可见范围：`project`（用户/模型/平台可读）、`delivery`（用户交付视图）、`platform`（仅程序/系统写入与读取，
  不进入模型提示词与用户黑板视图）。
- `summary` / `detail` 分层：列表只返回摘要，全文按条目 id 懒加载；提示词组装按前缀批量读取 detail。
- 来源 `source` 取 `system` / `program` / `model` / `user`。

### 公司模板

创建公司时可指定 `template`：

- `asr_transcribe`（ASR 转写公司）：补默认业务描述；写入工作区 `company/PLAYBOOK.md` 与 `tools/asr_transcribe.py`；
  在黑板写入 `prompt:company:playbook`、`prompt:company:acceptance`、`prompt:role:transcribe`、
  `prompt:role:qa`，以及 `company:profile` 事实（模板、名称、使命、提示词 key 列表）。
- `custom`（自定义公司）：写入通用公司工作准则、验收标准与基础提示词，不添加角色片段。

用户提交工作后，公司按黑板上的标准流程发布任务、独立质检并用 `send_file` 交付最终文件；交付后保持运行。
平台不会把第一个需求自动变成“首个可访问产品”任务；产品服务保留给业务本身需要网站/服务的公司。

### 巡检（心跳）与恢复

- 心跳间隔 10 分钟；只有项目处于 `active + working`、距离最近一次真实活动满 10 分钟，且没有排队/运行中的执行或任务
  时才触发。
- 巡检指令来自黑板 `prompt:trigger:heartbeat`，结果只写活动日志（`program_decision` / `内部巡检`），不进入聊天。
- 容器重建后，此前跑过协调步骤的 `working` 公司自动触发 `recovery`（结果同样只记活动日志）；
  `paused / waiting_user / budget_exhausted / completed / archived` 不自动恢复。
- 暂停期间的用户消息持久化为排队执行，不调用模型；继续项目后自动处理。已关闭（completed）的公司再次收到用户消息时
  自动恢复为 `active + working`。

### 产品服务（可选）

公司业务需要网站/服务时，项目服务在容器内托管站点。宿主通过 `/products/{project_id}/` 代理访问，浏览器侧完整地址
由平台前端基于当前访问地址生成并显示在工作区顶部；产品版本只在成功部署后递增。普通文件类工作不需要产品服务。

### 公司资源（项目资源）

项目需要外部 LLM、ASR、搜索、其他 API 或 SSH 时，用户在「公司资源」表单填写键/值/备注，保存在项目库
`project_resources` 表。键必须是合法环境变量名且不能占用平台保留名；保存后注入容器内 `shell_exec` 命令与产品进程。
模型上下文中只显示键与备注，不显示值。

## 六、数据布局

```
DATA_ROOT/
├── projects.db                 全局库：项目索引（status/run_state/started/runtime_mode）、预算、
│                               活动日志、work_executions、runtime_events、项目资源、工具调用
├── projects/{project_id}/
│   ├── project.db              项目库：同一套当前表结构（无旧智能体/岗位/技能/记忆表）
│   ├── workspace/              项目工作区（uploads / outputs / tools / company 等）
│   ├── logs/runtime.log        项目运行时日志
│   ├── manifest.json           项目清单（无密钥）
│   └── .infinicorp-runtime.json 私有运行时配置：模型网关地址与令牌（0600）
├── model_gateway_secret        项目令牌派生密钥（0600）
└── model_health.json           最近一次模型调用结果（可随时删除）
```

旧版本数据不迁移；数据库初始化直接创建当前结构。

## 七、主要模块

| 模块 | 职责 |
|---|---|
| `backend/api/routes.py` | 用户 REST 与 WebSocket、项目文件与沙箱接口 |
| `backend/api/runtime_routes.py` | 运行状态、任务、预算与暂停/继续/停止/重开 |
| `backend/api/model_config_routes.py` / `model_status_routes.py` | 模型配置与模型可用性状态接口 |
| `backend/core/blackboard.py` | 八分区 append-only 黑板与可见范围过滤 |
| `backend/core/prompt_fragments.py` | 提示词片段读写、基础片段与触发指令 |
| `backend/core/prompt_assembler.py` | 按规则从黑板组装结构化提示词与工具 |
| `backend/core/company_templates.py` | 公司业务模板：工作区资料、提示词片段与公司资料 |
| `backend/core/company_assets/asr_transcribe.py` | ASR 转写脚本模板 |
| `backend/core/llm_resource.py` | 项目共享 LLM 调用入口 |
| `backend/core/model_budget.py` | 每日调用预算与预算包装客户端 |
| `backend/core/blackboard_program.py` | 统一最小循环、触发调度、工具执行与收尾 |
| `backend/core/blackboard_tasks.py` | 黑板任务发布、认领、租约、交付、失败与重试 |
| `backend/core/tool_broker.py` | 按步骤类型的工具权限快照与按需装载 |
| `backend/core/tools.py` | 文件/命令/产品/任务/提示词/黑板工具实现 |
| `backend/core/program_tools.py` | 协调步骤专属工具 schema |
| `backend/core/reply_format.py` | 四段回复解析与完成汇报 |
| `backend/core/execution_progress.py` | 执行进度快照与实时广播 |
| `backend/core/project_runtime.py` | 项目运行时：黑板、程序、产品、对话、资源、暂停/继续 |
| `backend/core/project_service.py` | 容器内项目服务与内部 HTTP/WS 接口 |
| `backend/core/project_service_manager.py` | 宿主侧项目服务编排与请求转发 |
| `backend/core/container_manager.py` | 项目容器创建、停止、删除与重建 |
| `backend/core/model_gateway.py` | 项目令牌鉴权、按模型配置转发与参数兼容 |
| `backend/core/model_health.py` | 模型可用性状态与重新检测 |
| `backend/core/model_config.py` | 用户级模型渠道配置读写与模型解析 |
| `backend/core/runtime_config.py` | 项目容器私有运行时配置与子进程环境隔离 |
| `backend/core/project_resources.py` | 项目资源校验、存储、只读视图与环境变量映射 |
| `backend/db/database.py` | 全局库、数据目录与退出收尾 |

## 八、边界

- 用户 API 与 WebSocket 目前没有鉴权，只适合可信网络。
- 本地模式（没有 Docker 时）直接在宿主执行工具，没有隔离，仅用于开发。
- 公网部署与多机编排不在当前范围内。