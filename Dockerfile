# AALTS TTS Studio —— 云端部署镜像（Hugging Face Spaces / Render / Fly.io / 任意 Docker 平台通用）
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=7860

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# 云端缓存目录必须可写；容器内 /tmp 一定可写
ENV AALTS_TTS_CACHE=/tmp/aalts-cache \
    AALTS_TTS_DEBUG=/tmp/aalts-debug

EXPOSE 7860

# 注入了 PORT → server.py 自动 bind 0.0.0.0 且端口严格不跳号
CMD ["python", "server.py", "--no-browser"]
