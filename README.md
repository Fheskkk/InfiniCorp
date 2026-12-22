# InfiniCorp · 无限公司

InfiniCorp 是一个参考黑板架构的多智能体协作系统。新建一家公司并说明业务范围，公司 Leader 会从全局人才库
组建团队、创建岗位，通过黑板发布与认领任务；用户提交工作任务或文件（例如上传音频请公司转写），
公司在项目专属容器内组织团队完成、质检并交付成果文件或服务。

## 主要特性

- **公司业务模板**：新建公司时可以选择业务模板；内置「ASR 转写公司」模板会自动配置转写工程师、
  校对质检工程师、标准作业流程和转写脚本。用户上传音频后，公司按“转写 → 独立质检 → 交付文稿”
  流程工作；交付后公司保持运行，可继续提交下一项工作。
- **人才库与岗位**：智能体有独立身份、提示词、技能与记忆；岗位承载职责，任务归属岗位而不是某个实例。
- **Leader 自主推进**：Leader 按事件与空闲心跳推进公司工作，按需创建岗位、招聘、派活、质检与调整；
  技术选型由公司内部决定，只在业务取舍或缺少必要业务信息时向用户确认。心跳只在没有活动且没有执行中
  任务时触发，巡检结果写入活动日志，不进入用户对话。
- **六分区黑板**：任务、事实、产物、失败、认领、交付六类 append-only 记录，是协作的唯一事实来源。
- **项目容器自治**：每个项目一个容器，项目数据与内部日志随项目持久化；容器可以停止、删除并重建，
  固定访问地址与项目数据不变。
- **统一临时执行**：Leader 与成员共用同一套临时执行机制；每次执行按身份、职责、任务、公司资料与项目上下文
  独立组装提示词，执行结束即释放。
- **处理过程可见与失败重试**：发消息后立即显示用户消息与 Leader 的处理卡片，实时列出排队、思考、
  调用工具、整理回复等步骤、已用时和逐步出现的回复草稿；失败时在该消息下方合并显示已尝试次数、
  每次尝试的时间与原因、处理建议和“重试”按钮，重试复用原消息、不重复发送，重试成功后旧失败
  记录标为已成功；开启“完成提醒”后，页面在后台时处理结束会收到浏览器通知。
- **技能与知识沉淀**：执行中学会的技能与记忆按版本保存，下一次执行加载新版本；可把成员成长回流人才库。
- **按需工具**：模型只拿到本次执行需要的工具定义；越权调用与未装载调用都有明确错误。
- **模型网关**：前端「智能体模型配置」只驱动智能体自身思考；连接信息通过项目目录私有运行时配置读取，不进容器环境变量，也不传给容器内命令和产品进程。公司业务要调用的 LLM、ASR、搜索、SSH 等资源由用户在「公司资源」表单中填写，以环境变量注入容器。
- **模型不可用提示**：模型因额度用完、被下架、密钥失效而无法使用时，页面顶部（项目工作区里在聊天区上方）出现醒目提示，说明原因和处理办法，可「重新检测」；恢复后自动消失。额度用完、密钥无效这类不会自己恢复的错误不会被白白重试。
- **模型参数兼容**：模型拒绝 `temperature` 等可选参数时，网关自动去掉该参数重试并记住，换成这类模型不需要改任何配置。

## 架构

```
浏览器
  │  HTTP /api  ·  WebSocket /ws/{project_id}
  ▼
宿主主服务（FastAPI，默认 8800）
  ├── 人才库 / 岗位 / 项目编排
  ├── 项目入口 /products/{project_id}/
  └── 模型网关 0.0.0.0:8890（项目令牌鉴权）
        │
        ▼
项目容器（infinicorp/project）
  ├── 项目服务 8811：黑板任务、统一执行、成长收尾
  └── 产品服务 8000：项目产出的可访问站点
项目数据：DATA_ROOT/projects/{project_id}（挂载到容器 /infinicorp）
```

## 快速开始

### 环境要求

- Linux 宿主机（推荐）；Windows 请使用 WSL2，在其 Linux 发行版中按下面步骤操作。
- Python 3.11
- Node.js 20+（只用于构建前端）
- Docker Engine，用于运行项目容器（需要支持 `host-gateway`，建议 Docker 20.10+）；当前用户需能执行 `docker ps`
- 一个或多个 OpenAI 兼容的模型 API 端点（启动后在页面「智能体模型」中添加）

### 1. 配置

智能体自身思考使用的模型渠道在应用启动后通过页面「智能体模型配置」添加和修改，初始配置为空；未添加模型时页面会提示至少添加一个模型。配置默认保存在 `~/.infinicorp/config.json`，其中包含 API 密钥，不会进入仓库；可用 `INFINICORP_CONFIG_PATH` 指定其他路径。公司业务要调用的外部模型或 API 不在平台模型配置里，而是在项目工作区的「公司资源」中填写。

服务参数可选地写在 `.env` 中（`.env` 已被忽略，不会入库）：

```bash
cp .env.example .env
```

### 2. 准备 Python 环境并安装后端依赖

```bash
conda create -n infinicorp python=3.11 -y
conda activate infinicorp
python -m pip install -r requirements.txt
```

### 3. 构建前端

```bash
cd frontend
npm ci
npm run build
cd ..
```

后端启动时托管 `frontend/dist`；构建或删除该目录后需要重启后端。

### 4. 构建项目容器镜像

```bash
docker build -t infinicorp/project:latest -f docker/project/Dockerfile .
```

### 5. 启动

开两个终端，都进入项目目录并激活同一个 Python 环境：

```bash
# 终端 1：模型网关（项目容器经 host.docker.internal:8890 访问）
python -m backend.model_gateway_main

# 终端 2：主服务
python -m backend.main
```

打开 http://localhost:8800 。首次使用请进入页面「智能体模型」，添加至少一个模型渠道和模型后再新建公司。

部署注意：

- 代码会给每个项目容器注入 `host.docker.internal → host-gateway`；Linux Docker 需支持该映射（20.10+）。
- 如启用了防火墙，需要允许项目容器访问宿主的 8890（模型网关）和 8800（宿主受控接口）端口；否则项目容器无法调用模型或宿主接口。
- 数据默认写入 `~/infinicorp_data`；如需放到其他位置，在启动前设置 `INFINICORP_DATA_ROOT`（建议使用绝对路径，启动后修改无效），并确保运行用户可写。
- 当前用户若不能执行 `docker ps`，将其加入 docker 组后重新登录（常见做法：`sudo usermod -aG docker "$USER"`）。
- 长期运行建议用 systemd 等进程管理器分别托管网关和主服务，并保证两者同时启动、同时停止；如果两个进程的 `HOME` 不同，请为它们设置相同的 `INFINICORP_CONFIG_PATH`。

没有 Docker 的开发机可以走本地模式（无隔离，仅用于开发）：

```bash
INFINICORP_DISABLE_DOCKER=1 INFINICORP_PROJECT_SERVICE_INPROCESS=1 python -m backend.main
```

## 使用流程

1. 在「智能体模型」页添加智能体自身使用的模型渠道，并至少添加一个模型。
2. 在「公司」页新建公司，选择公司类型（例如「ASR 转写公司」，或自定义公司）并填写业务说明。
3. 公司需要调用外部 LLM、ASR、搜索、其他 API 或 SSH 时，在公司工作区右侧「公司资源」表单中填写键、值、备注。保存后键值会注入容器内命令和产品进程；智能体只读看到键和备注，不看到值。
4. 在公司对话中上传音频等文件或说明工作需求。Leader 按公司流程组织岗位执行、独立质检，
   并通过对话附件把最终成果文件（如转写稿）交付给你；公司交付后保持运行，可以继续提交下一项工作。
5. 若公司业务本身需要发布网站或服务，Leader 也可以使用产品服务；产品上线后工作区顶部会直接显示
   可打开的完整产品地址（固定路径为 `/products/{project_id}/`），容器内智能体不知道平台对外地址。
6. 停止并重建容器后，公司数据、岗位与工作记录保持不变，可以继续提交工作。

## 配置

模型渠道与模型在页面「智能体模型」中管理，默认保存在 `~/.infinicorp/config.json`。服务参数从环境变量读取，模板见 [.env.example](.env.example)。常用键：

| 变量 | 说明 |
|---|---|
| `INFINICORP_CONFIG_PATH` | 模型渠道配置文件路径，默认 `~/.infinicorp/config.json`（含 API 密钥） |
| `HOST` / `PORT` | 主服务监听地址与端口，默认 `0.0.0.0:8800` |
| `INFINICORP_DATA_ROOT` | 数据根目录，默认 `~/infinicorp_data`；进程启动后修改无效 |
| `INFINICORP_DISABLE_DOCKER` | 设为 `1` 强制本地模式（无容器隔离） |
| `INFINICORP_PROJECT_IMAGE` | 项目容器镜像，默认 `infinicorp/project:latest` |
| `INFINICORP_DAILY_CALL_LIMIT` | 每公司每日模型调用上限，默认 10000 |

## 测试

默认只跑和改动相关的测试；全量测试只在发布前或大改动之后跑。分层、模块和耗时见
[docs/testing.md](docs/testing.md)。

```bash
# 每次改动后先跑冒烟（约 3 秒）
scripts/test.sh smoke

# 只跑某个模块（project/team/blackboard/execution/container/chat/knowledge/platform/ui）
scripts/test.sh module blackboard

# 单元层 / 集成层 / 前后端契约层
scripts/test.sh unit
scripts/test.sh integration
scripts/test.sh contract

# 全量离线回归：发布前或大改动之后
scripts/test.sh full

# 真实 Docker 端到端：容器/启动/沙箱改动或发布前
scripts/test.sh docker

# 后端编译 + Python lint/类型检查 + 前端 lint/类型检查/构建
scripts/test.sh static
```

`scripts/ci.sh all` 是容器化 CI 入口，运行 `prep → lint → pytest → frontend → package`；
操作细节见 [docs/operations.md](docs/operations.md)。

## 目录结构

```
backend/    FastAPI 后端、项目服务、黑板、执行引擎、模型网关
frontend/   Vue 3 + TypeScript + Vite
docker/     项目容器镜像、CI 镜像
docs/       架构与运行手册
scripts/    CI 与验收脚本
tests/      behavior / unit / integration / docker
```

## 文档

- [docs/architecture.md](docs/architecture.md) —— 系统架构
- [docs/operations.md](docs/operations.md) —— 运行、CI、部署与排错手册

## 安全说明

**接口与 WebSocket 目前没有鉴权**：任何能连上服务端口的进程都可以读写项目数据、向 WebSocket
注入消息并触发模型调用。CORS 只放行回环与 RFC1918 私网来源，但它只是浏览器侧限制，不是访问控制。

模型配置接口也没有鉴权：能访问服务页面的人都可以修改渠道地址和密钥配置。请只在可信本机或可信网络中使用。

模型渠道配置文件 `~/.infinicorp/config.json` 包含 API 密钥，默认权限为 0600，请勿提交或分享该文件。
公司资源的值按你的填写原样保存在项目库中，并注入容器内命令与产品进程；智能体上下文只显示键和备注，但不把值写进提示词。不要填写你不希望项目容器接触的凭据。

本项目定位为可信网络内的单人开发工具，**不要直接暴露到公网**。需要公网部署时，必须先增加鉴权。

## 许可证

[MIT](LICENSE)