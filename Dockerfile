FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DISPLAY=:99 \
    PATH=/opt/venv/bin:$PATH

# Chromium plus a virtual display you can watch and drive through noVNC
# (needed once, to sign in to Splitwise).
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb x11vnc openbox novnc websockify \
        supervisor \
        python3 python3-venv \
        ca-certificates curl \
        fonts-liberation fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sf vnc.html /usr/share/novnc/index.html \
    && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix

# 568 is the "apps" user TrueNAS SCALE uses for app datasets.
ARG APP_UID=568
RUN groupadd -g ${APP_UID} app && useradd -u ${APP_UID} -g app -m -d /home/app -s /bin/sh app

COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/venv && pip install -r /tmp/requirements.txt

WORKDIR /app
COPY splitwise_mcp ./splitwise_mcp
COPY extension /opt/splitwise-bridge
COPY docker /opt/docker
# Strip CRs in case the repo was checked out on Windows with autocrlf.
RUN sed -i 's/\r$//' /opt/docker/*.sh /opt/docker/*.conf && chmod +x /opt/docker/*.sh

# Chromium profile (your Splitwise login) lives here.
VOLUME ["/data"]

# 8000: MCP (streamable HTTP at /mcp)   6080: noVNC (browser view of Chromium)
EXPOSE 8000 6080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:8000/health || exit 1

ENTRYPOINT ["/opt/docker/entrypoint.sh"]
