# KerjaRadar API: FastAPI + Chromium (Playwright) di layar virtual + noVNC untuk login manual.
ARG PLAYWRIGHT_VERSION=1.55.0
FROM mcr.microsoft.com/playwright/python:v${PLAYWRIGHT_VERSION}-noble

ARG PLAYWRIGHT_VERSION
ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    SCREEN_GEOMETRY=1366x900x24 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Jakarta

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      xvfb x11vnc fluxbox novnc websockify supervisor tzdata \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/share/novnc/vnc.html /usr/share/novnc/index.html \
 && python -c "import playwright; print('playwright ok')"

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt "playwright==${PLAYWRIGHT_VERSION}"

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
