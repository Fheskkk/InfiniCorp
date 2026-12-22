# 测试分层与运行手册

> 目标：测试是这个项目唯一的质量关口。改一个小问题时只跑相关测试，几分钟内完成；
> 全量测试只在准备发布或做了影响全局的大改动之后跑。
> 文档与代码冲突时以代码为准，并回头修本文档。

## 1. 当前测试规模

- 共收集 422 条测试：419 条离线测试 + 3 条真实 Docker 测试。
- 全量离线测试 419 条：约 60 秒（随机器负载波动）。
- 分层和模块只影响“跑哪些测试”，不改变任何一条测试的检查内容；同一条测试可带多个层标记
  （例如冒烟/契约测试同时属于集成层或静态契约）。

## 2. 分层

| 层 | 保护什么 | 命令 | 什么时候跑 | 当前耗时 |
|---|---|---|---|---|
| 静态检查 | 后端编译、Python lint、Python 类型检查、前端 lint、前端类型检查与构建 | `scripts/test.sh static` | 改后端入口/配置、改前端、发布前 | 首次约 60 秒（含一次性构建 CI 镜像/安装前端依赖），之后约 20 秒 |
| 冒烟 | 应用能启动、能建公司并按 ASR 模板写入提示词与流程、能和公司对话、WebSocket 能连上、健康检查正常 | `scripts/test.sh smoke` | 每次改动后先跑；不确定该跑哪层时也先跑它 | 约 3 秒（4 条标记用例） |
| 单元 | 纯逻辑与源码扫描：黑板工具/模型配置与调用输出处理、容器生命周期、网关与模型状态、配置、单元层契约 | `scripts/test.sh unit` | 改纯逻辑、改局部函数、改配置默认值 | 约 15 秒（115 条） |
| 契约 | 前端源码和后端接口/协议对得上：API 路径、请求字段、WebSocket 帧、黑板分区、公司模板创建参数 | `scripts/test.sh contract` | 改前端请求、WebSocket、后端路由或接口字段 | 约 1 秒（23 条） |
| 集成 | 进程内 FastAPI + 真实 SQLite：公司模板与工作交付、黑板程序最小循环、提示词组装、任务调度、对话、容器编排等用户可见行为 | `scripts/test.sh integration` | 改后端行为、接口、数据读写；单元层通过后跑 | 约 1 分钟（284 条标记用例） |
| 端到端（真实 Docker） | 真实容器、真实产品页面、删除重建、固定地址恢复、原地部署新版本 | `scripts/test.sh docker` | 改容器/启动/沙箱/模型网关，或发布前 | 约 60 秒（3 条，需要真实 Docker） |
| 回归（全量离线） | 所有离线测试一起跑一遍，确认改动没有影响别的模块 | `scripts/test.sh full` | 发布前、跨模块架构调整、数据结构/迁移改动、依赖大版本升级、心里没底时 | 约 60 秒（419 条） |

说明：

- 静态检查的具体工具和范围：
  - Python lint 用 ruff，配置在 `pyproject.toml`，先启用基础错误规则（语法、未定义名称、
    未使用导入/变量等），检查 `backend/`、`tests/`、`scripts/`。
  - Python 类型检查用 mypy，配置在 `pyproject.toml`。目前覆盖 `backend/api` 和
    `backend/models`；核心模块还有既有类型问题，按模块逐步纳入。
  - 前端 lint 用 ESLint + eslint-plugin-vue + typescript-eslint，配置在
    `frontend/eslint.config.js`；命令 `cd frontend && npm run lint`。
  - 前端类型检查用 vue-tsc，命令 `cd frontend && npm run typecheck`；
    `npm run build` 也会先跑类型检查。
  - 前端现有 23 处 `any` 以警告显示，不阻塞；后续逐步换成具体类型。
- “回归”不是另一个目录，而是“全量离线测试”这个运行方式。回归套件是发布前跑的全部测试，
  不是单独的一类测试文件。
- 集成层包含大部分测试（284 条标记用例），耗时接近全量。改一个小问题时不要跑整个集成层，
  先跑 `scripts/test.sh module <模块名>`；集成层用于后端行为面较广的改动。
  按模块跑通常几十秒：project 80 条，blackboard 29 条，execution 72 条，platform 147 条。
- 浏览器端到端测试目前没有。前端没有 JavaScript 测试框架，现有覆盖是 Python 侧对前端源码的
  契约检查；真实容器层覆盖了真实页面和固定地址。以后需要浏览器级验收时，再单独引入 Playwright。

## 3. 模块

模块标记用于“只跑和这次改动有关的测试”。模块内仍然按上面的层再分。

| 模块标记 | 覆盖功能 | 测试条数 |
|---|---|---|
| `module_project` | 公司模板与工作交付、公司创建与生命周期、产品服务与恢复、公司资源 | 80 |
| `module_blackboard` | 黑板条目、提示词片段、任务生命周期、可见范围与内部入口 | 29 |
| `module_execution` | 提示词组装、黑板程序最小循环、统一执行、工具按需装载、并行隔离、执行进度与重试、模型输出截断处理 | 72 |
| `module_container` | 容器生命周期、沙箱与真实 Docker 验收 | 44 |
| `module_chat` | 对话、文件传输与 WebSocket | 21 |
| `module_platform` | 配置、数据目录、REST 契约、模型配置与网关、模型可用性状态、参数兼容、测试床 | 147 |
| `module_ui` | 前端契约与活动日志界面 | 29 |

## 4. 改哪里跑哪里

| 改动位置 | 先跑 |
|---|---|
| `backend/core/blackboard*.py`、`prompt_fragments.py`、`prompt_assembler.py` | `scripts/test.sh module blackboard` |
| `backend/core/project_*.py`、`controller.py`、`company_templates.py`、项目相关路由 | `scripts/test.sh module project` |
| `backend/core/blackboard_program.py`、`llm_resource.py`、`model_budget.py`、`execution_progress.py`、`tools.py`、`tool_broker.py`、`program_tools.py`、`reply_format.py` | `scripts/test.sh module execution` |
| `backend/core/container_manager.py`、`sandbox_runtime.py`、`runtime_mode.py` | `scripts/test.sh module container` |
| `backend/core/file_transfer.py`、WebSocket 相关路由 | `scripts/test.sh module chat` |
| `backend/core/model_config.py`、`model_gateway.py`、`model_health.py`、`runtime_config.py`、`backend/llm/`、`db/`、REST/API 层 | `scripts/test.sh module platform` |
| `frontend/src/**` | `scripts/test.sh module ui` + `scripts/test.sh contract` + 前端构建 |
| 容器、启动、沙箱、模型网关 | 先跑 `module container`；发布前跑 `scripts/test.sh docker` |

不确定属于哪个模块时：先跑 `scripts/test.sh smoke`；仍然不确定，再跑 `scripts/test.sh full`。

## 5. 每个测试文件保护的用户行为

这一节回答“这条测试保护的是用户的哪种使用行为”。文件内的每条用例是该行为的一个具体场景；
失败报告会打印用例名和它保护的这句话。

| 文件 | 保护的用户行为 | 主要层 | 模块 |
|---|---|---|---|
| `tests/behavior/test_00_testbed.py` | 跑测试不会碰你的真实数据、不会调用真实模型花钱；应用能启动并完成建表 | 单元（1 条冒烟） | platform |
| `tests/behavior/test_activity_log_ui.py` | 你能在活动日志里看到用户、程序与模型在什么时候做了什么，日志只追加不覆盖；界面提供执行者筛选而非岗位/成员 | 集成 | ui |
| `tests/behavior/test_blackboard_core.py` | 黑板 8 个分区只追加、可追溯，历史版本保留，项目之间互相看不到 | 单元 | blackboard |
| `tests/behavior/test_blackboard_program.py` | 每次模型输出先落黑板再由程序决定下一步；提示词更新、心跳/恢复静默、预算上限、暂停/继续、重开公司、空回复重试与失败重试按规则工作 | 集成 | execution |
| `tests/behavior/test_blackboard_runtime_cutover.py` | 内部入口读取黑板与执行事实；暂停状态不调度任务；重启前中断的执行标记取消而不交付 | 集成 | blackboard |
| `tests/behavior/test_blackboard_task_lifecycle.py` | 黑板任务按 prompt_key 执行、最多并发 5 个、并发认领唯一、过期租约取消、失败显式重试、重启只交付一次 | 集成 | blackboard |
| `tests/behavior/test_blackboard_visibility.py` | project / delivery / platform 三档可见范围在列表、详情、工具、界面与实时推送中一致 | 集成 | blackboard |
| `tests/behavior/test_chat_file_transfer.py` | 你可以上传文件给公司，模型能读，公司能把成果文件回传给你，越界路径被拒 | 集成 | chat |
| `tests/behavior/test_company_template.py` | 新建 ASR 转写公司自动写入提示词片段、标准流程与转写脚本；用户工作请求和附件不会丢；公司交付后保持运行；容器公司改名同步项目库、清单与公司资料；协调步骤串行、心跳不并发且不进聊天；ASR 脚本能按 DashScope 协议生成转写稿与分段 JSON | 集成（1 条冒烟） | project |
| `tests/behavior/test_company_work_delivery.py` | 公司不会把用户第一个需求自动变成建站任务，而是按工作交付成果文件；用户能收到带附件的交付消息 | 集成 | project |
| `tests/behavior/test_config.py` | 端口、数据目录、启动和退出按配置工作，配置错误会明确失败，不再播种智能体数据 | 单元（少量集成） | platform |
| `tests/behavior/test_container_lifecycle.py` | 每个项目的容器只挂自己的数据，停止/重建不丢项目文件，容器环境与私有运行时配置不含密钥 | 单元 | container |
| `tests/behavior/test_data_storage.py` | 数据保存在你配置的目录，初始表结构为当前结构（无旧智能体表），退出不丢已保存内容 | 集成 | platform |
| `tests/behavior/test_event_context_assembly.py` | 每次执行拿到自己的目标/任务上下文，不串任务、不漏平台私有事实；模型上下文不含内部地址；重启后对话可恢复；缺少任务时在调用模型前失败 | 集成 | execution |
| `tests/behavior/test_execution_progress.py` | 发消息后能看到从排队、思考、调用工具到整理回复的实时步骤；流式回复逐步出现且不露内部标记；失败时有可重试提示、失败原因与处理建议，重试不重复写用户消息，重试成功后刷新历史仍能看出该失败已解决；暂停/继续和运行中执行的状态能实时查到 | 集成 | execution |
| `tests/behavior/test_frontend.py` | 前端和后端的接口路径、请求字段、WebSocket 帧、8 分区黑板保持一致；文件先进入输入区，可写说明、移除后再发送；公司可在列表和工作区改名；发消息后能看到公司处理步骤、已用时、流式草稿、失败重试与完成提醒；前端不再出现 Leader/智能体/人才库/岗位概念；产品上线后工作区直接给出可打开的完整产品地址；模型不可用时页面有提示并能重新检测；公司资源表单切换标签不丢内容 | 契约 | ui |
| `tests/behavior/test_model_config.py` | 你在前端添加/修改的模型渠道与模型正确保存，中文渠道名不乱码，初始配置为空 | 单元/集成 | platform |
| `tests/behavior/test_model_gateway.py` | 模型网关按项目令牌鉴权，容器环境不暴露平台模型网关信息；网关按模型配置转发，预算由项目运行时统一记账 | 单元 | platform |
| `tests/behavior/test_model_health.py` | 模型额度用完、下架、密钥失效时页面能提示原因（含中文和各家中转站的真实措辞），恢复后自动消失；这类错误不再被白白重试；上游错误里的密钥样式会被遮盖、回显的用户对话不会进入状态；状态文件仅本人可读写、时间带时区；「重新检测」能刷新状态 | 单元（归类）/集成 | platform |
| `tests/behavior/test_on_demand_tools.py` | 协调与任务步骤按类型授权，模型只拿到本次执行需要的工具，越权/未装载调用被拒；能力申请支持中文叫法和别名，未知名返回 available；产品切片任务预装最小工具 | 集成/单元 | execution |
| `tests/behavior/test_parallel_execution_isolation.py` | 同类任务并行时系统提示词逐字节一致、任务上下文互不串扰、单个失败不影响其他任务、用户对话不被运行中的任务阻塞 | 集成 | execution |
| `tests/behavior/test_param_compat.py` | 换成不接受 temperature、max_tokens 等参数的模型后照常工作：网关自动去掉或改名重试并记住；33 条各家服务商的真实报错都被正确识别；密钥含非法字符、意外错误、上游回显密钥都不会泄露 | 单元（判断规则）/集成 | platform |
| `tests/behavior/test_product_service_url.py` | 项目产品有固定访问地址，启动/健康检查/恢复/停止按规则工作，暂停不停止产品 | 集成 | project |
| `tests/behavior/test_project_bootstrap.py` | 新建公司自动写入提示词并启动，回复四段文本与 company-meta 落库、重启后保留；关闭公司后发消息自动恢复运行；已移除的 Leader/人才/团队接口不可访问 | 集成（1 条冒烟） | project |
| `tests/behavior/test_project_lifecycle.py` | 公司的创建、改名（同步公司资料）、启动、停止、归档、恢复、删除按规则工作，数据不残留 | 集成 | project |
| `tests/behavior/test_project_resources.py` | 你在公司资源表单填写资源键值备注；值注入容器命令和产品环境变量，模型只读看到键和备注看不到值 | 集成/单元 | project |
| `tests/behavior/test_project_service.py` | 项目容器内服务能管对话/黑板/任务/工具，重建不丢项目；宿主读取状态不会复用闲置过久的连接；并发首次打开同一项目只建立一次事件订阅 | 集成 | project |
| `tests/behavior/test_project_store.py` | 每个项目的数据、日志、对话、文件独立保存，改名同步清单，项目之间隔离，只读打开不修改数据 | 集成 | project |
| `tests/behavior/test_prompt_assembly.py` | 提示词片段存黑板可排序/更新并保留历史；协调与任务步骤按规则组装稳定前缀与动态上下文；任务步骤不带会话历史；更新提示词后下一次调用生效 | 集成 | execution |
| `tests/behavior/test_prompt_update_finalization.py` | 多次更新提示词保留历史链；非法更新不改变生效版本；更新失败不影响本轮回复；任务步骤无权更新提示词 | 集成 | execution |
| `tests/behavior/test_recovery_matrix.py` | 容器重建后 working 公司自动恢复，其他状态不乱动，中断执行标记取消，历史与提示词保留 | 集成 | project |
| `tests/behavior/test_rest_api.py` | 浏览器/接口调用方拿到稳定的成功/错误结构，路由集合为当前接口，CORS 只放行本机/内网，静态资源兜底可用 | 集成（少量单元） | platform |
| `tests/behavior/test_runtime_api.py` | 运行时状态与内部查询接口形状正确；黑板工具读写按来源与可见范围工作；重启后历史与黑板保留并可继续对话 | 集成 | execution |
| `tests/behavior/test_sandbox_docker.py` | 没有 Docker 时明确降级/报错，有 Docker 时容器隔离和状态正确 | 集成 | container |
| `tests/behavior/test_tools.py` | 文件/命令工具在本地与沙箱可用，危险命令和越界路径被拦住，工具调用留下审计记录，黑板工具按来源写入 | 单元 + 集成 | execution |
| `tests/behavior/test_unified_execution.py` | 协调步骤与任务步骤共用执行记录；终态收尾幂等；停止取消在途不交付；非法工具参数不执行；预算到顶使任务失败并停止后续调用 | 集成 | execution |
| `tests/behavior/test_user_entry_cutover.py` | 用户入口走项目服务时，建公司/对话/查询/暂停/继续/停止/重开/删除正常；重试不存在的执行返回 404，已停止项目不会被重试重新拉起 | 集成 | project |
| `tests/behavior/test_websocket.py` | 页面连上后收到初始状态（run_state 与活跃执行）和后续消息，消息带的客户端标识会送达并在失败时回传，上一条还在处理时也能继续发消息，坏消息与非对象 JSON 不会断开连接 | 集成（1 条冒烟） | chat |
| `tests/unit/test_llm_client.py` | 推理模型思考内容占满输出额度被截断时明确报出截断原因而不是当空回复；流式正文增量、工具调用分片合并且默认不额外限制输出上限，调用方显式指定时照常带上 | 单元 | execution |
| `tests/unit/test_sandbox_restart.py` | 容器重启/重建时优先复用，失败会清理重建 | 单元 | container |
| `tests/integration/test_sandbox_tools.py` | 真实 Docker 里文件读写和危险命令拦截可用 | 端到端 | container |
| `tests/docker/test_docker_acceptance.py` | 真实 Docker 全链路：建公司、真实页面、删除重建、固定地址恢复、原地更新 | 端到端 | container |

## 6. 失败输出

- pytest 默认会打印失败的用例名、断言表达式、文件与行号。
- `tests/conftest.py` 额外在失败报告里追加：
  - `失败用例`：完整的测试编号；
  - `这条测试保护的行为`：该测试 docstring 的第一行；
  - `HTTP 响应`：失败现场里出现的 `httpx.Response` 的请求方法、地址、状态码、响应体和请求体。
- 写新测试时，接口断言尽量带上上下文，例如 `assert resp.status_code == 200, resp.text`；
  但不要为了输出好看而放宽断言。

## 7. 测试文件放在哪里

- 正式测试全部在 `tests/` 下，随仓库提交：
  - `tests/behavior/`：按功能组织的用户行为测试；
  - `tests/unit/`：纯内存单元测试；
  - `tests/integration/`：真实 SQLite / 进程内 ASGI；
  - `tests/docker/`：真实 Docker 端到端。
- 开发过程中临时写的验证脚本、一次性复现脚本，放本地临时目录，不要进仓库。
- `scripts/docker_acceptance_smoke.py` 是 `tests/docker/test_docker_acceptance.py` 正式调用的
  验收脚本，不是临时脚本，保留在 `scripts/`。
- 测试产物、日志放 `build/`；需要留存的测试日志也放 `build/`。

## 8. 新增与删除测试的规矩

- 新测试必须归入已有的层（单元/集成/契约/端到端/冒烟）和一个模块；
  文件放在对应目录，模块由 `tests/conftest.py` 的 `MODULE_BY_FILE` 统一登记。
- 新测试必须有 docstring，第一行用一句大白话说清楚它保护的是用户的哪种使用行为。
- 新测试失败时，必须能从结果里看出：哪条测试、失败原因、出错位置。
- 新增或修改代码后，ruff、mypy、前端 lint 和前端类型检查必须通过；
  不能用 `noqa` / `type: ignore` 掩盖，确需忽略时写清楚原因。
- 测试只写用户可观察的行为；不写函数签名、参数个数、内部调用顺序、类属性数量、
  “某段实现已删除”这类实现细节。
- 删除任何测试之前，先给用户看删除候选清单，每一项用大白话写清楚它检查的是什么；
  用户确认后才能删。不要为了让测试变绿而删用例、放宽断言或加 skip。
- 功能移除或替代时同步删掉失效测试，不保留失效用例。

## 9. 已知的实现细节耦合

前端没有 JS 测试框架，`test_frontend.py` 与 `test_activity_log_ui.py` 的部分用例静态读取前端源码
检查文案、组件名与帧处理分支；`test_tools.py` 的部分用例检查工具 schema 与沙箱调用的具体形状。
整理时保留用户行为部分，新增行为优先用进程内 ASGI 与真实 SQLite 驱动。

## 10. 参考

- pytest 官方文档的测试目录、标记（markers）和 `-m` 选择方式。
- FastAPI 官方测试文档的进程内 ASGI 客户端做法。
- Google Testing Blog 的 small / medium / large 测试规模划分。
- 主流 Python 开源项目常见的 `tests/unit`、`tests/integration`、`tests/e2e` 分层。
- Python lint/类型检查的行业常用组合是 ruff + mypy；前端 lint 常用 ESLint +
  eslint-plugin-vue + typescript-eslint。本项目已采用。
- 浏览器端到端测试的行业常用工具是 Playwright；本项目暂未引入。