# Dubarr: Python standard library only, so the image is just Python plus the app.
ARG BASE=python:3.14-alpine
FROM ${BASE}

ARG VERSION=dev
LABEL org.opencontainers.image.title="Dubarr" \
      org.opencontainers.image.description="Finds anime episodes with no English audio and gets Sonarr to grab a dub" \
      org.opencontainers.image.source="https://github.com/Specops13/Dubarr" \
      org.opencontainers.image.version="${VERSION}"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8191

WORKDIR /app
COPY app.py /app/app.py
COPY dubarr /app/dubarr

# Time zone data so TZ (e.g. America/New_York) works for the daily schedule and logs;
# alpine images ship without it. /data is the only writable path, and a new named
# volume takes this ownership.
RUN if command -v apk >/dev/null 2>&1; then apk add --no-cache tzdata; fi \
 && mkdir -p /data && chown 10001:10001 /data

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8191

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python3", "-c", "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8191'),timeout=3)"]

CMD ["python3", "/app/app.py"]
