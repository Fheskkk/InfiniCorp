"""宿主模型网关入口（独立应用，不挂载用户 API 路由）。"""

from pathlib import Path

from dotenv import load_dotenv

from backend.core.model_gateway import GATEWAY_HOST, GATEWAY_PORT, create_model_gateway_app

# 与主服务一致：允许共享项目根目录 .env 中的服务配置（如 INFINICORP_CONFIG_PATH）。
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

app = create_model_gateway_app()


if __name__ == "__main__":
    import uvicorn

    # 项目容器经 host.docker.internal 访问宿主，网关必须监听容器可达的地址；
    # 访问控制由项目令牌承担，不依赖回环绑定。
    uvicorn.run("backend.model_gateway_main:app", host=GATEWAY_HOST, port=GATEWAY_PORT)