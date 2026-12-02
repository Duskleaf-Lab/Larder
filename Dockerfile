# Larder: one image with the app, yt-dlp, deno and ffmpeg.
FROM python:3.14-slim

# Version of the bgutil PO-token plugin; keep it in step with the
# bgutil-provider image tag in docker-compose.yml.
ARG BGUTIL_VERSION=2.0.2
ARG TARGETARCH

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg curl unzip ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# yt-dlp: the standalone build. It lives in a directory the app user owns, so
# it can update itself (at start and daily) without a rebuild. YouTube breaks
# old versions often; a stale yt-dlp is the most common cause of failures.
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
      amd64) ytdlp=yt-dlp_linux;         deno=deno-x86_64-unknown-linux-gnu.zip ;; \
      arm64) ytdlp=yt-dlp_linux_aarch64; deno=deno-aarch64-unknown-linux-gnu.zip ;; \
      *) echo "unsupported arch ${TARGETARCH}"; exit 1 ;; \
    esac; \
    mkdir -p /opt/yt-dlp; \
    curl -fsSL -o /opt/yt-dlp/yt-dlp \
        "https://github.com/yt-dlp/yt-dlp/releases/latest/download/${ytdlp}"; \
    chmod 755 /opt/yt-dlp/yt-dlp; \
    # deno: yt-dlp needs a JS runtime for YouTube, or downloads are throttled
    curl -fsSL -o /tmp/deno.zip \
        "https://github.com/denoland/deno/releases/latest/download/${deno}"; \
    unzip -q /tmp/deno.zip -d /usr/local/bin; rm /tmp/deno.zip; \
    chmod 755 /usr/local/bin/deno; \
    # PO-token plugin for yt-dlp; talks to the bgutil-provider sidecar
    mkdir -p /app/config/yt-dlp/plugins; \
    curl -fsSL -o /tmp/bgutil.zip \
        "https://github.com/Brainicism/bgutil-ytdlp-pot-provider/releases/download/${BGUTIL_VERSION}/bgutil-ytdlp-pot-provider.zip"; \
    unzip -q /tmp/bgutil.zip -d /app/config/yt-dlp/plugins/bgutil-ytdlp-pot-provider; \
    rm /tmp/bgutil.zip

RUN pip install --no-cache-dir "fastapi>=0.115,<1" "uvicorn[standard]>=0.30,<1"

WORKDIR /app
COPY app.py reco.py ./
COPY static static
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /data /state

ENV XDG_CONFIG_HOME=/app/config \
    YTDL_YTDLP=/opt/yt-dlp/yt-dlp \
    YTDL_FFMPEG_DIR=/usr/bin \
    YTDL_DOWNLOADS_DIR=/data/downloads \
    YTDL_DB_PATH=/state/history.db \
    HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    PUID=1000 \
    PGID=1000

EXPOSE 8231
VOLUME ["/data", "/state"]
HEALTHCHECK --interval=30s --timeout=6s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8231/api/health/live',timeout=4)"

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "app.py"]
