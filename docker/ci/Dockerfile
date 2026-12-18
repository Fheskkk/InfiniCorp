# InfiniCorp CI 镜像
# 派生自本机已有的沙箱镜像（python:3.11-slim + Node 20 + pytest），
# 只补装本仓库运行/测试所需的 Python 依赖。不在 CI 里下载基础镜像。
#
# 用法见 scripts/ci.sh（prep 阶段构建并打哈希标签，依赖没变就不重建）。

ARG BASE_IMAGE=infinicorp/sandbox:latest
FROM ${BASE_IMAGE}

# 基础镜像默认用户是 infinicorp(1000)，装系统级 site-packages 需要 root
USER root

COPY requirements.txt requirements-dev.txt /tmp/ci-deps/

# 装到镜像层里，不碰宿主机；--no-cache-dir 避免留下无用的缓存层
RUN pip install --no-cache-dir -r /tmp/ci-deps/requirements.txt -r /tmp/ci-deps/requirements-dev.txt \
    && rm -rf /tmp/ci-deps

# 让脚本判断"依赖有没有变"：标签内容 = 三份文件的联合哈希（ci.sh 计算并 --build-arg 传进来）
ARG CI_DEPS_HASH=unknown
LABEL com.infinicorp.ci.deps-hash="${CI_DEPS_HASH}"

# 切回非 root：uid/gid 1000 与宿主开发者一致，写进挂载工作区的文件归属正确
USER infinicorp
WORKDIR /workspace
