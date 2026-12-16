# 回音室后端 - 云端部署镜像
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SKILL_PATH=/app/vendor \
    PORT=10000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Playwright + Chromium（搜图/网页访问用；可选，失败不阻断主服务）
RUN pip install --no-cache-dir playwright && \
    python -m playwright install chromium 2>/dev/null || true

COPY . .

# 默认认证：可通过 Render 环境变量覆盖
ENV WORKSPACE_DIR=/app

EXPOSE 10000

CMD ["python", "server.py"]
