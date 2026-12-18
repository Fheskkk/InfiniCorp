"""运行时环境开关

集中读取影响后端行为的环境变量，供沙箱层与测试基础设施复用。
"""

import os


class DockerUnavailable(RuntimeError):
    """Docker 不可用（被显式禁用，或无法连接 daemon）

    沙箱层捕获它并降级为本地文件模式，而不是让请求 500。
    """


def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def docker_disabled() -> bool:
    """是否禁用 Docker 沙箱

    置 INFINICORP_DISABLE_DOCKER=1 时，任何 Docker 客户端创建都会抛
    DockerUnavailable，运行时据此回退到本地文件模式。
    单元测试与 CI 用它保证不依赖 Docker daemon。
    """
    return _truthy("INFINICORP_DISABLE_DOCKER")
