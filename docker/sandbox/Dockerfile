# InfiniCorp 沙箱镜像
# 基于 Python 3.11 + Node.js 20，支持多语言开发

FROM python:3.11-slim

# 设置环境变量
ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# 安装系统依赖
RUN apt-get update && apt-get install -y \
    curl \
    wget \
    git \
    build-essential \
    vim \
    nano \
    tree \
    jq \
    && rm -rf /var/lib/apt/lists/*

# 安装 Node.js 20
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# 安装常用 Python 包
RUN pip install --no-cache-dir \
    pytest \
    pytest-cov \
    black \
    flake8 \
    mypy \
    requests \
    flask \
    fastapi \
    uvicorn \
    pydantic \
    httpx \
    aiohttp \
    pandas \
    numpy \
    matplotlib \
    jupyter \
    ipython

# 安装常用 Node.js 包
RUN npm install -g \
    typescript \
    ts-node \
    eslint \
    prettier \
    jest \
    nodemon \
    vite \
    create-react-app \
    create-vite

# 创建非 root 用户（安全考虑）
RUN useradd -m -s /bin/bash infinicorp
USER infinicorp
WORKDIR /workspace

# 设置默认命令
CMD ["/bin/bash"]
