# mc-webui v2 Dockerfile
# Single container with direct MeshCore device access (serial/TCP)

FROM python:3.11-slim

# Install runtime + build deps, pip install, then remove build-only packages
# Build deps (gcc, *-dev) needed for pycryptodome wheels on ARM
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    udev \
    bluez \
    dbus \
    gcc \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install Python dependencies, then remove pip and its bootstrap wheels from the runtime.
RUN pip install --no-cache-dir --upgrade pip==26.3.1 setuptools==84.2.1 wheel==0.48.0 \
    && pip install --no-cache-dir -r requirements.txt \
    && python -m pip check \
    && python -m pip uninstall -y pip \
    && rm -rf /usr/local/lib/python3.11/ensurepip/_bundled \
    && apt-get purge -y gcc python3-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# Copy application code
# Note: Run 'python -m app.version freeze' before build to include version info.
# VERSION holds the release number and is read at /app/VERSION when no frozen
# version file is present (e.g. a plain 'docker compose build' during dev).
COPY VERSION ./
COPY app/ ./app/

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
CMD ["python", "-m", "app.main"]
