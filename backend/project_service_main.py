"""项目容器镜像的 uvicorn 入口。模型密钥不由该模块读取。"""

import os
from pathlib import Path

from backend.core.project_service import ProjectService, create_project_service_app

_project_id = os.environ["INFINICORP_PROJECT_ID"]
# 容器内项目目录固定挂载在 /infinicorp，它本身就是项目目录，不再拼接 projects/<id>。
app = create_project_service_app(
    ProjectService(
        _project_id,
        data_root=Path("/infinicorp"),
        project_dir=Path("/infinicorp"),
    )
)
