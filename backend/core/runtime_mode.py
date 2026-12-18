"""项目运行模式开关的唯一读取点。

- host：本地开发与测试使用的宿主 Controller + ProjectRuntime（需显式设置）。
- container：默认模式，新项目使用项目容器内运行时；宿主只做用户入口与全局服务。

正式默认 container；host 不再是未配置时的隐式回退。
"""

import os

HOST = "host"
CONTAINER = "container"


def project_runtime_mode() -> str:
    value = os.getenv("INFINICORP_PROJECT_RUNTIME", CONTAINER).strip().lower()
    return HOST if value == HOST else CONTAINER


def project_service_inprocess() -> bool:
    """本地开发专用：项目服务跑在宿主进程内，没有容器隔离。

    正式运行不得开启；它只用于没有 Docker 的开发机体验新架构。
    """
    value = os.getenv("INFINICORP_PROJECT_SERVICE_INPROCESS", "").strip().lower()
    return value in ("1", "true", "yes", "on")