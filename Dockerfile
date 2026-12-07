FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/data/board.db \
    DEMO_SEED=1

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码
COPY . .

RUN mkdir -p /data

EXPOSE 8000

# 容器健康检查（slim 镜像自带 python，不依赖 curl）
HEALTHCHECK --interval=10s --timeout=4s --start-period=6s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# 单 worker + gthread：SSE 长连接各占一个线程；SQLite WAL 支撑读写并发。
# --no-control-socket：不需要 gunicorn 控制接口，避免在不可写 HOME 下报错。
CMD ["gunicorn", "-w", "1", "-k", "gthread", "--threads", "64", "--timeout", "3600", "--graceful-timeout", "30", "--no-control-socket", "-b", "0.0.0.0:8000", "server:app"]
