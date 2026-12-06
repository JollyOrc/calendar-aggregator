# Slim Python base + only Chromium (not the full Playwright image), exact versions.
# To update: new digest from Docker Hub (python:3.13-slim-trixie), new versions and
# hashes in requirements.txt, then rebuild.
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV DEBIAN_FRONTEND=noninteractive PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright

COPY requirements.txt /tmp/requirements.txt
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 xvfb x11vnc novnc websockify tzdata \
 && pip install --require-hashes -r /tmp/requirements.txt \
 && playwright install --with-deps --no-shell chromium \
 && rm -rf /var/lib/apt/lists/* /tmp/requirements.txt \
 && chmod -R a+rX /opt/playwright

WORKDIR /app
COPY aggregator ./aggregator
COPY start.sh ./
RUN chmod 755 start.sh && chmod -R a+rX /app

ENV DATA_DIR=/data CONFIG=/app/config.toml STATUS_PORT=8081 FEED_PORT=8090 \
    DISPLAY=:99 HOME=/tmp
VOLUME /data
EXPOSE 8081 8090 6080
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8081/health')"
CMD ["./start.sh"]
