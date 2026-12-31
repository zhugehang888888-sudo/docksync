FROM python:3.11-slim

ARG APP_VERSION=1.1.0
LABEL org.opencontainers.image.title="DockSync" \
      org.opencontainers.image.description="飞牛 fnOS 容器镜像更新检测与手动更新工具" \
      org.opencontainers.image.version="${APP_VERSION}"

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_PORT=9999

WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY app ./app
EXPOSE 9999

CMD ["/bin/sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${APP_PORT:-9999}\""]
