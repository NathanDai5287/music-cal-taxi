FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

# Python deps (the importer itself).
RUN pip install --no-cache-dir \
      aiohttp==3.10.10 mutagen==1.47.0 \
      beautifulsoup4==4.12.3 lxml==5.2.1

# Node (for the ripper), curl, and Xvfb. Headed Chromium needs a display; Xvfb
# provides a virtual one so it runs in this headless container.
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates xvfb && \
    curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Ripper: install its node deps, then a patched Chromium plus the system libs
# it needs. Done as root so the browser lands in PLAYWRIGHT_BROWSERS_PATH, which
# the unprivileged importer user then reads.
COPY riper/package.json riper/package-lock.json ./riper/
RUN cd /app/riper && npm ci --no-audit --no-fund && \
    npx patchright install --with-deps chromium && \
    rm -rf /var/lib/apt/lists/*

RUN useradd -u 1000 -m importer && mkdir -p /buffer && chown importer:importer /buffer

# Importer source + ripper source + startup script.
COPY organize.py library.py app.py ./
COPY url_import ./url_import
COPY static ./static
COPY riper/server.js riper/entrypoint.sh ./riper/
RUN sed -i 's/\r$//' /app/riper/entrypoint.sh && chmod +x /app/riper/entrypoint.sh

USER importer
EXPOSE 4534
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -sf http://127.0.0.1:4534/import/api/me >/dev/null && curl -sf http://127.0.0.1:4535/health >/dev/null
ENTRYPOINT ["sh", "/app/riper/entrypoint.sh"]
