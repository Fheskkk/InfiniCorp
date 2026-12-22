# 测试分层与运行手册

> 目标：测试是这个项目唯一的质量关口。改一个小问题时只跑相关测试，几分钟内完成；
> 全量测试只在准备发布或做了影响全局的大改动之后跑。
> 文档与代码冲突时以代码为准，并回头修本文档。

## 1. 当前测试规模

- 共收集 606 条测试：603 条离线测试 + 3 条真实 Docker 测试。
- 全量离线测试 603 条：约 2 分钟（随机器负载波动）。
- 分层和模块只影响“跑哪些测试”，不改变任何一条测试的检查内容。

## 2. 分层

| 层 | 保护什么 | 命令 | 什么时候跑 | 当前耗时 |
|---|---|---|---|---|
| 静态检查 | 后端编译、Python lint、Python 类型检查、前端 lint、前端类型检查与构建 | `scripts/test.sh static` | 改后端入口/配置、改前端、发布前 | 首次约 60 秒（含一次性构建 CI 镜像/安装前端依赖），之后约 14 秒 |
| 冒烟 | 应用能启动、默认人才库就绪、能建公司并按 ASR 模板配好岗位与流程、能和 Leader 对话、WebSocket 能连上、健康检查正常 | `scripts/test.sh smoke` | 每次改动后先跑；不确定该跑哪层时也先跑它 | 约 3 秒（6 条） |
| 单元 | 纯内存逻辑：黑板条目、上下文组装、配置开关、模型配置与调用输出处理、容器生命周期判断等 | `scripts/test.sh unit` | 改纯逻辑、改局部函数、改配置默认值 | 约 17 秒（151 条） |
| 契约 | 前端源码和后端接口/协议对得上：API 路径、请求字段、WebSocket 帧、黑板分区、公司模板创建参数 | `scripts/test.sh contract` | 改前端请求、WebSocket、后端路由或接口字段 | 约 1 秒（20 条） |
| 集成 | 进程内 FastAPI + 真实 SQLite：公司模板与工作交付、团队、黑板、执行、对话、容器编排等用户可见行为 | `scripts/test.sh integration` | 改后端行为、接口、数据读写；单元层通过后跑 | 约 2 分钟（437 条） |
| 端到端（真实 Docker） | 真实容器、真实产品页面、删除重建、固定地址恢复、原地部署新版本 | `scripts/test.sh docker` | 改容器/启动/沙箱/模型网关，或发布前 | 约 58 秒（3 条，需要真实 Docker） |
| 回归（全量离线） | 所有离线测试一起跑一遍，确认改动没有影响别的模块 | `scripts/test.sh full` | 发布前、跨模块架构调整、数据结构/迁移改动、依赖大版本升级、心里没底时 | 约 2 分钟（603 条） |

说明：

- 静态检查的具体工具和范围：
  - Python lint 用 ruff，配置在 `pyproject.toml`，先启用基础错误规则（语法、未定义名称、
    未使用导入/变量等），检查 `backend/`、`tests/`、`scripts/`。
  - Python 类型检查用 mypy，配置在 `pyproject.toml`。目前覆盖 `backend/api` 和
    `backend/models`；核心模块还有约 150 处既有类型问题，按模块逐步纳入。
  - 前端 lint 用 ESLint + eslint-plugin-vue + typescript-eslint，配置在
    `frontend/eslint.config.js`；命令 `cd frontend && npm run lint`。
  - 前端类型检查用 vue-tsc，命令 `cd frontend && npm run typecheck`；
    `npm run build` 也会先跑类型检查。
  - 前端现有 37 处 `any` 以警告显示，不阻塞；后续逐步换成具体类型。
- “回归”不是另一个目录，而是“全量离线测试”这个运行方式。行业里通常也这样做：
  回归套件是发布前跑的全部测试，不是单独的一类测试文件。
- 集成层现在包含大部分测试（437 条），耗时接近全量。所以改一个小问题时不要跑整个集成层，
  先跑 `scripts/test.sh module <模块名>`；集成层用于后端行为面较广的改动。
  按模块跑通常几十秒：例如 team 模块 74 条约 23 秒，execution 模块 139 条约 45 秒，project 模块 97 条约 25 秒。
- 浏览器端到端测试目前没有。前端没有 JavaScript 测试框架，现有覆盖是 Python 侧对前端源码的
  契约检查；真实容器层覆盖了真实页面和固定地址。以后需要浏览器级验收时，再单独引入 Playwright。
- 代码规范检查已经引入：Python 用 ruff，前端用 ESLint；Python 类型检查用 mypy，
  前端类型检查用 vue-tsc。具体范围和命令见上面的“静态检查”说明。

## 3. 模块

模块标记用于“只跑和这次改动有关的测试”。模块内仍然按上面的层再分。

| 模块标记 | 覆盖功能 | 测试条数 |
|---|---|---|
| `module_project` | 公司模板与工作交付、项目生命周期、Leader 启动、产品交付与恢复、项目资源 | 97 |
| `module_team` | 人才库、岗位、招聘、创造者与人才回流 | 74 |
| `module_blackboard` | 黑板条目、任务生命周期、可见范围与运行时入口 | 29 |
| `module_execution` | Agent 执行、上下文、工具、并行隔离、Leader 自主循环、执行进度与重试、模型输出截断处理、成长收尾 | 139 |
| `module_container` | 容器生命周期、沙箱与真实 Docker 验收 | 44 |
| `module_chat` | 对话、文件传输与 WebSocket | 24 |
| `module_knowledge` | 知识与记忆的保存、同步与作用域 | 10 |
| `module_platform` | 配置、数据目录、REST 契约、模型配置与网关、模型不可用状态、参数兼容、测试床 | 163 |
| `module_ui` | 前端契约与活动日志界面 | 26 |

## 4. 改哪里跑哪里

| 改动位置 | 先跑 |
|---|---|
| `backend/core/blackboard*.py`、`blackboard_tasks.py` | `scripts/test.sh module blackboard` |
| `backend/core/project_*.py`、`controller.py`、项目相关路由 | `scripts/test.sh module project` |
| `backend/core/position_manager.py`、`talent_pool.py`、`creator.py`、团队相关路由 | `scripts/test.sh module team` |
| `backend/core/execution_engine.py`、`execution_progress.py`、`agent_runtime.py`、`leader_runtime.py`、`leader_budget.py`、`tools.py`、`tool_broker.py`、`context_builder.py` | `scripts/test.sh module execution` |
| `backend/core/container_manager.py`、`sandbox_runtime.py`、`runtime_mode.py` | `scripts/test.sh module container` |
| `backend/core/file_transfer.py`、WebSocket 相关路由 | `scripts/test.sh module chat` |
| `backend/core/knowledge_*.py`、`skill_versions.py`、`prompt_versions.py` | `scripts/test.sh module knowledge` |
| `backend/core/model_config.py`、`model_gateway.py`、`model_health.py`、`runtime_config.py`、`backend/llm/`、`config`、`db/`、REST/API 层 | `scripts/test.sh module platform` |
| `frontend/src/**` | `scripts/test.sh module ui` + `scripts/test.sh contract` + 前端构建 |
| 容器、启动、沙箱、模型网关 | 先跑 `module container`；发布前跑 `scripts/test.sh docker` |

不确定属于哪个模块时：先跑 `scripts/test.sh smoke`；仍然不确定，再跑 `scripts/test.sh full`。

## 5. 每个测试文件保护的用户行为

这一节回答“这条测试保护的是用户的哪种使用行为”。文件内的每条用例是该行为的一个具体场景；
失败报告会打印用例名和它保护的这句话。

| 文件 | 保护的用户行为 | 主要层 | 模块 |
|---|---|---|---|
| `tests/behavior/test_00_testbed.py` | 跑测试不会碰你的真实数据、不会调用真实模型花钱；应用能启动并准备好默认人才库 | 单元（1 条冒烟） | platform |
| `tests/behavior/test_activity_log_ui.py` | 你能在活动日志里看到谁在什么时候做了什么，日志只追加不覆盖 | 集成 | ui |
| `tests/behavior/test_agent_runtime.py` | 成员身份稳定；成员写黑板、聊天历史、成员信息接口按约定工作 | 集成（少量单元） | execution |
| `tests/behavior/test_blackboard_core.py` | 黑板条目只追加、可追溯，历史版本保留，项目之间互相看不到 | 单元 | blackboard |
| `tests/behavior/test_blackboard_runtime_cutover.py` | 黑板运行时入口、容器默认模式与中断恢复行为符合当前架构 | 集成 | blackboard |
| `tests/behavior/test_blackboard_task_lifecycle.py` | 岗位任务发布、认领、交付、失败重试按规则进行 | 集成 | blackboard |
| `tests/behavior/test_blackboard_visibility.py` | 不同角色只能看到自己该看的黑板内容 | 集成 | blackboard |
| `tests/behavior/test_chat_file_transfer.py` | 你可以上传文件给项目，Agent 能读，Leader 能回传文件给你 | 集成 | chat |
| `tests/behavior/test_config.py` | 端口、数据目录、启动和退出按配置工作，配置错误会明确失败 | 单元（少量集成） | platform |
| `tests/behavior/test_container_lifecycle.py` | 每个项目的容器只挂自己的数据，停止/重建不丢项目文件 | 单元 | container |
| `tests/behavior/test_container_team_reflux.py` | 容器项目里能查岗位、招聘/解雇/替换成员，人才回流可用 | 集成 | team |
| `tests/behavior/test_creator_agent.py` | 创造者智能体唯一、不能被招聘/删除/私聊；创建的智能体正常进入人才库 | 集成 | team |
| `tests/behavior/test_data_storage.py` | 数据保存在你配置的目录，初始表结构完整，退出不丢已保存内容 | 集成 | platform |
| `tests/behavior/test_dynamic_positions_recruiting.py` | Leader 能动态建岗位、招聘、解雇、替换，成员上限和日志正确 | 集成 | team |
| `tests/behavior/test_event_context_assembly.py` | 每次 Agent 执行拿到自己的目标/任务/技能上下文，不串任务、不漏隐私；容器内智能体看不到平台对外地址 | 集成 | execution |
| `tests/behavior/test_execution_growth_finalization.py` | 执行结束后记忆/技能/提示词按项目保存，下一次执行才生效 | 集成 | execution |
| `tests/behavior/test_company_work_delivery.py` | 公司不会把用户第一个需求自动变成建站任务，而是按工作交付成果文件；用户能收到带附件的交付消息 | 集成 | project |
| `tests/behavior/test_company_template.py` | 新建 ASR 转写公司自动配齐岗位成员、标准流程与转写脚本；用户工作请求和附件不会丢；公司交付后保持运行；Leader 串行执行、心跳不并发且不进入聊天；ASR 脚本能按 DashScope 协议生成转写稿与分段 JSON | 集成（1 条冒烟） | project |
| `tests/behavior/test_frontend.py` | 前端和后端的接口路径、请求字段、WebSocket 帧、黑板分区保持一致；发消息后能看到 Leader 的处理步骤、已用时、流式草稿、失败重试与完成提醒；同一消息的多次失败与重试合并展示在消息下方，含尝试次数、每次尝试、原因与处理建议，重试成功后刷新仍显示已成功；产品上线后工作区直接给出可打开的完整产品地址；模型不可用时页面有提示（工作区里也看得到、不挤掉聊天输入框）并能重新检测；弹窗遮罩统一用“按下和松开都在遮罩上才关闭”；公司资源表单切换标签不丢内容 | 契约 | ui |
| `tests/behavior/test_knowledge_growth.py` | 学到的技能和记忆按项目隔离保存，复制成员时带上成长 | 集成 | knowledge |
| `tests/behavior/test_leader_autonomy_loop.py` | Leader 会自动推进、暂停/继续/停止、预算到顶/跨日恢复、完成项目 | 集成 | execution |
| `tests/behavior/test_leader_bootstrap.py` | 新建公司会自动生成 Leader 并启动，Leader 能对话、重启后身份不变 | 集成（2 条冒烟） | project |
| `tests/behavior/test_model_config.py` | 你在前端添加/修改的模型渠道与模型正确保存，中文渠道名不乱码，初始配置为空 | 单元/集成 | platform |
| `tests/behavior/test_model_gateway.py` | 模型网关令牌与宿主桥令牌分开，容器环境不暴露平台模型网关信息；网关按模型配置转发，预算到顶会拦截 | 单元 | platform |
| `tests/behavior/test_model_health.py` | 模型额度用完、下架、密钥失效时页面能提示原因（含中文和各家中转站的真实措辞），恢复后自动消失；这类错误不再被白白重试；换成不支持工具调用等无法兼容的模型会立刻提示；上游错误里的密钥样式会被遮盖、回显的用户对话不会进入状态；状态文件仅本人可读写、时间带时区；「重新检测」能刷新状态 | 单元（归类）/集成 | platform |
| `tests/behavior/test_param_compat.py` | 换成不接受 temperature、max_tokens 等参数的模型后智能体照常工作：网关自动去掉或改名重试并记住（多处调整一起记住、24 小时后重新学、被上游拒绝的改名会忘掉），宿主直连和「重新检测」同样处理；33 条各家服务商的真实报错都被正确识别，上下文超长、取值范围错误、回显的请求内容等不会被误处理；密钥含非法字符、意外错误、上游回显密钥都不会泄露或让调用方卡住 | 单元（判断规则）/集成 | platform |
| `tests/behavior/test_on_demand_tools.py` | Agent 只能拿到本次执行需要的工具，越权/未装载调用被拒；能力申请支持中文叫法和逗号分隔，部分名称无效时其余照常加载、同一句里的说明能补上查看类能力；只写一句话需求时只加载查看类能力并告知需要改动类能力时写准确名称；写准确的申请不会被一句说明扩大；没授权的能力无论怎么说都不会被加载或露出 | 集成/单元 | execution |
| `tests/behavior/test_parallel_execution_isolation.py` | 同一成员最多并行 5 个任务，任务之间上下文/输出不串 | 集成 | execution |
| `tests/behavior/test_product_service_url.py` | 项目产品有固定访问地址，启动/健康检查/恢复/停止按规则工作 | 集成 | project |
| `tests/behavior/test_project_lifecycle.py` | 项目的创建、启动、停止、归档、恢复、删除按规则工作，数据不残留 | 集成 | project |
| `tests/behavior/test_leader_progress.py` | 发消息后能看到从排队、思考、调用工具到整理回复的实时步骤；流式回复逐步出现且不露内部标记；失败时有可重试提示、失败原因与处理建议，重试不重复写用户消息，重试成功后刷新历史仍能看出该失败已解决；模型思考过长被截断时给出明确说明；暂停/继续和运行中执行的状态能实时查到 | 集成 | execution |
| `tests/behavior/test_project_service.py` | 项目容器内服务能管 Leader/成员/对话/黑板/工具，重建不丢项目；宿主读取状态不会复用闲置过久的连接；并发首次打开同一项目只建立一次事件订阅 | 集成 | project |
| `tests/behavior/test_project_resources.py` | 你在项目表单填写资源键值备注；值注入容器命令和产品环境变量，智能体只读看到键和备注看不到值 | 集成/单元 | project |
| `tests/behavior/test_project_store.py` | 每个项目的数据、日志、对话、文件独立保存，项目之间隔离 | 集成 | project |
| `tests/behavior/test_recovery_matrix.py` | 容器重建后 working 项目自动恢复，其他状态不乱动 | 集成 | project |
| `tests/behavior/test_rest_api.py` | 浏览器/接口调用方拿到稳定的成功/错误结构，CORS 只放行本机/内网 | 集成（少量单元，1 条冒烟） | platform |
| `tests/behavior/test_sandbox_docker.py` | 没有 Docker 时明确降级/报错，有 Docker 时容器隔离和状态正确 | 集成 | container |
| `tests/behavior/test_talent_reflux.py` | 你可以把项目成员的成长复制回人才库，原成员继续工作 | 集成 | team |
| `tests/behavior/test_talent_team.py` | 人才库、智能体身份、岗位框架和组队规则按约定工作 | 集成 | team |
| `tests/behavior/test_tools.py` | Agent 的文件/命令工具可用，危险命令和越界路径被拦住 | 单元 + 集成 | execution |
| `tests/behavior/test_unified_agent_execution.py` | Leader 和成员共用执行机制，重启/停止/预算到顶时执行状态正确 | 集成 | execution |
| `tests/behavior/test_user_entry_cutover.py` | 用户入口切到项目服务后，建项目/对话/查询/暂停/删除仍然正常；重试不存在的执行给出 404，已停止项目不会被重试重新拉起 | 集成 | project |
| `tests/behavior/test_websocket.py` | 页面连上后能收到初始状态（含 Leader 状态与活跃执行）和后续消息，消息带的客户端标识会送达并在失败时回传，Leader 还在处理上一条时也能继续发消息，坏消息不会断开连接 | 集成（1 条冒烟） | chat |
| `tests/unit/test_context_builder.py` | 每次执行组装给模型的上下文稳定、任务之间不串 | 单元 | execution |
| `tests/unit/test_llm_client.py` | 推理模型思考内容占满输出额度被截断时，明确报出截断原因而不是当空回复；流式正文增量、工具调用分片合并且默认不额外限制输出上限，调用方显式指定时照常带上 | 单元 | execution |
| `tests/unit/test_growth_clone.py` | 复制出的成员可以继续复制，三代身份互不相同 | 单元 | team |
| `tests/unit/test_positions.py` | Leader 岗位不能被改名/删除/改派 | 单元 | team |
| `tests/unit/test_sandbox_restart.py` | 容器重启/重建时优先复用，失败会清理重建 | 单元 | container |
| `tests/unit/test_talent_pool.py` | 人才档案更新只改允许的字段，创建时间不被覆盖 | 单元 | team |
| `tests/integration/test_knowledge_sync.py` | 查询某个成员的技能/记忆时返回正确的列表形状 | 集成 | knowledge |
| `tests/integration/test_sandbox_tools.py` | 真实 Docker 里文件读写和危险命令拦截可用 | 端到端 | container |
| `tests/docker/test_docker_acceptance.py` | 真实 Docker 全链路：建项目、真实页面、删除重建、固定地址恢复、原地更新 | 端到端 | container |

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

以下测试能说清保护的用户行为，但断言里混了实现细节；后续整理时保留用户行为部分，删掉内部检查。

| 测试 | 用户行为部分 | 混入的内部检查 |
|---|---|---|
| `test_agent_runtime.py::test_bb_write_is_the_only_member_entry_and_source_is_the_id_card` | 成员写黑板只能走 `bb_write`，写入人就是身份证号 | 断言内部方法不存在（`hasattr ... is False`） |
| `test_blackboard_core.py::test_no_cache_read_hits_db_every_time` | 第二个黑板实例马上能看到新条目 | 断言内部缓存字段不存在（`hasattr`） |
| `test_project_lifecycle.py::test_blackboard_endpoint_has_no_sections_key` | 黑板接口返回的键形状 | 检查控制器源码里没有 `sections` / `overview`（`inspect.getsource`） |
| `test_project_lifecycle.py::test_archive_writes_twice_but_evicts_nothing` | 归档不摘运行时、不删数据 | 断言数据库正好写两次（写库轨迹） |
| `test_project_lifecycle.py::test_restore_only_returns_active_never_lifts_started` | 恢复只改状态，不自动启动 | 断言数据库写轨迹 |
| `test_tools.py::test_sibling_directory_prefix_outside_root_is_rejected` | 路径前缀不能越界 | 检查源码里没有字符串前缀守卫函数（`inspect.getsource` / `hasattr`） |
| `test_tools.py::test_file_delete_also_passes_through_the_sandbox_command_list` | 删除文件也要过危险命令检查 | 断言容器命令的精确列表（内部调用形状） |

## 10. 参考

- pytest 官方文档的测试目录、标记（markers）和 `-m` 选择方式。
- FastAPI 官方测试文档的进程内 ASGI 客户端做法。
- Google Testing Blog 的 small / medium / large 测试规模划分。
- 主流 Python 开源项目常见的 `tests/unit`、`tests/integration`、`tests/e2e` 分层。
- Python lint/类型检查的行业常用组合是 ruff + mypy；前端 lint 常用 ESLint +
  eslint-plugin-vue + typescript-eslint。本项目已采用。
- 浏览器端到端测试的行业常用工具是 Playwright；本项目暂未引入。