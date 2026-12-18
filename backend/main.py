"""InfiniCorp 后端入口"""

import os
import sys
from pathlib import Path
from dotenv import load_dotenv

# 加载 .env 文件
project_root = Path(__file__).parent.parent
load_dotenv(project_root / ".env")

# 添加项目根目录到 Python 路径
sys.path.insert(0, str(project_root))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from backend.api.routes import router
from backend.api.talent_routes import router as talent_router
from backend.api.team_routes import router as team_router
from backend.api.leader_routes import router as leader_router
from backend.api.host_bridge_routes import router as host_bridge_router
from backend.api.model_config_routes import router as model_config_router
from backend.api.model_status_routes import router as model_status_router
from backend.db.database import init_data_directories, get_db, close_db

app = FastAPI(title="InfiniCorp", description="无限公司 - 多智能体协作系统")


@app.on_event("startup")
async def startup_event():
    """应用启动时初始化"""
    # 读取每日模型调用上限：非法值按默认 10000 并打印告警
    from backend.core.leader_budget import configure_from_env
    configure_from_env()
    # 初始化数据目录
    init_data_directories()
    # 初始化数据库
    await get_db()
    # 首次启动时向人才库播种初始智能体（人才库为空时才执行）
    from backend.core.talent_pool import get_talent_pool
    pool = await get_talent_pool()
    await pool.seed_templates_if_empty()
    # 全局创造者：已有创造者时不新增
    from backend.core.creator import seed_creator_if_missing
    await seed_creator_if_missing()
    print("[InfiniCorp] 初始化完成")


@app.on_event("shutdown")
async def shutdown_event():
    """应用关闭时清理"""
    await close_db()
    print("[InfiniCorp] 已关闭")

# CORS 配置：来源改为显式白名单（回环 + RFC1918 私网），并且不再声明可带凭据
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_origin_regex=r"^https?://(\[::1\]|localhost|127\.0\.0\.1|10(\.\d{1,3}){3}|"
    r"172\.(1[6-9]|2\d|3[01])(\.\d{1,3}){2}|192\.168(\.\d{1,3}){2})(:\d{1,5})?$",
    allow_credentials=False, allow_methods=["*"], allow_headers=["*"],
)

# 注册 API 路由
app.include_router(router)
app.include_router(talent_router)
app.include_router(team_router)
app.include_router(leader_router)
app.include_router(host_bridge_router)
app.include_router(model_config_router)
app.include_router(model_status_router)

# 静态文件服务 - 前端构建产物
frontend_dist = project_root / "frontend" / "dist"
if frontend_dist.exists():
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        """前端路由兜底 - 所有非 API 路径返回 index.html"""
        file_path = frontend_dist / full_path
        if file_path.exists() and file_path.is_file():
            return FileResponse(file_path)
        return FileResponse(frontend_dist / "index.html")


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8800"))
    print("\n🎨 InfiniCorp 启动中...")
    print(f"   地址: http://{host}:{port}")
    print(f"   局域网: http://<本机IP>:{port}\n")
    uvicorn.run("backend.main:app", host=host, port=port, reload=True)
