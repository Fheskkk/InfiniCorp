# InfiniCorp 项目自治运行时镜像
# 只运行单个项目的内部服务；项目数据由宿主目录挂载到 /infinicorp。

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY backend ./backend

EXPOSE 8811
# 运行时工作目录是挂载进来的项目目录，代码在 /app；用 --app-dir 把 /app
# 加入模块搜索路径，避免 cwd 不在 /app 时找不到 backend 包。
CMD ["python", "-m", "uvicorn", "--app-dir", "/app", "backend.project_service_main:app", \
     "--host", "0.0.0.0", "--port", "8811"]