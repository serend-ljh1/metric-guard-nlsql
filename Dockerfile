# 多 Agent 协作数据分析系统 —— 容器化（FastAPI 后端）
# 构建:  docker build -t sqlpa .
# 运行:  docker run -p 8000:8000 --env-file .env -v sqlpa_data:/app/data sqlpa   （/docs 有 Swagger）
#       或 docker compose up                                                     （web:8080 + api:8000）
#
# 说明：
#   - 基础镜像 Python 3.12（与本地开发环境 / CI / requirements 锁定版本对齐）；
#   - 以非 root 账号（uid/gid 10001）运行；
#   - 数据目录 /app/data 由 compose 命名卷 sqlpa_data 持久化（app.db / 报告 / HITL / 审计镜像）；
#   - 镜像内预置仓库自带的样本库 data/sample/olist_sample.db（随 git 提交，不需要全量数据）。
#     ⚠ 不再在构建期跑 tools/build_olist_sample.py —— 它依赖 data/olist/olist.db，
#     而该文件被 .dockerignore 排除，构建期运行必失败（旧 Dockerfile 的隐藏 bug）。
#   - 前端是 Vue3 + Vite（web/），由 web/Dockerfile 单独构建成 Nginx 镜像
#     （compose 里的 web 服务，对外 8080，并把 /api 反代到本服务）。
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    SQLPA_HOME=/app

# 先装依赖（利用缓存层；requirements 已按版本锁定）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 非 root 运行：固定 uid/gid=10001，命名卷初始化与挂载权限可预期
RUN groupadd --gid 10001 sqlpa \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin sqlpa

# 拷贝代码与预置样本库（data/sample/olist_sample.db 随仓库提交，开箱即用）
COPY --chown=sqlpa:sqlpa . .
# 样本库留一份镜像内种子（/opt/sqlpa/seed）：数据卷被清空时由入口脚本恢复
RUN mkdir -p /opt/sqlpa/seed /app/data/sample /app/data/reports \
 && if [ -f /app/data/sample/olist_sample.db ]; then cp -f /app/data/sample/olist_sample.db /opt/sqlpa/seed/olist_sample.db; fi \
 && chown -R sqlpa:sqlpa /app /opt/sqlpa

USER sqlpa

EXPOSE 8000

# 健康检查：走应用自己的 /health（含审计写入失败计数），只用标准库不需要 curl
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"]

# Python 入口：准备运行期目录/恢复样本库后 os.execvp 成 CMD 主进程（PID 1 直接收信号）
ENTRYPOINT ["python", "/app/docker/entrypoint.py"]
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]