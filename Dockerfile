# Server Monitor API 后端镜像
# 构建：docker build -t admin_system_backend .
# 运行：docker run -e DB_HOST=... -e DB_PASSWORD=... -p 8000:8000 admin_system_backend
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai

# collect.sh 等监控脚本需要 bash；ss 需要 iproute2
RUN apt-get update \
    && apt-get install -y --no-install-recommends bash iproute2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/server-monitor

# 先装依赖以利用构建缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 再拷贝应用代码与运行时资源（config.json / collect.sh / web/ 由 .dockerignore 过滤）
COPY app ./app
COPY config.json collect.sh ./

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
