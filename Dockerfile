FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 应用代码与可调用样例（demo profile 会用到 examples/）
COPY app /app/app
COPY examples /app/examples

# 状态目录（上次核对结果、发布日志），compose 中挂载命名卷
# 备份目录（归档发布默认 ARCHIVE_ROOTS），compose 中挂载 dg-backups 卷
RUN mkdir -p /var/lib/disk-guard /srv/backup && \
    groupadd --system diskguard && \
    useradd --system --gid diskguard --home /var/lib/disk-guard diskguard && \
    chown -R diskguard:diskguard /var/lib/disk-guard /srv/backup

EXPOSE 8080

# 容器内默认以非 root 运行；读取宿主 /proc/<pid>/mountinfo 建议在 compose
# 中使用 pid: host 或以 root 运行（见 docker-compose.yml 的说明）。
USER diskguard

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
