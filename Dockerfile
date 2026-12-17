# KerjaRadar API: FastAPI + Chromium (Playwright) di layar virtual + noVNC untuk login manual.
# Base image slim + Chromium saja. Image resmi Playwright juga membawa Firefox dan WebKit.
FROM python:3.12-slim-bookworm

ARG PLAYWRIGHT_VERSION=1.55.0
ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    SCREEN_GEOMETRY=1366x900x24 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    TZ=Asia/Jakarta

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt "playwright==${PLAYWRIGHT_VERSION}"

# --with-deps memasang library sistem dan font yang dibutuhkan Chromium.
RUN playwright install --with-deps chromium \
 && apt-get install -y --no-install-recommends \
      xvfb x11vnc fluxbox novnc websockify supervisor tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/share/novnc/vnc.html /usr/share/novnc/index.html \
 && useradd --create-home --shell /bin/bash pwuser \
 && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix

COPY supervisord.conf /etc/supervisor/conf.d/kerjaradar.conf
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY login.sh /usr/local/bin/kerjaradar-login
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh /usr/local/bin/kerjaradar-login \
 && chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/kerjaradar-login \
 && mkdir -p /data && chown pwuser:pwuser /data

WORKDIR /app
COPY kerjaradar/ /app/kerjaradar/
VOLUME ["/data"]
EXPOSE 6080 8000

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
