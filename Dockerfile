# mc-webui v2 Dockerfile
# Single container with direct MeshCore device access (serial/TCP)

# Python minor and Debian release pinned: a silent base switch (bookworm ->
# trixie, 2026-08) once invalidated the layer cache and surfaced a DNS fault.
FROM python:3.11-slim-trixie

# Install runtime + build deps, pip install, then remove build-only packages
# Build deps (gcc, *-dev) needed for Pillow/pycryptodome/argon2-cffi wheels on ARM
RUN apt-get update && apt-get install -y \
    curl \
    udev \
    bluez \
    dbus \
    gcc \
    python3-dev \
    libjpeg-dev \
    zlib1g-dev \
    libffi-dev \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install Python dependencies, then remove build-only packages
RUN pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y gcc python3-dev libjpeg-dev zlib1g-dev libffi-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# Copy application code
# Note: Run 'python -m app.version freeze' before build to include version info.
# VERSION holds the release number and is read at /app/VERSION when no frozen
# version file is present (e.g. a plain 'docker compose build' during dev).
COPY VERSION ./
COPY app/ ./app/
COPY gunicorn.conf.py ./

# Expose Flask port
EXPOSE 5000

# Environment variables (can be overridden by docker-compose)
ENV FLASK_HOST=0.0.0.0
ENV FLASK_PORT=5000
ENV FLASK_DEBUG=false

# Entrypoint: disconnect stale BLE connections before starting the app.
# BlueZ auto-reconnects trusted devices, leaving stale GATT notification
# handles that block bleak from establishing a new session.
COPY scripts/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

ENTRYPOINT ["/docker-entrypoint.sh"]
# gunicorn gthread (ADR-006); `python -m app.main` is the development server
CMD ["gunicorn", "-c", "gunicorn.conf.py", "app.wsgi:app"]
