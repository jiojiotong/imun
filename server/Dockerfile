FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/tmp XDG_CONFIG_HOME=/tmp/config XDG_CACHE_HOME=/tmp \
    QISHUI_CHROMIUM=/usr/bin/chromium
WORKDIR /app
# Chromium drives the Qishui Passport signer for platform QR login.
# Node.js runs the LX source workers (app/lx_worker.mjs, one process per
# source): apt's nodejs is 18 on bookworm / 20+ on trixie bases; the
# worker only needs >= 18 APIs and uses the permission model when the
# installed Node supports it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends chromium fonts-noto-cjk nodejs \
 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
# Only /data is writable by the app user: chowning /app let a
# compromised worker/script path rewrite the server code it
# runs from on the next restart (the README's --read-only
# covered one documented run shape, not every deployment).
RUN useradd --system --uid 10001 app && mkdir -p /data && chown app:app /data
USER app
EXPOSE 18123
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18123/healthz', timeout=2)"
# Run with --init (reaps Chromium's orphaned children; without it they pile
# up as zombies under uvicorn) and a pids limit well above 128.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18123", "--no-access-log", "--proxy-headers", "--forwarded-allow-ips", "172.17.0.1,127.0.0.1"]
