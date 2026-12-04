# Photocloud — Docker-образ для сервера.
FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PHOTOCLOUD_DOCKER=1 TZ=Europe/Moscow \
    STORAGE=smb DATA_DIR=/data BIND=0.0.0.0 PORT=8099 COOKIE_SECURE=true

# системный ffmpeg (эскизы видео, перекодирование) и база часовых поясов
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app/requirements.txt app/constraints.txt ./
# imageio-ffmpeg в контейнере не нужен — есть системный ffmpeg
RUN grep -v '^imageio-ffmpeg' requirements.txt > requirements-docker.txt \
 && pip install -r requirements-docker.txt && rm requirements-docker.txt

COPY app ./app

# Версия сервера — файл app/VERSION (приезжает вместе с app; видна в «Обзоре» и в логе при старте).
ARG VERSION=dev
LABEL org.opencontainers.image.version=$VERSION

# непривилегированный пользователь; писать можно только в /data
RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin photocloud \
 && mkdir -p /data && chown photocloud:photocloud /data
USER photocloud
VOLUME ["/data"]
EXPOSE 8099

# любой HTTP-ответ (в т.ч. 403 «только через прокси») значит, что сервер жив
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-m", "app.health"]

CMD ["python", "-m", "app"]
