FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用与自测脚本（scripts/self_test.py 仅用标准库，可在容器内直接运行）
COPY app ./app
COPY scripts ./scripts

# 非 root 运行
RUN useradd --create-home --uid 10001 drill \
    && chown -R drill:drill /app
USER drill

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=4s --start-period=6s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

# 默认启动单出口演练服务；/docs 为 Swagger UI
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
