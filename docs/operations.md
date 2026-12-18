# 运行手册

> 系统结构在 [architecture.md](architecture.md)。冲突时以代码为准。

## 1. 本地开发

```bash
# 后端：8800，同时提供 API 与 frontend/dist
python -m backend.main

# 前端热更新：5174，/api 与 /ws 代理到 8800
cd frontend && npm run dev

# 只跑离线测试：不连 Docker，也不调真实模型
python -m pytest -q
```

平台模型渠道与模型在页面「智能体模型配置」中管理，只用于驱动容器内智能体自身的思考；
默认保存在 `~/.infinicorp/config.json`（可用 `INFINICORP_CONFIG_PATH` 覆盖）；配置文件含 API 密钥，
权限为 0600。项目产出的产品要调用的 LLM、ASR、搜索、SSH 等资源，由用户在项目工作区的「项目资源」
表单中填写，不要填在平台模型配置里。
`.env` 用于服务参数（模板 `.env.example`，文件本身已 gitignore）。
测试不会读取 `.env`：`tests/conftest.py` 会覆盖成假值，并使用临时模型配置路径。

没有 Docker 的开发机使用本地模式：

```bash
INFINICORP_DISABLE_DOCKER=1 INFINICORP_PROJECT_SERVICE_INPROCESS=1 python -m backend.main
```

本地模式下工具直接在宿主执行，没有隔离，只用于开发。

## 2. 项目容器模式

正式模式需要 Docker 与项目镜像：

```bash
docker build -t infinicorp/project:latest -f docker/project/Dockerfile .
```

启动两个进程：

```bash
# 模型网关：项目容器经 host.docker.internal:8890 访问
python -m backend.model_gateway_main

# 主服务
python -m backend.main
```

项目容器的约定：

| 事项 | 值 |
|---|---|
| 容器名 | `infinicorp-project-{project_id}` |
| 项目服务端口 | 容器内 8811，映射到宿主随机端口 |
| 产品服务端口 | 容器内 8000，映射到宿主随机端口 |
| 项目数据 | `DATA_ROOT/projects/{project_id}` 挂载到 `/infinicorp` |
| 模型网关 | `host.docker.internal:8890`，模型网关令牌鉴权（与宿主桥令牌分开） |
| 运行时配置 | 项目目录 `.infinicorp-runtime.json`（0600），只由项目服务进程读取，不进入容器环境变量 |
| 模型配置 | 宿主 `~/.infinicorp/config.json`（默认初始为空，前端「智能体模型配置」管理） |
| 项目资源 | 项目库 `project_resources` 表；键值注入容器命令与产品进程环境变量 |

容器停止、删除并重建后，项目服务按持久状态恢复；产品固定地址 `/products/{project_id}/`
不随容器重建改变。产品上线后，平台前端会在项目工作区顶部直接展示完整可打开地址；容器内智能体
不知道平台对外地址，也不需要向用户转告产品地址。

## 3. 数据目录

`DATA_ROOT` 默认 `~/infinicorp_data`，可用 `INFINICORP_DATA_ROOT` 覆盖。
该值在模块导入时求值一次，进程启动后再改环境变量无效。

```
DATA_ROOT/
├── projects.db                 全局库
├── projects/{project_id}/      项目目录（project.db、工作区、产品文件、私有运行时配置）
├── global_knowledge/           全局知识基线
├── model_gateway_secret        项目令牌派生密钥
└── model_health.json           最近一次模型调用结果（页面顶部提示用，可随时删除）
```

模型渠道与密钥保存在独立的用户目录 `~/.infinicorp/config.json`（默认由前端「智能体模型」管理，
可用 `INFINICORP_CONFIG_PATH` 覆盖），不在 `DATA_ROOT` 内。

## 4. 测试

改小问题只跑相关模块；全量测试只在发布前或大改动之后跑。完整分层、模块归属和耗时见
[testing.md](testing.md)。

| 层 | 命令 | 说明 |
|---|---|---|
| 静态检查 | `scripts/test.sh static` | 后端编译 + Python lint/类型检查 + 前端 lint/类型检查/构建；首次约 60 秒，之后约 14 秒 |
| 冒烟 | `scripts/test.sh smoke` | 应用启动、建项目、对话、首版页面、WebSocket、健康检查；约 3 秒 |
| 单元 | `scripts/test.sh unit` | 纯内存；约 17 秒 |
| 集成 | `scripts/test.sh integration` | 进程内 ASGI / 真实 SQLite；约 1 分 40 秒 |
| 契约 | `scripts/test.sh contract` | 前端源码与后端接口/协议对齐；约 1 秒 |
| 端到端 | `scripts/test.sh docker` | 真实 Docker；约 58 秒，需要本机 daemon |
| 全量回归 | `scripts/test.sh full` | 全量离线测试；约 1.5 到 2 分钟 |

按模块跑：`scripts/test.sh module <project|team|blackboard|execution|container|chat|knowledge|platform|ui>`。
默认 `pytest.ini` 排除 docker 层；真实 Docker 层用 `INFINICORP_TEST_DOCKER=1` 保留 daemon。

## 5. 容器化 CI

```bash
scripts/ci.sh all        # prep → lint → pytest → frontend → package
scripts/ci.sh serve      # 预览构建产物，默认 127.0.0.1:8899
scripts/ci.sh stop
```

CI 全程在容器内执行，宿主只需要 Docker 与 bash。默认基座镜像为
`infinicorp/sandbox:latest`，可用 `CI_BASE_IMAGE` 指定本机已有的镜像。
产物落在 `build/ci/<run-id>/`。

GitHub Actions 配置在 `.github/workflows/ci.yml`，使用 setup-python / setup-node
运行 ruff、mypy、pytest、前端 lint、前端类型检查与构建，不接触真实密钥。

## 6. 排错

- **项目无法启动**：正式模式要求 Docker 可用且项目镜像存在。Docker 不可用时服务明确失败，
  不会静默回退到宿主运行时。
- **项目容器访问不到模型网关**：确认网关监听 `0.0.0.0:8890`，且宿主防火墙允许容器访问。
- **页面顶部出现“模型不可用”提示**：按提示处理（充值、换模型或更新密钥），再点「重新检测」；也可以
  直接保存「智能体模型」配置，保存后会自动检测一次。Leader 在下一次心跳（默认 10 分钟）或收到
  消息时继续工作。模型调用失败不会自动重来：失败的心跳和消息不会补发，失败的任务需要 Leader
  重新派发。提示是网关记录的，网关进程没有重启到新版本时不会出现；没有 Docker 的本地开发模式
  下智能体直连上游、不经过网关，也就没有这条提示。
- **换了模型后日志出现“[模型参数兼容] … 不接受 temperature”**：这是正常的自动处理。模型拒绝
  平台带的可选参数时，网关会去掉该参数重试并记住（保存 24 小时），学会之前每个请求最多多发 4 次
  上游请求，学会之后直接按记住的做法发送；网关重启后会重新学一次。横幅仍提示“模型不接受当前的
  调用参数”，说明被拒的是无法去掉的参数（例如工具调用），需要换模型。
- **提示“API 密钥里含有无法发送的字符”**：密钥里混入了中文标点或换行（多半是复制时多带了内容）。
  在「智能体模型」里重新填写密钥，保存后会自动检测。
- **提示已经恢复但横幅还在**：状态以最近一次模型调用为准，点「重新检测」立即刷新；或删除
  `DATA_ROOT/model_health.json`。
- **产品里设置的 API Key 不生效**：项目资源在下一次命令执行或产品重启后生效；修改后重启一次产品。
  智能体上下文只显示键和备注，不显示值，这是预期行为。
- **构建或删除 `frontend/dist` 后界面异常**：后端在导入时检查该目录，需要重启后端。
- **端口冲突**：后端默认 8800，前端 dev server 5174，CI 预览 8899。
- **进程退出挂住**：数据层已注册退出收尾；绕过生命周期入口的脚本应显式调用 `close_db()`。